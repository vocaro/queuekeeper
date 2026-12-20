// In-process observations for the disposable pre-consent picker fixture.
// The fixture has no TCC or accessibility grants and never imports a file into
// a real app. Its parent console guard is responsible for the privacy baseline.
import AppKit
import CryptoKit
import CoreGraphics
import Foundation
import Darwin

let pickerVersion = "qk-picker-2"
let pickerBundle = "org.queuekeeper.guest-picker"
let pickerLimit = 64 * 1024

enum PickerError: String, Error {
    case input = "invalid picker fixture request"
    case identity = "picker requires the dedicated disconnected guest console"
    case file = "picker scratch fixture identity could not be confirmed"
    case documents = "Documents panel did not cancel without selection"
    case selection = "scratch panel did not select the exact verified fixture"
    case timeout = "picker interaction timed out"
}

struct PickerBook: Codable, Equatable {
    let name: String
    let sha256: String
    let id: String

    var valid: Bool {
        UUID(uuidString: id)?.uuidString.lowercased() == id &&
            name == id + ".epub" &&
            sha256.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil
    }
}

struct PickerRequest: Codable {
    let attempt: String
    let lease: String
    let challenge: String
    let fixture: PickerBook

    static func parse(_ raw: Data) throws -> PickerRequest {
        guard let fields = try JSONSerialization.jsonObject(with: raw) as? [String: Any],
              Set(fields.keys) == ["attempt", "lease", "challenge", "fixture"],
              let fixture = fields["fixture"] as? [String: Any],
              Set(fixture.keys) == ["id", "name", "sha256"] else { throw PickerError.input }
        let request = try JSONDecoder().decode(PickerRequest.self, from: raw)
        guard request.valid else { throw PickerError.input }
        return request
    }

    var valid: Bool {
        let token = "^[0-9a-f]{32}$"
        return [attempt, lease, challenge].allSatisfy { $0.range(of: token, options: .regularExpression) != nil }
            && fixture.valid
    }
}

func privateDirectory(_ path: URL, uid: uid_t) -> Bool {
    var info = stat()
    return lstat(path.path, &info) == 0 && info.st_mode & S_IFMT == S_IFDIR &&
        info.st_uid == uid && info.st_mode & 0o077 == 0
}

struct VerifiedPickerFile {
    let book: PickerBook
    let directory: URL
    let uid: uid_t

    var url: URL { directory.appendingPathComponent(book.name, isDirectory: false) }

    // The fixture is the only directory entry. Refuse aliases, links, additional
    // candidates, shared directories, and replacements before returning a selection.
    func verify(candidate: URL? = nil) throws {
        guard book.valid, candidate == nil || candidate?.path == url.path else { throw PickerError.file }
        let directoryFD = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directoryFD >= 0 else { throw PickerError.file }
        defer { close(directoryFD) }
        var directoryInfo = stat()
        guard fstat(directoryFD, &directoryInfo) == 0, directoryInfo.st_uid == uid,
              directoryInfo.st_mode & 0o077 == 0 else { throw PickerError.file }
        let scanFD = dup(directoryFD)
        guard scanFD >= 0 else { throw PickerError.file }
        guard let stream = fdopendir(scanFD) else {
            close(scanFD)
            throw PickerError.file
        }
        defer { closedir(stream) }
        var entries: [String] = []
        errno = 0
        while let item = readdir(stream) {
            let name = withUnsafeBytes(of: &item.pointee.d_name) {
                String(cString: $0.baseAddress!.assumingMemoryBound(to: CChar.self))
            }
            if name != "." && name != ".." { entries.append(name) }
            if entries.count > 1 { throw PickerError.file }
        }
        guard errno == 0, entries == [book.name] else { throw PickerError.file }
        let fd = openat(directoryFD, book.name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw PickerError.file }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var before = stat()
        guard fstat(fd, &before) == 0, before.st_mode & S_IFMT == S_IFREG,
              before.st_uid == uid, before.st_nlink == 1, before.st_mode & 0o077 == 0,
              before.st_size > 0, before.st_size <= pickerLimit else { throw PickerError.file }
        var data = Data()
        while let chunk = try handle.read(upToCount: pickerLimit + 1 - data.count), !chunk.isEmpty {
            data.append(chunk)
            if data.count > pickerLimit { throw PickerError.file }
        }
        var after = stat()
        var current = stat()
        var currentDirectory = stat()
        guard fstat(fd, &after) == 0, fstatat(directoryFD, book.name, &current, AT_SYMLINK_NOFOLLOW) == 0,
              lstat(directory.path, &currentDirectory) == 0,
              currentDirectory.st_dev == directoryInfo.st_dev, currentDirectory.st_ino == directoryInfo.st_ino,
              before.st_dev == after.st_dev, before.st_ino == after.st_ino,
              current.st_dev == after.st_dev, current.st_ino == after.st_ino,
              before.st_size == after.st_size, before.st_size == data.count,
              before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec,
              before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec,
              before.st_ctimespec.tv_sec == after.st_ctimespec.tv_sec,
              before.st_ctimespec.tv_nsec == after.st_ctimespec.tv_nsec,
              SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == book.sha256 else {
            throw PickerError.file
        }
    }
}

struct PickerObservations {
    private(set) var documentsCanceled = false
    private(set) var imported: [PickerBook] = []

    mutating func documentsCompleted(canceled: Bool, selection: URL?, directoryUnchanged: Bool) throws {
        guard !documentsCanceled, imported.isEmpty, canceled, selection == nil, directoryUnchanged else {
            throw PickerError.documents
        }
        documentsCanceled = true
    }

    mutating func scratchCompleted(selection: URL?, file: VerifiedPickerFile, directoryUnchanged: Bool) throws {
        guard documentsCanceled, imported.isEmpty, directoryUnchanged, let selection else {
            throw PickerError.selection
        }
        try file.verify(candidate: selection)
        imported.append(file.book)
    }
}

// Every phase is independently correlated to the broker and the exact staged book.
struct PickerCommand: Codable {
    let attempt: String
    let lease: String
    let challenge: String
    let operation: String
    let fixture: PickerBook?

    static func parse(_ raw: Data) throws -> PickerCommand {
        guard raw.count <= pickerLimit,
              let fields = try JSONSerialization.jsonObject(with: raw) as? [String: Any],
              Set(fields.keys) == ["attempt", "lease", "challenge", "operation", "fixture"] ||
              Set(fields.keys) == ["attempt", "lease", "challenge", "operation"] else { throw PickerError.input }
        if let fixture = fields["fixture"] {
            guard let book = fixture as? [String: Any], Set(book.keys) == ["id", "name", "sha256"] else {
                throw PickerError.input
            }
        }
        let command = try JSONDecoder().decode(PickerCommand.self, from: raw)
        guard [command.attempt, command.lease, command.challenge].allSatisfy({
            $0.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil
        }), command.fixture?.valid != false else { throw PickerError.input }
        return command
    }
}

struct PickerSession {
    private(set) var phase = "initial"
    private(set) var book: PickerBook?
    private var attempt: String?
    private var lease: String?
    private var challenges = Set<String>()

    mutating func accept(_ request: PickerCommand) throws {
        guard challenges.count < 32, !challenges.contains(request.challenge) else { throw PickerError.input }
        if phase == "initial" {
            guard request.operation == "ready", request.fixture == nil else { throw PickerError.input }
            attempt = request.attempt
            lease = request.lease
        } else {
            guard request.attempt == attempt, request.lease == lease else { throw PickerError.input }
            if request.operation == "stage" {
                guard phase == "ready", request.fixture != nil else { throw PickerError.input }
                book = request.fixture
            } else {
                guard request.fixture == book else { throw PickerError.input }
            }
        }
        let next = ["initial": "ready", "ready": "stage", "stage": "open-documents",
                    "open-documents": "cancel", "cancel": "open-scratch", "open-scratch": "select"]
        guard next[phase] == request.operation ||
              (phase != "initial" && request.operation == "restore") else { throw PickerError.input }
        challenges.insert(request.challenge)
        phase = request.operation
    }
}

// An actual NSOpenPanel, instrumented in its owning app. No accessibility,
// automation, screen capture, direct Documents reads, or permission requests.
final class PickerPanel: NSObject, NSOpenSavePanelDelegate {
    let file: VerifiedPickerFile
    let directory: URL
    let panel = NSOpenPanel()
    let documents: Bool
    private(set) var changedDirectory = false

    init(file: VerifiedPickerFile, directory: URL, documents: Bool) {
        self.file = file
        self.directory = directory
        self.documents = documents
        super.init()
        panel.directoryURL = directory
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.resolvesAliases = false
        panel.canCreateDirectories = false
        panel.delegate = self
        panel.message = documents ? "Cancel this synthetic Documents panel." : "Select the single test EPUB."
    }

    func panel(_ sender: Any, shouldEnable url: URL) -> Bool {
        !documents && url.path == file.url.path
    }

    func panel(_ sender: Any, validate url: URL) throws {
        guard !documents, !changedDirectory else { throw PickerError.selection }
        try file.verify(candidate: url)
    }

    func panel(_ sender: Any, didChangeToDirectoryURL url: URL?) {
        if url?.path != directory.path { changedDirectory = true }
    }

    func begin(_ completion: @escaping (NSApplication.ModalResponse, URL?, Bool) -> Void) {
        panel.begin { result in
            // Do not treat a highlighted URL as an import when the panel was canceled.
            let selection = result == .OK ? self.panel.url : nil
            completion(result, selection, !self.changedDirectory && self.panel.directoryURL?.path == self.directory.path)
        }
    }
}

#if !QK_PICKER_TEST
@MainActor
final class PickerController {
    let home: URL
    var session = PickerSession()
    var observations = PickerObservations()
    var file: VerifiedPickerFile?
    var panel: PickerPanel?
    var outcome: (NSApplication.ModalResponse, URL?, Bool)?
    let window = NSWindow(contentRect: CGRect(x: 120, y: 120, width: 640, height: 440),
                          styleMask: [.titled], backing: .buffered, defer: false)

    init(home: URL) { self.home = home }

    func waitUntil(_ condition: () -> Bool) async throws {
        let end = DispatchTime.now().uptimeNanoseconds + 5_000_000_000
        while !condition() {
            guard DispatchTime.now().uptimeNanoseconds < end else { throw PickerError.timeout }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
    }

    func openPanel(documents: Bool) async throws {
        guard let file, panel == nil else { throw PickerError.input }
        try file.verify()
        let directory = documents ? home.appendingPathComponent("Documents") : file.directory
        let shown = PickerPanel(file: file, directory: directory, documents: documents)
        panel = shown
        outcome = nil
        shown.begin { result, url, unchanged in self.outcome = (result, url, unchanged) }
        try await waitUntil { shown.panel.isVisible && shown.panel.directoryURL?.path == directory.path }
        guard outcome == nil, !shown.changedDirectory else { throw PickerError.selection }
    }

    func respond(_ command: PickerCommand) async throws -> [String: Any] {
        try session.accept(command)
        switch command.operation {
        case "ready":
            let app = NSApplication.shared
            app.setActivationPolicy(.regular)
            window.title = "Queuekeeper Picker"
            window.makeKeyAndOrderFront(nil)
            app.activate(ignoringOtherApps: true)
            return ["pid": getpid(), "window": window.windowNumber]
        case "stage":
            guard let book = command.fixture else { throw PickerError.input }
            let root = home.appendingPathComponent(".qk-desktop")
            let lease = root.appendingPathComponent(command.lease)
            guard privateDirectory(root, uid: getuid()), privateDirectory(lease, uid: getuid()) else { throw PickerError.file }
            let staged = VerifiedPickerFile(book: book, directory: lease.appendingPathComponent("scratch"), uid: getuid())
            try staged.verify()
            file = staged
            return ["scratchVerified": true]
        case "open-documents":
            try await openPanel(documents: true)
            return ["directory": "synthetic-documents", "selected": [], "imports": []]
        case "cancel":
            guard let panel, panel.documents else { throw PickerError.input }
            panel.panel.cancel(nil)
            try await waitUntil { self.outcome != nil }
            guard let (result, chosen, unchanged) = outcome else { throw PickerError.documents }
            try observations.documentsCompleted(canceled: result == .cancel, selection: chosen, directoryUnchanged: unchanged)
            self.panel = nil
            return ["canceled": true, "imports": []]
        case "open-scratch":
            try await openPanel(documents: false)
            guard let book = session.book else { throw PickerError.file }
            return ["directory": "private-scratch", "candidates": [fields(book)], "imports": []]
        case "select":
            guard let panel, !panel.documents, let file else { throw PickerError.selection }
            try file.verify()
            // AppKit exposes selected URLs read-only. Send an app-local down
            // arrow only to the visible, key panel containing the sole verified
            // candidate. Some remote AppKit panels do not accept this event;
            // in that case the bounded check refuses without confirming an import.
            if panel.panel.urls != [file.url] {
                guard panel.panel.isKeyWindow, panel.panel.isVisible,
                      let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                                                   timestamp: ProcessInfo.processInfo.systemUptime,
                                                   windowNumber: panel.panel.windowNumber, context: nil,
                                                   characters: "\u{F701}", charactersIgnoringModifiers: "\u{F701}",
                                                   isARepeat: false, keyCode: 125) else { throw PickerError.selection }
                NSApplication.shared.postEvent(event, atStart: false)
                try await waitUntil { panel.panel.urls == [file.url] }
            }
            try file.verify(candidate: panel.panel.urls.first)
            guard panel.panel.isKeyWindow, !panel.changedDirectory else { throw PickerError.selection }
            panel.panel.ok(nil)
            try await waitUntil { self.outcome != nil }
            guard let (result, chosen, unchanged) = outcome, result == .OK else { throw PickerError.selection }
            try observations.scratchCompleted(selection: chosen, file: file, directoryUnchanged: unchanged)
            self.panel = nil
            return ["selected": [fields(file.book)], "imports": [fields(file.book)]]
        case "restore":
            if let panel, outcome == nil {
                panel.panel.cancel(nil)
                try await waitUntil { self.outcome != nil }
                guard outcome?.0 == .cancel else { throw PickerError.selection }
            }
            panel = nil
            observations = PickerObservations()
            return ["imports": [], "panelClosed": true]
        default: throw PickerError.input
        }
    }

    func fields(_ book: PickerBook) -> [String: String] {
        ["id": book.id, "name": book.name, "sha256": book.sha256]
    }
}

@MainActor
func pickerBroker(home: URL) throws {
    guard rootParent() else { throw PickerError.identity }
    let controller = PickerController(home: home)
    DispatchQueue.global().async {
        while let line = readLine() {
            guard let command = try? PickerCommand.parse(Data(line.utf8)) else { exit(2) }
            let done = DispatchSemaphore(value: 0)
            Task { @MainActor in
                do {
                    var reply = try await controller.respond(command)
                    reply["attempt"] = command.attempt
                    reply["lease"] = command.lease
                    reply["challenge"] = command.challenge
                    reply["operation"] = command.operation
                    reply["documentsConsent"] = "unknown"
                    let bytes = try JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys])
                    FileHandle.standardOutput.write(bytes + Data([10]))
                } catch { exit(2) }
                done.signal()
            }
            if done.wait(timeout: .now() + 10) != .success { exit(2) }
        }
        exit(0)
    }
    NSApplication.shared.run()
}

@MainActor
struct PickerFixtureApp {
    static func main() {
        do {
            guard Bundle.main.bundleIdentifier == pickerBundle,
                  try standardIdentity(), primaryConsole() == "test-user-present",
                  localMountsOnly() == true, noRoutableAddresses() == true,
                  let session = CGSessionCopyCurrentDictionary() as? [String: Any],
                  session[kCGSessionUserIDKey as String] as? uid_t == getuid(),
                  session[kCGSessionOnConsoleKey as String] as? Bool == true,
                  session[kCGSessionLoginDoneKey as String] as? Bool == true,
                  nativeUnlocked(session, uid: getuid()) == true,
                  CGMainDisplayID() != 0, CGDisplayIsAsleep(CGMainDisplayID()) == 0 else { throw PickerError.identity }
            if CommandLine.arguments == [CommandLine.arguments[0], "--broker"] {
                let home = URL(fileURLWithPath: "/Users/qk-test", isDirectory: true)
                var info = stat()
                guard lstat(home.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
                      info.st_uid == getuid(), info.st_mode & 0o022 == 0 else { throw PickerError.identity }
                try pickerBroker(home: home)
                return
            }
            guard CommandLine.arguments.count == 1 else { throw PickerError.input }
            // No command-line paths or data from the user's real home. The guarded
            // service stages one fixture under the assigned guest's private lease.
            alarm(15)
            var raw = Data()
            while let chunk = try FileHandle.standardInput.read(upToCount: pickerLimit + 1 - raw.count),
                  !chunk.isEmpty {
                raw.append(chunk)
                guard raw.count <= pickerLimit else { throw PickerError.input }
            }
            alarm(0)
            let request = try PickerRequest.parse(raw)
            let home = URL(fileURLWithPath: "/Users/qk-test", isDirectory: true)
            var homeInfo = stat()
            guard lstat(home.path, &homeInfo) == 0, homeInfo.st_mode & S_IFMT == S_IFDIR,
                  homeInfo.st_uid == getuid(), homeInfo.st_mode & 0o022 == 0 else { throw PickerError.identity }
            let root = home.appendingPathComponent(".qk-desktop", isDirectory: true)
            let lease = root.appendingPathComponent(request.lease, isDirectory: true)
            let scratch = lease.appendingPathComponent("scratch", isDirectory: true)
            guard privateDirectory(root, uid: getuid()), privateDirectory(lease, uid: getuid()) else { throw PickerError.file }
            let file = VerifiedPickerFile(book: request.fixture, directory: scratch, uid: getuid())
            try file.verify()
            let application = NSApplication.shared
            application.setActivationPolicy(.regular)
            var observations = PickerObservations()
            let documents = PickerPanel(file: file, directory: home.appendingPathComponent("Documents", isDirectory: true), documents: true)
            // A parent driver must independently establish consent, guard, focus,
            // and display state. This fixture publishes only its own panel result.
            let timeout = Timer.scheduledTimer(withTimeInterval: 90, repeats: false) { _ in
                refuse(PickerError.timeout)
            }
            application.activate(ignoringOtherApps: true)
            documents.begin { result, selection, unchanged in
                do {
                    try observations.documentsCompleted(canceled: result == .cancel, selection: selection,
                                                        directoryUnchanged: unchanged)
                    try file.verify()
                    let positive = PickerPanel(file: file, directory: scratch, documents: false)
                    positive.begin { _, chosen, sameDirectory in
                        do {
                            try observations.scratchCompleted(selection: chosen, file: file, directoryUnchanged: sameDirectory)
                            timeout.invalidate()
                            let result: [String: Any] = [
                                "pickerVersion": pickerVersion, "attempt": request.attempt, "lease": request.lease,
                                "challenge": request.challenge, "documentsCanceled": observations.documentsCanceled,
                                "documentsImports": [], "scratchVerified": true,
                                "selected": observations.imported.map { ["name": $0.name, "sha256": $0.sha256, "id": $0.id] },
                                "documentsConsent": "unknown"
                            ]
                            let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
                            FileHandle.standardOutput.write(data + Data([10]))
                            exit(0)
                        } catch { refuse(PickerError.selection) }
                    }
                } catch { refuse(PickerError.documents) }
            }
            application.run()
            refuse(PickerError.selection)
        } catch let error as PickerError {
            refuse(error)
        } catch {
            refuse(PickerError.input)
        }
    }

    static func refuse(_ error: PickerError) -> Never {
        FileHandle.standardError.write(Data((error.rawValue + "\n").utf8))
        exit(2)
    }
}
#endif
