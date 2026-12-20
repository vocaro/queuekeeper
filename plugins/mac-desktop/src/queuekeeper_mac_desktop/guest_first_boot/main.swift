// An attended first boot of a pristine, operator-approved, standalone Tart VM.
// Only this private native process sees the generated administrator password.
import AppKit
import Foundation
import Virtualization
import Darwin

private enum Refusal: Error { case invalidConfiguration, stoppedRequired, unsupported }

private struct TartConfiguration: Decodable {
    struct Display: Decodable {
        let width: Int
        let height: Int
    }
    let version: Int
    let os: String
    let arch: String
    let diskFormat: String
    let cpuCount: Int
    let memorySize: UInt64
    let ecid: Data
    let hardwareModel: Data
    let macAddress: String
    let display: Display
}

// Tart 2.43.0 uses a whole-file POSIX lock on config.json to report its state.
// Keep the descriptor open from the configuration read until guest termination.
private final class ConfigurationLock {
    let descriptor: Int32
    let config: TartConfiguration

    init(_ url: URL) throws {
        let fd = open(url.path, O_RDWR | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw Refusal.invalidConfiguration }
        do {
            var info = stat()
            guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
                  info.st_nlink == 1, info.st_size > 0, info.st_size <= 65536 else {
                throw Refusal.invalidConfiguration
            }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
            let data = try handle.readToEnd() ?? Data()
            config = try JSONDecoder().decode(TartConfiguration.self, from: data)
            var lock = flock(l_start: 0, l_len: 0, l_pid: 0,
                             l_type: Int16(F_WRLCK), l_whence: Int16(SEEK_SET))
            guard fcntl(fd, F_SETLK, &lock) == 0 else { throw Refusal.stoppedRequired }
            var current = stat()
            guard lstat(url.path, &current) == 0, current.st_dev == info.st_dev,
                  current.st_ino == info.st_ino, current.st_size == info.st_size,
                  current.st_mtimespec.tv_sec == info.st_mtimespec.tv_sec,
                  current.st_mtimespec.tv_nsec == info.st_mtimespec.tv_nsec else {
                throw Refusal.invalidConfiguration
            }
            descriptor = fd
        } catch {
            close(fd)
            throw error
        }
    }

    deinit { close(descriptor) }
}

@available(macOS 27.0, *)
@MainActor
private final class FirstBoot: NSObject, NSApplicationDelegate, NSWindowDelegate, VZVirtualMachineDelegate {
    private let directory: URL
    private let materials: URL
    private var configurationLock: ConfigurationLock?
    private var networkPeer: FileHandle?
    private var machine: VZVirtualMachine?
    private var window: NSWindow?
    private var signals: [DispatchSourceSignal] = []
    private var startRequested = false
    private var interrupted = false

    init(directory: URL, materials: URL) {
        self.directory = directory
        self.materials = materials
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        for number in [SIGINT, SIGTERM] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler { [weak self] in self?.interruption() }
            source.resume()
            signals.append(source)
        }
        Task { @MainActor in
            do { try await boot() }
            catch { finish(startRequested ? 3 : 2) }
        }
    }

    private func boot() async throws {
        guard directory.lastPathComponent.hasPrefix("qk-base-"),
              !FileManager.default.fileExists(atPath: directory.appendingPathComponent("state.vzvmsave").path) else {
            throw Refusal.stoppedRequired
        }
        // Tart synchronizes its local storage while acquiring a VM lock. Match
        // that order, then release the directory lock before running the guest.
        let storage = directory.deletingLastPathComponent().deletingLastPathComponent()
        let storageFD = open(storage.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard storageFD >= 0 else { throw Refusal.invalidConfiguration }
        var storageLocked = true
        defer { if storageLocked { close(storageFD) } }
        guard flock(storageFD, LOCK_EX | LOCK_NB) == 0 else { throw Refusal.stoppedRequired }
        // Only the candidate may be active in this Tart storage during the
        // initial boot. Inspect other VM locks without reading their contents.
        let siblings = try FileManager.default.contentsOfDirectory(at: directory.deletingLastPathComponent(),
                                                                    includingPropertiesForKeys: nil)
        for sibling in siblings where sibling.lastPathComponent != directory.lastPathComponent {
            let fd = open(sibling.appendingPathComponent("config.json").path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
            if fd < 0 && (errno == ENOENT || errno == ENOTDIR) { continue }
            guard fd >= 0 else { throw Refusal.stoppedRequired }
            var other = flock(l_start: 0, l_len: 0, l_pid: 0,
                              l_type: Int16(F_WRLCK), l_whence: Int16(SEEK_SET))
            let result = fcntl(fd, F_GETLK, &other)
            close(fd)
            guard result == 0, other.l_type == Int16(F_UNLCK) else { throw Refusal.stoppedRequired }
        }
        let lock = try ConfigurationLock(directory.appendingPathComponent("config.json"))
        configurationLock = lock
        close(storageFD)
        storageLocked = false
        let config = lock.config
        guard config.version == 1, config.os == "darwin", config.arch == "arm64", config.diskFormat == "raw",
              config.cpuCount > 0, config.memorySize > 0,
              config.display.width > 0, config.display.height > 0,
              let model = VZMacHardwareModel(dataRepresentation: config.hardwareModel), model.isSupported,
              let machineID = VZMacMachineIdentifier(dataRepresentation: config.ecid),
              let mac = VZMACAddress(string: config.macAddress) else { throw Refusal.unsupported }
        let platform = VZMacPlatformConfiguration()
        platform.hardwareModel = model
        platform.machineIdentifier = machineID
        platform.auxiliaryStorage = VZMacAuxiliaryStorage(contentsOf: directory.appendingPathComponent("nvram.bin"))
        let settings = VZVirtualMachineConfiguration()
        settings.platform = platform
        settings.bootLoader = VZMacOSBootLoader()
        settings.cpuCount = config.cpuCount
        settings.memorySize = config.memorySize
        settings.storageDevices = [VZVirtioBlockDeviceConfiguration(attachment:
            try VZDiskImageStorageDeviceAttachment(url: directory.appendingPathComponent("disk.img"), readOnly: false))]
        let graphics = VZMacGraphicsDeviceConfiguration()
        graphics.displays = [VZMacGraphicsDisplayConfiguration(widthInPixels: config.display.width,
                                                              heightInPixels: config.display.height, pixelsPerInch: 80)]
        settings.graphicsDevices = [graphics]
        settings.keyboards = [VZMacKeyboardConfiguration()]
        settings.pointingDevices = [VZMacTrackpadConfiguration()]
        settings.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]
        settings.socketDevices = [VZVirtioSocketDeviceConfiguration()]
        var pair: [Int32] = [-1, -1]
        guard socketpair(AF_UNIX, SOCK_DGRAM, 0, &pair) == 0 else { throw Refusal.unsupported }
        let attachment = FileHandle(fileDescriptor: pair[0], closeOnDealloc: true)
        networkPeer = FileHandle(fileDescriptor: pair[1], closeOnDealloc: true)
        let ethernet = VZVirtioNetworkDeviceConfiguration()
        ethernet.macAddress = mac
        ethernet.attachment = VZFileHandleNetworkDeviceAttachment(fileHandle: attachment)
        settings.networkDevices = [ethernet]
        let share = VZVirtioFileSystemDeviceConfiguration(tag: VZVirtioFileSystemDeviceConfiguration.macOSGuestAutomountTag)
        share.share = VZMultipleDirectoryShare(directories: ["bootstrap": VZSharedDirectory(url: materials, readOnly: true)])
        settings.directorySharingDevices = [share]
        // No clipboard, USB passthrough, audio, connected networking or extra disks.
        try settings.validate()

        let vm = VZVirtualMachine(configuration: settings)
        vm.delegate = self
        machine = vm
        let view = VZVirtualMachineView()
        view.virtualMachine = vm
        view.capturesSystemKeys = false
        let guestWindow = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 960, height: 720),
                                   styleMask: [.titled, .closable, .miniaturizable, .resizable],
                                   backing: .buffered, defer: false)
        guestWindow.title = "Queuekeeper — disconnected guest setup"
        guestWindow.contentView = view
        guestWindow.delegate = self
        guestWindow.center()
        guestWindow.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        window = guestWindow
        let password = generatedPassword()
        NSApplication.shared.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Queuekeeper disposable guest administrator"
        alert.informativeText = "Guest user: qk-admin\nTemporary guest password: \(password)\n\nRetain it privately until guest setup finishes. You will need it to log in and approve the offline installation in the guest."
        alert.addButton(withTitle: "Start disconnected guest")
        alert.addButton(withTitle: "Cancel")
        // A sheet leaves the main queue servicing stop signals even while the
        // operator has not acknowledged the credential dialog.
        let response = await withCheckedContinuation { continuation in
            alert.beginSheetModal(for: guestWindow) { continuation.resume(returning: $0) }
        }
        guard response == .alertFirstButtonReturn, !interrupted else { finish(2); return }
        let guest = VZMacGuestProvisioningOptions()
        guest.fullName = "Queuekeeper Test Administrator"
        guest.username = "qk-admin"
        guest.password = password
        guest.logsInAutomatically = false
        guest.enablesRemoteLogin = false
        let options = VZMacOSVirtualMachineStartOptions()
        try options.setGuestProvisioning(guest)
        startRequested = true
        try await vm.start(options: options)
        if interrupted { interruption() }
    }

    private func generatedPassword() -> String {
        // SystemRandomNumberGenerator uses the system CSPRNG. The alphabet is
        // unambiguous when transcribing into a guest with clipboard sharing off.
        let alphabet = Array("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789")
        var random = SystemRandomNumberGenerator()
        return String((0..<24).map { _ in alphabet.randomElement(using: &random)! })
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool { false }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply { .terminateCancel }

    private func interruption() {
        interrupted = true
        if !startRequested { finish(2); return }
        if let machine, machine.canRequestStop { try? machine.requestStop() }
    }

    nonisolated func guestDidStop(_ virtualMachine: VZVirtualMachine) {
        Task { @MainActor in
            self.finish(self.interrupted ? 2 : 0,
                        marker: self.interrupted ? "qk-first-boot-interrupted-stopped-v1" : "qk-first-boot-stopped-v1")
        }
    }
    nonisolated func virtualMachine(_ virtualMachine: VZVirtualMachine, didStopWithError error: Error) {
        Task { @MainActor in self.finish(3) }
    }

    private func finish(_ code: Int32, marker: String? = nil) {
        // Only fixed lifecycle facts, never secrets or framework errors, leave the helper.
        if let marker { print(marker) }
        else if code == 2 && !startRequested { print("qk-first-boot-not-started-v1") }
        exit(code)
    }
}

MainActor.assumeIsolated {
    if #available(macOS 27.0, *), CommandLine.arguments.count == 3 {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let delegate = FirstBoot(directory: URL(fileURLWithPath: CommandLine.arguments[1]),
                                 materials: URL(fileURLWithPath: CommandLine.arguments[2]))
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    } else {
        exit(2)
    }
}
