// An attended first boot of a pristine, operator-approved, standalone Tart VM.
// Only this private native process sees the generated administrator password.
import AppKit
import Carbon
import Foundation
import Virtualization
import Darwin

private enum Refusal: Error { case invalidConfiguration, stoppedRequired, unsupported }

// The private credential remains available only for this helper's lifetime.
private struct CredentialVisibility {
    private var password: String?
    private(set) var revealed = false

    init(_ password: String) { self.password = password }

    var display: String { revealed ? (password ?? "") : "" }
    var available: Bool { password != nil }
    var typingValue: String? { password }

    mutating func toggle() { if available { revealed.toggle() } }
    mutating func hide() { revealed = false }
    mutating func clear() { hide(); password = nil }
}

private let installerCommand = "sudo /bin/bash \"/Volumes/My Shared Files/bootstrap/install-cli.sh\""

// VZ receives ANSI virtual key codes. Restrict inputs to the printable US
// keyboard and validate the whole snippet before delivering any key event.
private struct GuestKey: Equatable {
    let code: UInt16
    let character: Character
    let shifted: Bool

    static func prepare(_ text: String) -> [GuestKey]? {
        guard !text.isEmpty, text.utf8.count <= 256,
              text.utf8.allSatisfy({ (32...126).contains($0) }) else { return nil }
        let rows: [(String, String, [UInt16])] = [
            ("`1234567890-=", "~!@#$%^&*()_+", [50, 18, 19, 20, 21, 23, 22, 26, 28, 25, 29, 27, 24]),
            ("qwertyuiop[]\\", "QWERTYUIOP{}|", [12, 13, 14, 15, 17, 16, 32, 34, 31, 35, 33, 30, 42]),
            ("asdfghjkl;'", "ASDFGHJKL:\"", [0, 1, 2, 3, 5, 4, 38, 40, 37, 41, 39]),
            ("zxcvbnm,./", "ZXCVBNM<>?", [6, 7, 8, 9, 11, 45, 46, 43, 47, 44]),
            (" ", " ", [49]),
        ]
        var supported: [Character: GuestKey] = [:]
        for (normal, shifted, codes) in rows {
            for ((plain, upper), code) in zip(zip(normal, shifted), codes) {
                supported[plain] = GuestKey(code: code, character: plain, shifted: false)
                if upper != plain {
                    supported[upper] = GuestKey(code: code, character: upper, shifted: true)
                }
            }
        }
        var keys: [GuestKey] = []
        for character in text {
            guard let key = supported[character] else { return nil }
            keys.append(key)
        }
        return keys
    }

    var edges: [GuestEdge] {
        let flags: NSEvent.ModifierFlags = shifted ? GuestEdge.leftShift : []
        let down = GuestEdge(type: .keyDown, code: code, flags: flags, text: String(character))
        let up = GuestEdge(type: .keyUp, code: code, flags: flags, text: String(character))
        if shifted {
            return [GuestEdge(type: .flagsChanged, code: 56, flags: flags, text: ""), down, up,
                    GuestEdge(type: .flagsChanged, code: 56, flags: [], text: "")]
        }
        return [down, up]
    }
}

private struct GuestEdge {
    // IOKit IOLLEvent.h: NX_DEVICELSHIFTKEYMASK identifies the left Shift key.
    static let leftShift = NSEvent.ModifierFlags(rawValue: NSEvent.ModifierFlags.shift.rawValue | 0x00000002)
    let type: NSEvent.EventType
    let code: UInt16
    let flags: NSEvent.ModifierFlags
    let text: String

    @MainActor func event(windowNumber: Int) -> NSEvent? {
        NSEvent.keyEvent(with: type, location: .zero, modifierFlags: flags,
                         timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: windowNumber,
                         context: nil, characters: text, charactersIgnoringModifiers: text,
                         isARepeat: false, keyCode: code)
    }

    var release: GuestEdge? {
        if type == .keyDown { return GuestEdge(type: .keyUp, code: code, flags: flags, text: text) }
        if type == .flagsChanged && flags.contains(.shift) {
            return GuestEdge(type: .flagsChanged, code: code, flags: [], text: "")
        }
        return nil
    }
}

// Track only edges actually delivered. Cancellation releases pressed keys in
// reverse order, without issuing another key-down or routing through the host.
private struct GuestPressedKeys {
    private(set) var releases: [GuestEdge] = []

    mutating func delivered(_ edge: GuestEdge) {
        if let release = edge.release { releases.append(release) }
        else { releases.removeAll { $0.code == edge.code } }
    }
}

private enum GuestPassword {
    static let alphabet = Array("abcdefghjkmnpqrstuvwxyz23456789")
    static let length = 30

    static func generate() -> String {
        var random = SystemRandomNumberGenerator()
        return String((0..<length).map { _ in alphabet.randomElement(using: &random)! })
    }
}

// Independently testable fail-closed predicate, shared by every delivery step.
private struct TypingContext {
    let active: Bool
    let keyWindow: Bool
    let guestFocused: Bool
    let running: Bool
    let sameGuest: Bool
    let supportedLayout: Bool
    let modifiersClear: Bool
    let interrupted: Bool

    var permitted: Bool {
        active && keyWindow && guestFocused && running && sameGuest && supportedLayout && modifiersClear && !interrupted
    }
}

private enum GuestInput {
    case text(String)
    case password(String)
    case clipboard

    var isPassword: Bool { if case .password = self { return true }; return false }
}

// AppKit may consume the letter keyUp for a key equivalent. Observe Command
// release instead, with a short expiry and suppression of the consumed V repeat.
private struct CommandPasteRequest {
    private var deadline: TimeInterval?
    private var suppressVRepeat = false
    var pending: Bool { deadline != nil }

    @MainActor static func matches(_ event: NSEvent) -> Bool {
        event.type == .keyDown && event.keyCode == 9 && event.charactersIgnoringModifiers == "v"
            && event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command
    }

    mutating func begin(repeated: Bool, now: TimeInterval) {
        guard !repeated else { return }
        suppressVRepeat = true
        if deadline == nil { deadline = now + 3 }
    }

    mutating func consumeVRepeat(repeated: Bool) -> Bool {
        if repeated { return suppressVRepeat }
        suppressVRepeat = false
        return false
    }

    mutating func releaseV() -> Bool {
        let consumed = suppressVRepeat
        suppressVRepeat = false
        return consumed
    }

    mutating func releaseCommand(now: TimeInterval) -> Bool {
        guard let deadline else { return false }
        self.deadline = nil
        return now <= deadline
    }

    // Retain suppression of a previously swallowed V autorepeat until its
    // release or a fresh non-repeat V. Cancellation can never request paste.
    mutating func cancel() { deadline = nil }
}

@MainActor
private final class AttendedGuestView: VZVirtualMachineView {
    var commandPasteEnabled = true { didSet { if !commandPasteEnabled { shortcut.cancel() } } }
    var passwordTyping = false
    private var blockedReturns = Set<UInt16>()

    func suppressReturn(_ code: UInt16, down: Bool, repeatKey: Bool = false) -> Bool {
        guard code == 36 || code == 76 else { return false }
        if !down { return blockedReturns.remove(code) != nil }
        if !repeatKey { blockedReturns.remove(code) }
        if passwordTyping { blockedReturns.insert(code) }
        return blockedReturns.contains(code)
    }
    var canBeginCommandPaste: (() -> Bool)?
    var requestPaste: (() -> Void)?
    private var shortcut = CommandPasteRequest()

    private func handleShortcut(_ event: NSEvent) -> Bool {
        guard commandPasteEnabled, CommandPasteRequest.matches(event), canBeginCommandPaste?() == true else { return false }
        shortcut.begin(repeated: event.isARepeat, now: ProcessInfo.processInfo.systemUptime)
        return true
    }

    private var focusedAndActive: Bool {
        NSApp.isActive && window?.isKeyWindow == true && window?.firstResponder === self
    }

    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        if focusedAndActive, suppressReturn(event.keyCode, down: true, repeatKey: event.isARepeat) { return true }
        if focusedAndActive, event.keyCode == 9, event.isARepeat, shortcut.consumeVRepeat(repeated: true) { return true }
        if handleShortcut(event) { return true }
        return super.performKeyEquivalent(with: event)
    }

    override func keyDown(with event: NSEvent) {
        if suppressReturn(event.keyCode, down: true, repeatKey: event.isARepeat) { return }
        if focusedAndActive, event.keyCode == 9, shortcut.consumeVRepeat(repeated: event.isARepeat) { return }
        if handleShortcut(event) { return }
        shortcut.cancel()
        super.keyDown(with: event)
    }

    override func keyUp(with event: NSEvent) {
        if suppressReturn(event.keyCode, down: false) { return }
        if event.keyCode == 9 && shortcut.releaseV() { return }
        super.keyUp(with: event)
    }

    override func flagsChanged(with event: NSEvent) {
        super.flagsChanged(with: event)
        guard shortcut.pending else { return }
        let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        if flags.isEmpty {
            if shortcut.releaseCommand(now: ProcessInfo.processInfo.systemUptime) { requestPaste?() }
        } else if flags != .command { shortcut.cancel() }
    }

    func cancelCommandPaste() { shortcut.cancel() }

    // Synthetic delivery is already checked by FirstBoot. Bypass the host
    // shortcut interceptor so its repeat/release state remains physical only.
    func deliver(_ events: [NSEvent]) {
        for event in events {
            switch event.type {
            case .keyDown: super.keyDown(with: event)
            case .keyUp: super.keyUp(with: event)
            case .flagsChanged: super.flagsChanged(with: event)
            default: return
            }
        }
    }
}

@MainActor
private final class GuestWindow: NSWindow {
    weak var guestView: NSView?
    weak var toolbarView: NSView?
    var guestFocusLost: (() -> Void)?
    private var guestFocusEligible = false

    override func makeFirstResponder(_ responder: NSResponder?) -> Bool {
        let hadGuestFocus = firstResponder === guestView
        let changed = super.makeFirstResponder(responder)
        if firstResponder === guestView, guestView != nil { guestFocusEligible = true }
        else if !toolbarHasFocus { guestFocusEligible = false }
        if hadGuestFocus && firstResponder !== guestView { guestFocusLost?() }
        return changed
    }

    private var toolbarHasFocus: Bool {
        guard let toolbarView, let focused = firstResponder as? NSView else { return false }
        return focused === toolbarView || focused.isDescendant(of: toolbarView)
    }

    // An explicit toolbar action may return host focus to the same guest view
    // after keyboard navigation to a control. Never select a guest field.
    func focusGuestForToolbarAction() -> Bool {
        guard isKeyWindow, let guestView else { return false }
        if firstResponder === guestView { return true }
        guard guestFocusEligible, toolbarHasFocus else { return false }
        return makeFirstResponder(guestView) && firstResponder === guestView
    }

    func forgetGuestFocus() { guestFocusEligible = false }
}

@MainActor
private final class ToolbarStack: NSStackView {
    private var secondary: [NSView] = []
    private var overflow: NSView?
    private var expandedWidth: CGFloat = 0

    func configure(primary: [NSView], secondary: [NSView], overflow: NSView) {
        self.secondary = secondary
        self.overflow = overflow
        orientation = .horizontal
        alignment = .centerY
        spacing = 6
        edgeInsets = NSEdgeInsets(top: 3, left: 8, bottom: 3, right: 8)
        for item in primary + secondary + [overflow] {
            // Let the window reach its minimum size before layout moves the
            // secondary actions into More. Primary actions must remain intact.
            let priority: NSLayoutConstraint.Priority = secondary.contains { $0 === item } ? .defaultLow : .required
            item.setContentCompressionResistancePriority(priority, for: .horizontal)
            addArrangedSubview(item)
        }
        let expanded = primary + secondary
        expandedWidth = expanded.reduce(16 + CGFloat(expanded.count - 1) * spacing) {
            $0 + $1.intrinsicContentSize.width
        }
        overflow.isHidden = true
    }

    override func layout() {
        let compact = bounds.width < expandedWidth
        for item in secondary { item.isHidden = compact }
        overflow?.isHidden = !compact
        super.layout()
    }
}

@MainActor
private final class CredentialControls: NSObject, NSPopoverDelegate {
    let view = ToolbarStack()
    private let username = NSTextField(labelWithString: "Guest username: qk-admin")
    private let reveal = NSButton(title: "Reveal Password", target: nil, action: nil)
    private let typePassword = NSButton(title: "Type Password", target: nil, action: nil)
    private let typeInstaller = NSButton(title: "Type Installer Command", target: nil, action: nil)
    private let paste = NSButton(title: "Paste", target: nil, action: nil)
    private let copy = NSButton(title: "Copy", target: nil, action: nil)
    private let shortcutChoice = NSButton(checkboxWithTitle: "⌘V host text", target: nil, action: nil)
    private let shortcutItem = NSMenuItem(title: "⌘V host text", action: nil, keyEquivalent: "")
    var onShortcutChange: ((Bool) -> Void)?
    private var shortcutEnabled = true
    private let more = NSPopUpButton(frame: .zero, pullsDown: true)
    private let value = NSTextField(labelWithString: "")
    private let popover = NSPopover()
    private var credential: CredentialVisibility
    private var timer: Timer?
    private let type: (GuestInput) -> Void
    private let copyAction: (() -> Void)?

    init(password: String, copyAction: (() -> Void)? = nil, type: @escaping (GuestInput) -> Void) {
        credential = CredentialVisibility(password)
        self.type = type
        self.copyAction = copyAction
        super.init()
        username.font = .systemFont(ofSize: 12, weight: .semibold)
        for (button, action, hint) in [
            (reveal, #selector(toggle), "Show the private guest password for up to 15 seconds"),
            (typePassword, #selector(sendPassword), "Click the guest password field first. US or ABC keyboard; no submission."),
            (typeInstaller, #selector(sendInstaller), "Click the guest Terminal prompt first. Types the reviewed command without Return."),
            (paste, #selector(sendPaste), "Explicitly read one short plain-text host clipboard snippet and type it into the focused guest field."),
            (copy, #selector(requestCopy), "Enable Queuekeeper Copy inside guest Finder first. Select guest text, click Copy, then press Command-C in the guest."),
        ] {
            button.target = self
            button.action = action
            button.keyEquivalent = ""
            button.bezelStyle = .rounded
            button.controlSize = .small
            button.font = .systemFont(ofSize: 12)
            button.toolTip = hint
            button.setAccessibilityHelp(hint)
        }
        more.controlSize = .small
        more.addItem(withTitle: "More")
        var menuActions = [(typeInstaller.title, #selector(sendInstaller)), (paste.title, #selector(sendPaste))]
        if copyAction != nil { menuActions.append((copy.title, #selector(requestCopy))) }
        for (title, action) in menuActions {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            more.menu?.addItem(item)
        }
        shortcutChoice.target = self
        shortcutChoice.action = #selector(toggleShortcut)
        shortcutChoice.controlSize = .small
        shortcutChoice.font = .systemFont(ofSize: 12)
        shortcutChoice.state = .on
        let shortcutHint = "Type host text with Command-V in this guest on Command release; US or ABC keyboard, no automatic Return."
        shortcutChoice.toolTip = shortcutHint
        shortcutChoice.setAccessibilityHelp(shortcutHint)
        shortcutItem.target = self
        shortcutItem.action = #selector(toggleShortcut)
        shortcutItem.state = .on
        shortcutItem.toolTip = shortcutHint
        more.menu?.addItem(shortcutItem)
        more.setAccessibilityLabel("More guest text actions")
        let secondary = copyAction == nil ? [typeInstaller, paste, shortcutChoice] : [typeInstaller, paste, copy, shortcutChoice]
        view.configure(primary: [username, reveal, typePassword], secondary: secondary, overflow: more)
        value.font = .monospacedSystemFont(ofSize: 15, weight: .regular)
        value.isSelectable = false
        value.setAccessibilityLabel("Guest password")
        let body = NSViewController()
        let box = NSView(frame: NSRect(x: 0, y: 0, width: 320, height: 48))
        value.translatesAutoresizingMaskIntoConstraints = false
        box.addSubview(value)
        NSLayoutConstraint.activate([value.centerXAnchor.constraint(equalTo: box.centerXAnchor),
                                     value.centerYAnchor.constraint(equalTo: box.centerYAnchor)])
        body.view = box
        popover.contentViewController = body
        popover.contentSize = box.frame.size
        // Clicking the guest field must leave this visible for manual entry.
        // The helper owns dismissal on explicit hide, timeout and deactivation.
        popover.behavior = .applicationDefined
        popover.delegate = self
    }

    @objc private func toggle() {
        if credential.revealed { hide(); return }
        guard credential.available, view.window?.isKeyWindow == true, NSApp.isActive else { return }
        credential.toggle()
        value.stringValue = credential.display
        reveal.title = "Hide Password"
        popover.show(relativeTo: reveal.bounds, of: reveal, preferredEdge: .maxY)
        let timeout = Timer(timeInterval: 15, target: self, selector: #selector(expired(_:)), userInfo: nil, repeats: false)
        timer = timeout
        RunLoop.main.add(timeout, forMode: .common)
    }

    @objc private func expired(_ timer: Timer) { hide() }
    @objc private func toggleShortcut() {
        shortcutEnabled.toggle()
        shortcutChoice.state = shortcutEnabled ? .on : .off
        shortcutItem.state = shortcutChoice.state
        onShortcutChange?(shortcutEnabled)
    }

    @objc private func sendPassword() { if let password = credential.typingValue { hide(); type(.password(password)) } }
    @objc private func sendInstaller() { hide(); type(.text(installerCommand)) }
    @objc private func sendPaste() { hide(); type(.clipboard) }
    @objc private func requestCopy() { hide(); copyAction?() }

    func copyRequest(_ nonce: Data) -> Data? {
        guard let password = credential.typingValue else { return nil }
        return SetupCopy.request(nonce, credential: password)
    }

    func permittedCopy(_ data: Data) -> String? {
        guard let password = credential.typingValue else { return nil }
        return SetupCopy.permittedText(data, credential: password)
    }

    func popoverDidClose(_ notification: Notification) { mask() }

    private func mask() {
        timer?.invalidate()
        timer = nil
        credential.hide()
        value.stringValue = ""
        reveal.title = "Reveal Password"
    }

    func hide() {
        mask()
        if popover.isShown { popover.close() }
    }

    func clear() {
        hide()
        credential.clear()
        for button in [reveal, typePassword, typeInstaller, paste, copy, shortcutChoice] { button.isEnabled = false }
        more.isEnabled = false
    }
}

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
    private weak var guestView: AttendedGuestView?
    private var window: GuestWindow?
    private var credentialControls: CredentialControls?
    private var typingTask: Task<Void, Never>?
    private var copyTask: Task<Void, Never>?
    private var copyToken: UUID?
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
        let view = AttendedGuestView()
        view.virtualMachine = vm
        view.capturesSystemKeys = false
        guestView = view
        let password = GuestPassword.generate()
        let copyAvailable = ["qk-guest-copy", "Enable Queuekeeper Copy.command", "qk-guest-copy-source.json"].allSatisfy {
            FileManager.default.fileExists(atPath: materials.appendingPathComponent($0).path)
        }
        let copyAction: (() -> Void)? = copyAvailable ? { [weak self] in self?.requestGuestCopy() } : nil
        let controls = CredentialControls(password: password, copyAction: copyAction) { [weak self] input in self?.typeIntoGuest(input) }
        credentialControls = controls
        controls.onShortcutChange = { [weak view] enabled in view?.commandPasteEnabled = enabled }
        view.canBeginCommandPaste = { [weak self, weak view, weak vm] in
            guard let self, let view, let vm, let window = self.window, self.typingTask == nil, self.copyTask == nil else { return false }
            return self.typingAllowed(view, window, vm, requiredModifiers: .command)
        }
        view.requestPaste = { [weak self] in self?.typeIntoGuest(.clipboard, toolbarAction: false) }
        let content = NSView()
        for child: NSView in [controls.view, view] {
            child.translatesAutoresizingMaskIntoConstraints = false
            content.addSubview(child)
        }
        NSLayoutConstraint.activate([
            controls.view.topAnchor.constraint(equalTo: content.topAnchor),
            controls.view.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            controls.view.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            view.topAnchor.constraint(equalTo: controls.view.bottomAnchor),
            view.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            view.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            view.bottomAnchor.constraint(equalTo: content.bottomAnchor),
        ])
        let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width: 960, height: 720)
        let guestWindow = GuestWindow(contentRect: NSRect(x: 0, y: 0, width: min(960, visible.width - 20),
                                                        height: min(720, visible.height - 40)),
                                   styleMask: [.titled, .closable, .miniaturizable, .resizable],
                                   backing: .buffered, defer: false)
        guestWindow.title = "Queuekeeper — disconnected guest setup"
        guestWindow.contentView = content
        guestWindow.guestView = view
        guestWindow.toolbarView = controls.view
        guestWindow.guestFocusLost = { [weak self] in self?.cancelTyping() }
        guestWindow.contentMinSize = NSSize(width: 540, height: 360)
        guestWindow.delegate = self
        guestWindow.center()
        guestWindow.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        window = guestWindow
        guard !interrupted else { finish(2); return }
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

    private func supportedKeyboard() -> Bool {
        guard let input = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(),
              let raw = TISGetInputSourceProperty(input, kTISPropertyInputSourceID) else { return false }
        let identifier = Unmanaged<CFString>.fromOpaque(raw).takeUnretainedValue() as String
        return ["com.apple.keylayout.US", "com.apple.keylayout.ABC"].contains(identifier)
    }

    private func typingAllowed(_ view: VZVirtualMachineView, _ window: NSWindow, _ vm: VZVirtualMachine,
                               requiredModifiers: NSEvent.ModifierFlags = []) -> Bool {
        TypingContext(active: NSApp.isActive, keyWindow: window.isKeyWindow,
                      guestFocused: window.firstResponder === view, running: vm.state == .running,
                      sameGuest: self.window === window && guestView === view && view.window === window
                          && machine === vm && view.virtualMachine === vm,
                      supportedLayout: supportedKeyboard(),
                      modifiersClear: NSEvent.modifierFlags.intersection([.shift, .control, .option, .command, .capsLock, .function]) == requiredModifiers,
                      interrupted: interrupted).permitted
    }

    private func typingStatus(_ message: String) { window?.subtitle = message }

    private func typeIntoGuest(_ input: GuestInput, toolbarAction: Bool = true) {
        guard typingTask == nil, copyTask == nil else { typingStatus("A guest text action is already in progress."); return }
        guard NSApp.isActive, let view = guestView, let window, let vm = machine,
              (!toolbarAction || window.focusGuestForToolbarAction()), typingAllowed(view, window, vm) else {
            typingStatus("Refused: focus the guest field, select US or ABC, and release modifiers.")
            return
        }
        let text: String
        switch input {
        case .text(let value), .password(let value): text = value
        // Only an explicit toolbar or enabled, released guest shortcut can
        // enter this path, and only after the live focus checks above.
        case .clipboard: text = NSPasteboard.general.string(forType: .string) ?? ""
        }
        guard let keys = GuestKey.prepare(text) else {
            typingStatus("Refused: use 1–256 printable US keyboard characters, without line breaks.")
            return
        }
        let edges = keys.flatMap(\.edges)
        guard edges.allSatisfy({ $0.event(windowNumber: window.windowNumber) != nil }) else {
            typingStatus("Refused: the complete snippet could not be encoded as guest keystrokes.")
            return
        }
        let passwordTyping = input.isPassword
        view.passwordTyping = passwordTyping
        typingStatus(passwordTyping ? "Typing password… wait before pressing Return." : "Typing into the focused guest view; check the destination.")
        typingTask = Task { @MainActor [weak self, weak view, weak window, weak vm] in
            guard let self else { return }
            var pressed = GuestPressedKeys()
            defer {
                // Even if host focus moved, release only in the original live
                // guest view. Never send text to a different VM or window.
                if let view, let window, let vm, self.guestView === view,
                   self.machine === vm, self.window === window, view.window === window,
                   view.virtualMachine === vm, vm.state == .running {
                    for release in pressed.releases.reversed() {
                        if let event = release.event(windowNumber: window.windowNumber) { view.deliver([event]) }
                    }
                }
                view?.passwordTyping = false
                self.typingTask = nil
            }
            for edge in edges {
                guard !Task.isCancelled, let view, let window, let vm,
                      self.typingAllowed(view, window, vm), let event = edge.event(windowNumber: window.windowNumber) else {
                    self.typingStatus("Typing stopped; inspect the guest field before continuing.")
                    return
                }
                view.deliver([event])
                pressed.delivered(edge)
                do { try await Task.sleep(for: .milliseconds(passwordTyping ? 50 : 25)) }
                catch { self.typingStatus("Typing stopped; inspect the guest field before continuing."); return }
            }
            self.typingStatus(passwordTyping ? "Password keystrokes sent. Terminal may show nothing; press Return yourself now." : "Keystrokes sent; verify the guest field before submitting.")
        }
    }

    private func copyAllowed(_ view: AttendedGuestView, _ window: GuestWindow, _ vm: VZVirtualMachine) -> Bool {
        NSApp.isActive && window.isKeyWindow && window.firstResponder === view && vm.state == .running &&
            self.window === window && guestView === view && view.window === window && machine === vm &&
            view.virtualMachine === vm && !interrupted
    }

    private func requestGuestCopy() {
        guard typingTask == nil, copyTask == nil else { typingStatus("A guest text action is already in progress."); return }
        guard NSApp.isActive, let view = guestView, let window, let vm = machine,
              window.focusGuestForToolbarAction(), copyAllowed(view, window, vm),
              let socket = vm.socketDevices.first as? VZVirtioSocketDevice else {
            typingStatus("Copy refused: select text and focus the running guest."); return
        }
        let token = UUID()
        copyToken = token
        typingStatus("Connecting to the guest Copy companion…")
        copyTask = Task { @MainActor [weak self, weak view, weak window, weak vm] in
            guard let self else { return }
            defer {
                if self.copyToken == token { self.copyToken = nil; self.copyTask = nil }
            }
            do {
                let connection = try await socket.connect(toPort: SetupCopy.port)
                defer { connection.close() }
                guard !Task.isCancelled, self.copyToken == token, let view, let window, let vm,
                      self.copyAllowed(view, window, vm) else { return }
                let wire = SetupCopyWire(fd: connection.fileDescriptor)
                try wire.prepare()
                let nonce = SetupCopy.nonce()
                let acknowledgementDeadline = ProcessInfo.processInfo.systemUptime + 3
                guard let request = self.credentialControls?.copyRequest(nonce) else { throw CopyWireError.refused }
                try await wire.send(request, deadline: acknowledgementDeadline)
                let ack = try await wire.receive(SetupCopy.ackSize, deadline: acknowledgementDeadline)
                guard let before = SetupCopy.acknowledged(ack, nonce: nonce), self.copyAllowed(view, window, vm),
                      self.copyToken == token, !Task.isCancelled else { throw CopyWireError.refused }
                self.typingStatus("Press ⌘C in the guest now to copy the selected text.")
                let deadline = ProcessInfo.processInfo.systemUptime + SetupCopy.timeout
                let header = try await wire.receive(SetupCopy.replySize, deadline: deadline)
                guard let reply = SetupCopy.replyHeader(header, nonce: nonce, before: before) else { throw CopyWireError.refused }
                let data = try await wire.receive(reply.length, deadline: deadline)
                guard !Task.isCancelled, self.copyToken == token, self.copyAllowed(view, window, vm),
                      let text = self.credentialControls?.permittedCopy(data) else { throw CopyWireError.refused }
                // Never read the host clipboard in this path. Only the explicit,
                // fresh, bounded guest reply can replace it.
                let clipboard = NSPasteboard.general
                clipboard.clearContents()
                guard clipboard.setString(text, forType: .string) else { throw CopyWireError.refused }
                self.typingStatus("Copied fresh guest text to the host clipboard.")
            } catch CopyWireError.expired {
                if self.copyToken == token { self.typingStatus("Copy timed out; select guest text and try again.") }
            } catch CopyWireError.refused {
                if self.copyToken == token { self.typingStatus("Copy refused: no permitted fresh plain text was received.") }
            } catch {
                if self.copyToken == token { self.typingStatus("Copy failed: enable the guest companion, select text and try again.") }
            }
        }
        // A delayed connection cannot complete a stale request, even if VZ
        // reports it after cancellation. The task closes that late connection.
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(25))
            if let self, self.copyToken == token { self.cancelCopy(); self.typingStatus("Copy timed out; no guest text was transferred.") }
        }
    }

    private func cancelCopy() {
        guard copyToken != nil else { return }
        copyToken = nil
        copyTask?.cancel()
        copyTask = nil
        typingStatus("Copy cancelled; no guest text was transferred.")
    }

    private func deactivateControls() {
        window?.forgetGuestFocus()
        credentialControls?.hide()
        cancelTyping()
    }

    private func cancelTyping() {
        guestView?.cancelCommandPaste()
        typingTask?.cancel()
        cancelCopy()
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool { false }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply { .terminateCancel }
    func windowDidResignKey(_ notification: Notification) { deactivateControls() }
    func windowDidMiniaturize(_ notification: Notification) { deactivateControls() }
    func applicationDidResignActive(_ notification: Notification) { deactivateControls() }

    private func interruption() {
        interrupted = true
        deactivateControls()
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
        cancelTyping()
        credentialControls?.clear()
        // Only fixed lifecycle facts, never secrets or framework errors, leave the helper.
        if let marker { print(marker) }
        else if code == 2 && !startRequested { print("qk-first-boot-not-started-v1") }
        exit(code)
    }
}

#if QK_TEST_FIRST_BOOT_CONTROLS
private final class SyntheticFocusView: NSView {
    override var acceptsFirstResponder: Bool { true }
}

private var credential = CredentialVisibility("synthetic-test-password")
precondition(!credential.revealed && credential.display != "synthetic-test-password")
credential.toggle()
precondition(credential.revealed && credential.display == "synthetic-test-password")
credential.toggle()
precondition(!credential.revealed && credential.display != "synthetic-test-password")
credential.toggle()
credential.hide()
precondition(!credential.revealed && credential.display != "synthetic-test-password")
credential.toggle()
precondition(credential.display == "synthetic-test-password")
credential.clear()
credential.toggle()
precondition(!credential.available && !credential.revealed && credential.display != "synthetic-test-password")
precondition(credential.typingValue == nil)
precondition(GuestKey.prepare(installerCommand)?.map(\.character) == Array(installerCommand))
precondition(GuestKey.prepare("Aa !\"")?.map(\.code) == [0, 0, 49, 18, 39])
precondition(GuestKey.prepare("Aa !\"")?.map(\.shifted) == [true, false, false, true, true])
for rejected in ["", "a\n", "a\r", "a\t", "a\u{1b}", "aé", "K", "🧪", String(repeating: "a", count: 257)] {
    precondition(GuestKey.prepare(rejected) == nil)
}
for unavailable in -1..<8 {
    let condition = (0..<8).map { $0 != unavailable }
    let context = TypingContext(active: condition[0], keyWindow: condition[1], guestFocused: condition[2],
                                running: condition[3], sameGuest: condition[4], supportedLayout: condition[5],
                                modifiersClear: condition[6], interrupted: !condition[7])
    precondition(context.permitted == (unavailable == -1))
}
private var shortcut = CommandPasteRequest()
shortcut.begin(repeated: true, now: 1)
precondition(!shortcut.pending && !shortcut.releaseCommand(now: 1) && !shortcut.releaseV())
shortcut.begin(repeated: false, now: 1)
shortcut.begin(repeated: true, now: 2)
precondition(shortcut.pending && shortcut.releaseV() && shortcut.releaseCommand(now: 2) && !shortcut.pending)
precondition(!shortcut.releaseCommand(now: 2) && !shortcut.releaseV())
// The key equivalent may never deliver a V keyUp. Release of Command is enough.
shortcut.begin(repeated: false, now: 3)
precondition(shortcut.releaseCommand(now: 4) && !shortcut.pending)
precondition(shortcut.consumeVRepeat(repeated: true) && !shortcut.consumeVRepeat(repeated: false))
shortcut.begin(repeated: false, now: 5)
precondition(!shortcut.releaseCommand(now: 9) && !shortcut.pending)
shortcut.begin(repeated: false, now: 10)
shortcut.cancel()
precondition(!shortcut.releaseCommand(now: 10) && shortcut.releaseV())
MainActor.assumeIsolated {
    _ = NSApplication.shared
    let key = GuestKey.prepare("!")!.first!
    let events = key.edges.map { $0.event(windowNumber: 0)! }
    precondition(events.map(\.type) == [.flagsChanged, .keyDown, .keyUp, .flagsChanged])
    precondition(events.map(\.keyCode) == [56, 18, 18, 56])
    precondition(events.map { $0.modifierFlags.contains(.shift) } == [true, true, true, false])
    precondition(events[1].characters == "!" && events[1].charactersIgnoringModifiers == "!")
    precondition(events.map { $0.modifierFlags.rawValue } == [0x20002, 0x20002, 0x20002, 0])
    let password = GuestPassword.generate()
    precondition(password.count == GuestPassword.length && password.allSatisfy { GuestPassword.alphabet.contains($0) })
    let oldAlphabet = Set("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789")
    let newAlphabet = Set(GuestPassword.alphabet)
    precondition(oldAlphabet.count == 57 && newAlphabet.count == GuestPassword.alphabet.count)
    precondition(Double(GuestPassword.length) * log2(Double(newAlphabet.count)) >= 24 * log2(Double(oldAlphabet.count)))
    let revealWidth = (password as NSString).size(withAttributes: [.font: NSFont.monospacedSystemFont(ofSize: 15, weight: .regular)]).width
    precondition(revealWidth + 24 <= 320)
    for text in [installerCommand, "AaZz !@#\"", password] {
        let keys = GuestKey.prepare(text)!
        let edges = keys.flatMap(\.edges)
        precondition(edges.filter { $0.type == .keyDown }.map(\.text).joined() == text)
        precondition(edges.allSatisfy { $0.code != 36 && $0.code != 76 })
        var pressed = GuestPressedKeys()
        for edge in edges {
            pressed.delivered(edge)
            precondition(pressed.releases.allSatisfy { $0.type != .keyDown })
            var settled = pressed
            for release in pressed.releases.reversed() { settled.delivered(release) }
            precondition(settled.releases.isEmpty)
        }
        precondition(pressed.releases.isEmpty)
    }
    let installerKeys = GuestKey.prepare(installerCommand)!
    let expectedShiftedCodes: [Character: UInt16] = ["V": 9, "M": 46, "S": 1, "F": 3, "\"": 39]
    let shiftedInstaller = installerKeys.filter(\.shifted)
    precondition(Set(shiftedInstaller.map(\.character)) == Set(expectedShiftedCodes.keys))
    for key in shiftedInstaller {
        precondition(key.code == expectedShiftedCodes[key.character])
        let physical = key.edges.map { $0.event(windowNumber: 0)! }
        precondition(physical.map(\.keyCode) == [56, key.code, key.code, 56])
        precondition(physical.map { $0.modifierFlags.rawValue } == [0x20002, 0x20002, 0x20002, 0])
    }
    precondition(GuestKey.prepare(password)!.allSatisfy { !$0.shifted })
    precondition(GuestKey.prepare(installerCommand)!.filter { $0.character == "\"" }.allSatisfy { $0.shifted && $0.code == 39 })

    for (flags, expected) in [(NSEvent.ModifierFlags.command, true), ([], false), ([.command, .shift], false),
                              ([.command, .option], false), ([.command, .capsLock], false)] {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags,
                                     timestamp: 0, windowNumber: 0, context: nil, characters: "v",
                                     charactersIgnoringModifiers: "v", isARepeat: false, keyCode: 9)!
        precondition(CommandPasteRequest.matches(event) == expected)
    }
    let shortcutView = AttendedGuestView()
    precondition(shortcutView.commandPasteEnabled)
    shortcutView.passwordTyping = true
    for code: UInt16 in [36, 76] {
        precondition(shortcutView.suppressReturn(code, down: true))
        shortcutView.passwordTyping = false
        precondition(shortcutView.suppressReturn(code, down: true, repeatKey: true))
        precondition(shortcutView.suppressReturn(code, down: false))
        precondition(!shortcutView.suppressReturn(code, down: true))
        shortcutView.passwordTyping = true
    }
    shortcutView.passwordTyping = false
    shortcutView.canBeginCommandPaste = { true }
    var pasteRequests = 0
    shortcutView.requestPaste = { pasteRequests += 1 }
    let commandV = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
                                    timestamp: 0, windowNumber: 0, context: nil, characters: "v",
                                    charactersIgnoringModifiers: "v", isARepeat: false, keyCode: 9)!
    let commandUp = NSEvent.keyEvent(with: .flagsChanged, location: .zero, modifierFlags: [],
                                      timestamp: 0, windowNumber: 0, context: nil, characters: "",
                                      charactersIgnoringModifiers: "", isARepeat: false, keyCode: 55)!
    precondition(shortcutView.performKeyEquivalent(with: commandV))
    precondition(pasteRequests == 0)
    shortcutView.flagsChanged(with: commandUp)
    shortcutView.flagsChanged(with: commandUp)
    precondition(pasteRequests == 1)
    precondition(shortcutView.performKeyEquivalent(with: commandV))
    shortcutView.commandPasteEnabled = false
    shortcutView.flagsChanged(with: commandUp)
    precondition(pasteRequests == 1 && shortcutView.virtualMachine == nil)
    let nonce = Data(repeating: 0x91, count: SetupCopy.nonceSize)
    let different = Data(repeating: 0x92, count: SetupCopy.nonceSize)
    let request = SetupCopy.requestFields(SetupCopy.request(nonce, credential: "synthetic-credential")!)!
    precondition(request.nonce == nonce)
    precondition(SetupCopy.requestFields(Data("wrong".utf8)) == nil)
    precondition(SetupCopy.permittedInGuest(Data("ordinary text".utf8), request: request))
    precondition(!SetupCopy.permittedInGuest(Data("prefix SYNTHETIC-\nCREDENTIAL suffix".utf8), request: request))
    let acknowledgement = SetupCopy.acknowledgement(nonce, before: 42)
    precondition(SetupCopy.acknowledged(acknowledgement, nonce: nonce) == 42)
    precondition(SetupCopy.acknowledged(acknowledgement, nonce: different) == nil)
    let plain = Data("synthetic guest text\nline two".utf8)
    let reply = SetupCopy.reply(nonce, before: 42, after: 43, text: plain)!
    let header = Data(reply.prefix(SetupCopy.replySize))
    precondition(SetupCopy.replyHeader(header, nonce: nonce, before: 42)?.length == plain.count)
    precondition(SetupCopy.replyHeader(header, nonce: different, before: 42) == nil)
    precondition(SetupCopy.replyHeader(header, nonce: nonce, before: 41) == nil)
    precondition(SetupCopy.replyHeader(Data(header.dropLast()), nonce: nonce, before: 42) == nil)
    var oversizedHeader = Data(header.dropLast(4))
    oversizedHeader.append(contentsOf: [0, 0, 16, 1])
    precondition(SetupCopy.replyHeader(oversizedHeader, nonce: nonce, before: 42) == nil)
    precondition(SetupCopy.reply(nonce, before: 42, after: 42, text: plain) == nil)
    precondition(SetupCopy.reply(nonce, before: 42, after: 43, text: Data(repeating: 65, count: SetupCopy.maxBytes + 1)) == nil)
    precondition(SetupCopy.validText(Data([0xc0, 0xaf])) == nil)
    precondition(SetupCopy.validText(Data([65, 0, 66])) == nil)
    precondition(SetupCopy.freshText(before: 42, after: 42, confirmed: 42, items: 1, data: plain) == nil)
    precondition(SetupCopy.freshText(before: 42, after: 43, confirmed: 44, items: 1, data: plain) == nil)
    precondition(SetupCopy.freshText(before: 42, after: 43, confirmed: 43, items: 2, data: plain) == nil)
    precondition(SetupCopy.freshText(before: 42, after: 43, confirmed: 43, items: 1, data: nil) == nil)
    precondition(SetupCopy.freshText(before: 42, after: 43, confirmed: 43, items: 1, data: plain) == plain)
    precondition(SetupCopy.permittedText(plain, credential: "synthetic-credential") != nil)
    precondition(SetupCopy.permittedText(Data("prefix SYNTHETIC-\nCREDENTIAL suffix".utf8), credential: "synthetic-credential") == nil)
    let controls = CredentialControls(password: "synthetic-test-password") { _ in preconditionFailure("unexpected typing") }
    let window = GuestWindow(contentRect: NSRect(x: 0, y: 0, width: 960, height: 360),
                          styleMask: [.titled, .resizable], backing: .buffered, defer: false)
    let content = NSView()
    window.contentView = content
    window.contentMinSize = NSSize(width: 540, height: 360)
    controls.view.translatesAutoresizingMaskIntoConstraints = false
    content.addSubview(controls.view)
    NSLayoutConstraint.activate([
        controls.view.topAnchor.constraint(equalTo: content.topAnchor),
        controls.view.leadingAnchor.constraint(equalTo: content.leadingAnchor),
        controls.view.trailingAnchor.constraint(equalTo: content.trailingAnchor),
    ])
    for (width, expected) in [(960.0, 6), (540.0, 4), (960.0, 6)] {
        window.setContentSize(NSSize(width: width, height: 360))
        content.layoutSubtreeIfNeeded()
        controls.view.needsLayout = true
        content.layoutSubtreeIfNeeded()
        let visible = controls.view.arrangedSubviews.filter { !$0.isHidden }
        precondition(abs(controls.view.bounds.width - width) < 1)
        precondition(controls.view.bounds.height < 32)
        precondition(visible.count == expected)
        precondition(visible.allSatisfy { $0.frame.minX >= -1 && $0.frame.maxX <= width + 1 })
        precondition(visible.allSatisfy { $0.frame.width >= $0.intrinsicContentSize.width - 1 })
        let buttons = visible.compactMap { ($0 as? NSButton)?.title }
        precondition(buttons == (width == 540 ? ["Reveal Password", "Type Password", "More"] :
                                ["Reveal Password", "Type Password", "Type Installer Command", "Paste", "⌘V host text"]))
    }
    let guest = SyntheticFocusView(frame: .zero)
    let other = SyntheticFocusView(frame: .zero)
    content.addSubview(guest)
    content.addSubview(other)
    window.guestView = guest
    window.toolbarView = controls.view
    var focusLost = 0
    window.guestFocusLost = { focusLost += 1 }
    precondition(window.makeFirstResponder(guest) && window.firstResponder === guest)
    precondition(window.makeFirstResponder(other) && window.firstResponder === other)
    precondition(focusLost == 1 && !window.focusGuestForToolbarAction())
    precondition(!window.isVisible)
    controls.clear()
    controls.view.removeFromSuperview()
    var copyClicks = 0
    let copyControls = CredentialControls(password: "synthetic-credential", copyAction: { copyClicks += 1 }) {
        _ in preconditionFailure("unexpected typing")
    }
    copyControls.view.translatesAutoresizingMaskIntoConstraints = false
    content.addSubview(copyControls.view)
    NSLayoutConstraint.activate([
        copyControls.view.topAnchor.constraint(equalTo: content.topAnchor),
        copyControls.view.leadingAnchor.constraint(equalTo: content.leadingAnchor),
        copyControls.view.trailingAnchor.constraint(equalTo: content.trailingAnchor),
    ])
    var shortcutChanges: [Bool] = []
    copyControls.onShortcutChange = { shortcutChanges.append($0) }
    for (width, expected) in [(960.0, 7), (540.0, 4), (960.0, 7)] {
        window.setContentSize(NSSize(width: width, height: 360))
        content.layoutSubtreeIfNeeded()
        copyControls.view.needsLayout = true
        content.layoutSubtreeIfNeeded()
        let visible = copyControls.view.arrangedSubviews.filter { !$0.isHidden }
        precondition(visible.count == expected && copyControls.view.bounds.height < 32)
        precondition(visible.allSatisfy { $0.frame.minX >= -1 && $0.frame.maxX <= width + 1 })
        let buttons = visible.compactMap { ($0 as? NSButton)?.title }
        precondition(buttons == (width == 540 ? ["Reveal Password", "Type Password", "More"] :
                                ["Reveal Password", "Type Password", "Type Installer Command", "Paste", "Copy", "⌘V host text"]))
        if width == 540 {
            let menu = visible.compactMap { $0 as? NSPopUpButton }.first!.menu!
            precondition(menu.items.map(\.title) == ["More", "Type Installer Command", "Paste", "Copy", "⌘V host text"])
            let item = menu.items.last!
            precondition(item.state == .off)
            precondition(NSApp.sendAction(item.action!, to: item.target, from: item))
            precondition(item.state == .on)
        } else {
            let checkbox = visible.compactMap { $0 as? NSButton }.first { $0.title == "⌘V host text" }!
            precondition(checkbox.state == .on)
            if shortcutChanges.isEmpty {
                checkbox.performClick(nil)
                precondition(checkbox.state == .off)
            }
        }
    }
    precondition(shortcutChanges == [false, true])
    let copyButton = copyControls.view.arrangedSubviews.compactMap { $0 as? NSButton }.first { $0.title == "Copy" }!
    copyButton.performClick(nil)
    precondition(copyClicks == 1 && copyControls.permittedCopy(plain) != nil)
    copyControls.clear()
    precondition(copyControls.permittedCopy(plain) == nil)
}
#else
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
#endif
