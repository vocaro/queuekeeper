// An attended first boot of a pristine, operator-approved, standalone Tart VM.
// The disposable setup password is rotated inside the reviewed installer before testing.
import AppKit
import Carbon
import Foundation
import Virtualization
import Darwin

// Construct the same options for both the actual boot and the synthetic control test.
private func initialGuestOptions(password: String) throws -> VZMacOSVirtualMachineStartOptions {
    let guest = VZMacGuestProvisioningOptions()
    guest.fullName = "Queuekeeper Test Administrator"
    guest.username = "qk-admin"
    guest.password = password
    guest.logsInAutomatically = true
    guest.enablesRemoteLogin = false
    let options = VZMacOSVirtualMachineStartOptions()
    try options.setGuestProvisioning(guest)
    return options
}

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
    // NX_DEVICELCMDKEYMASK, likewise for the left Command key.
    static let leftCommand = NSEvent.ModifierFlags(rawValue: NSEvent.ModifierFlags.command.rawValue | 0x00000008)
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
        for (key, own) in [(UInt16(56), GuestEdge.leftShift), (UInt16(55), GuestEdge.leftCommand)]
            where type == .flagsChanged && code == key && flags.contains(own) {
            return GuestEdge(type: .flagsChanged, code: code, flags: flags.subtracting(own), text: "")
        }
        return nil
    }
}

// How the window opens the reviewed launcher by itself. The framework reports
// nothing about the guest's screen, so these are typed blind and repeated until
// the launcher answers through the status folder. No step types a credential.
private enum LaunchStep {
    case keys([GuestEdge])
    case pause(Int)

    static let attempts = 20
    static let launcher = "/Volumes/My Shared Files/bootstrap/Install Queuekeeper CLI.command"

    static func press(_ code: UInt16, _ text: String, command: Bool = false, shift: Bool = false) -> LaunchStep {
        var edges: [GuestEdge] = []
        var flags: NSEvent.ModifierFlags = []
        if command { flags.formUnion(GuestEdge.leftCommand); edges.append(GuestEdge(type: .flagsChanged, code: 55, flags: flags, text: "")) }
        if shift { flags.formUnion(GuestEdge.leftShift); edges.append(GuestEdge(type: .flagsChanged, code: 56, flags: flags, text: "")) }
        edges.append(GuestEdge(type: .keyDown, code: code, flags: flags, text: text))
        edges.append(GuestEdge(type: .keyUp, code: code, flags: flags, text: text))
        for edge in edges.reversed() where edge.type == .flagsChanged { if let release = edge.release { edges.append(release) } }
        return .keys(edges)
    }

    static func type(_ text: String) -> LaunchStep { .keys((GuestKey.prepare(text) ?? []).flatMap(\.edges)) }

    // Finder's Go to Folder first, as it needs no search index; then Spotlight
    // and Terminal, for a guest whose Finder is not in front.
    static func plan(_ attempt: Int) -> [LaunchStep] {
        let escape = press(53, "\u{1b}"), enter = press(36, "\r")
        if attempt.isMultiple(of: 2) {
            return [escape, .pause(500), press(5, "g", command: true, shift: true), .pause(2000),
                    type(launcher), .pause(1500), enter, .pause(2500), press(31, "o", command: true)]
        }
        return [escape, .pause(500), press(49, " ", command: true), .pause(2000), type("Terminal"), .pause(2500),
                enter, .pause(6000), type("open \"" + launcher + "\""), .pause(500), enter]
    }
}

// Facts the guest leaves in its status folder. Only these names and when they
// were written count; nothing the guest wrote is read or shown.
private struct SetupSignals {
    enum Fact: String, CaseIterable { case launched, consent, choice, password, working, refused, finished }
    let directory: URL
    private var seen: [Fact: timespec] = [:]

    init(_ directory: URL) { self.directory = directory }

    mutating func poll() -> [Fact] {
        var fresh: [(Fact, timespec)] = []
        for fact in Fact.allCases {
            var info = stat()
            guard lstat(directory.appendingPathComponent(fact.rawValue).path, &info) == 0,
                  (info.st_mode & S_IFMT) == S_IFREG else { continue }
            let written = info.st_mtimespec
            if let last = seen[fact], last.tv_sec == written.tv_sec, last.tv_nsec == written.tv_nsec { continue }
            seen[fact] = written
            fresh.append((fact, written))
        }
        return fresh.sorted { ($0.1.tv_sec, $0.1.tv_nsec) < ($1.1.tv_sec, $1.1.tv_nsec) }.map(\.0)
    }
}

// The setup holds the whole Mac, so nothing waits for a person longer than this.
private struct PersonWait {
    // tart_first_boot.NEEDS says each of these in the error that ends the setup.
    enum Need: String, CaseIterable { case window, installer, launcher, consent, choice, password, refused }
    enum Step { case quiet, remind, expired }
    static let limit: TimeInterval = 900
    static let reminder: TimeInterval = 180
    let need: Need
    private let deadline: TimeInterval
    private var due: TimeInterval

    init(_ need: Need, now: TimeInterval) {
        self.need = need
        deadline = now + PersonWait.limit
        // These two pass in seconds unless macOS or sudo is asking something.
        due = now + ([.launcher, .consent].contains(need) ? 20 : 0)
    }

    mutating func step(now: TimeInterval) -> Step {
        if now >= deadline { return .expired }
        guard now >= due else { return .quiet }
        due = now + PersonWait.reminder
        return .remind
    }

    var status: String {
        let request = switch need {
        case .window: "Click the guest, use a US or ABC keyboard and release modifiers, so the installer can open."
        case .installer: "Open My Shared Files, bootstrap, Install Queuekeeper CLI in the guest's Finder."
        case .launcher: "The installer is starting. If guest Terminal asks for a password, type the administrator's."
        case .consent: "Creating the test account. If macOS asks about Terminal, click Allow."
        case .choice: "The installer asks how to go on. Answer 1 or 2 in guest Terminal."
        case .password: "Type the qk-test password in guest Terminal."
        case .refused: "The installer stopped. Read its message in guest Terminal, then reopen it."
        }
        return request + " The guest shuts down after \(Int(PersonWait.limit / 60)) minutes without that."
    }

    var spoken: String {
        switch need {
        case .window: "Queuekeeper: click the V M window so that setup can continue."
        case .installer: "Queuekeeper: the V M setup could not open its installer. Please open it yourself."
        case .launcher: "Queuekeeper: the V M setup is waiting for you. If the V M's Terminal asks for a password, type it."
        case .consent: "Queuekeeper: the V M setup is waiting for you. If the V M shows a permission question, click Allow."
        case .choice: "Queuekeeper: the V M setup asks how to go on. Answer in the V M's Terminal."
        case .password: "Queuekeeper: the V M setup needs the test account's password in the V M's Terminal."
        case .refused: "Queuekeeper: the V M setup stopped and needs you."
        }
    }
}

// What the setup waits for now, from the guest's facts and the window's own attempts.
private struct SetupProgress {
    private(set) var wait: PersonWait?
    private(set) var installerAnswered = false

    mutating func received(_ fact: SetupSignals.Fact, now: TimeInterval) {
        installerAnswered = true
        switch fact {
        case .launched: needs(.launcher, now: now)
        case .consent: needs(.consent, now: now)
        case .choice: needs(.choice, now: now)
        case .password: needs(.password, now: now)
        case .refused: needs(.refused, now: now)
        case .working, .finished: wait = nil
        }
    }

    // Asking for the same thing again does not extend its limit.
    mutating func needs(_ need: PersonWait.Need, now: TimeInterval) {
        if wait?.need != need { wait = PersonWait(need, now: now) }
    }

    mutating func met(_ need: PersonWait.Need) { if wait?.need == need { wait = nil } }

    mutating func step(now: TimeInterval) -> PersonWait.Step { wait?.step(now: now) ?? .quiet }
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

private let setupPassword = "queuekeeper"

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
            (reveal, #selector(toggle), "Show the disposable setup password for up to 15 seconds; the installer rotates it before testing"),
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
    private var signals: SetupSignals
    private var progress = SetupProgress()
    private var stopTask: Task<Void, Never>?
    private var speech: Process?
    private var configurationLock: ConfigurationLock?
    private var networkPeer: FileHandle?
    private var machine: VZVirtualMachine?
    private weak var guestView: AttendedGuestView?
    private var window: GuestWindow?
    private var credentialControls: CredentialControls?
    private var typingTask: Task<Void, Never>?
    private var copyTask: Task<Void, Never>?
    private var copyToken: UUID?
    private var interruptions: [DispatchSourceSignal] = []
    private var startRequested = false
    private var interrupted = false

    init(directory: URL, materials: URL, status: URL) {
        self.directory = directory
        self.materials = materials
        signals = SetupSignals(status)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        for number in [SIGINT, SIGTERM] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler { [weak self] in self?.interruption() }
            source.resume()
            interruptions.append(source)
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
        // The status folder is empty, private to this boot and the guest's only
        // writable share. The reviewed materials stay read-only.
        share.share = VZMultipleDirectoryShare(directories: ["bootstrap": VZSharedDirectory(url: materials, readOnly: true),
                                                             "status": VZSharedDirectory(url: signals.directory, readOnly: false)])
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
        let password = setupPassword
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
        guestWindow.subtitle = "Setup password: queuekeeper"
        guestWindow.contentView = content
        guestWindow.guestView = view
        guestWindow.toolbarView = controls.view
        guestWindow.guestFocusLost = { [weak self] in self?.cancelTyping() }
        guestWindow.contentMinSize = NSSize(width: 540, height: 360)
        guestWindow.delegate = self
        guestWindow.center()
        guestWindow.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        _ = guestWindow.makeFirstResponder(view)
        window = guestWindow
        guard !interrupted else { finish(2); return }
        let options = try initialGuestOptions(password: password)
        startRequested = true
        try await vm.start(options: options)
        if interrupted { interruption(); return }
        Task { @MainActor [weak self] in await self?.followGuest() }
        Task { @MainActor [weak self] in await self?.openInstaller() }
    }

    // Fixed sentences only, on the Mac whose screen shows the guest.
    private func announce(_ message: String) {
        speech?.terminate()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/say")
        process.arguments = [message]
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        speech = (try? process.run()) == nil ? nil : process
    }

    private func followGuest() async {
        while !interrupted, !Task.isCancelled {
            for fact in signals.poll() {
                if !progress.installerAnswered { typingTask?.cancel() }
                progress.received(fact, now: ProcessInfo.processInfo.systemUptime)
                if let wait = progress.wait { typingStatus(wait.status) }
                else if fact == .finished { typingStatus("Setup is finished. The guest is shutting down.") }
                else { typingStatus("The installer is running. Nothing to do for now.") }
            }
            switch progress.step(now: ProcessInfo.processInfo.systemUptime) {
            case .quiet: break
            case .remind:
                if let wait = progress.wait { typingStatus(wait.status); announce(wait.spoken) }
            case .expired:
                typingStatus("Nobody answered. The guest is shutting down.")
                announce("Queuekeeper: nobody answered the V M setup, so the V M is shutting down.")
                interruption()
                return
            }
            try? await Task.sleep(for: .seconds(1))
        }
    }

    // A signed-in guest asks for a minute before it shuts down, and may never do so.
    // An interrupted candidate is not used again, so it is then stopped outright, within
    // the minute that tart_first_boot.run leaves this helper to say that the guest stopped.
    // Without that word, the setup keeps the whole Mac reserved until it restarts.
    private func stopUnansweredGuest() async {
        try? await Task.sleep(for: .seconds(40))
        guard let machine, machine.canStop else { return }
        do {
            try await machine.stop()
            finish(2, marker: "qk-first-boot-interrupted-stopped-v1")
        } catch { finish(3) }
    }

    private func openInstaller() async {
        typingStatus("Starting the guest. The installer opens by itself; no typing is needed.")
        try? await Task.sleep(for: .seconds(60))
        var blocked = 0
        var attempt = 0
        while !progress.installerAnswered, !interrupted, attempt < LaunchStep.attempts {
            guard typingTask == nil, copyTask == nil, let view = guestView, let window, let vm = machine,
                  typingAllowed(view, window, vm) else {
                blocked += 1
                if blocked == 30 { progress.needs(.window, now: ProcessInfo.processInfo.systemUptime) }
                try? await Task.sleep(for: .seconds(1))
                continue
            }
            blocked = 0
            progress.met(.window)
            typingStatus("Opening the installer (attempt \(attempt + 1)). Please do not type in the guest.")
            let steps = LaunchStep.plan(attempt)
            let task = Task { @MainActor [weak self] in
                guard let self else { return }
                defer { self.typingTask = nil }
                for step in steps {
                    switch step {
                    case .pause(let milliseconds):
                        guard (try? await Task.sleep(for: .milliseconds(milliseconds))) != nil else { return }
                    case .keys(let edges):
                        guard await self.deliver(edges, to: view, in: window, of: vm, pace: 25) else { return }
                    }
                }
            }
            typingTask = task
            await task.value
            attempt += 1
            // The launcher answers before it does anything else.
            for _ in 0..<30 where !progress.installerAnswered && !interrupted { try? await Task.sleep(for: .seconds(1)) }
        }
        if !progress.installerAnswered && !interrupted {
            progress.needs(.installer, now: ProcessInfo.processInfo.systemUptime)
        }
    }

    // Deliver to one live, focused guest view, and release whatever is still
    // pressed there however it ends. Never send text to another VM or window.
    private func deliver(_ edges: [GuestEdge], to view: AttendedGuestView, in window: GuestWindow,
                         of vm: VZVirtualMachine, pace: Int) async -> Bool {
        var pressed = GuestPressedKeys()
        defer {
            if guestView === view, machine === vm, self.window === window, view.window === window,
               view.virtualMachine === vm, vm.state == .running {
                for release in pressed.releases.reversed() {
                    if let event = release.event(windowNumber: window.windowNumber) { view.deliver([event]) }
                }
            }
        }
        for edge in edges {
            guard !Task.isCancelled, typingAllowed(view, window, vm),
                  let event = edge.event(windowNumber: window.windowNumber) else { return false }
            view.deliver([event])
            pressed.delivered(edge)
            guard (try? await Task.sleep(for: .milliseconds(pace))) != nil else { return false }
        }
        return true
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
            defer {
                view?.passwordTyping = false
                self.typingTask = nil
            }
            guard let view, let window, let vm,
                  await self.deliver(edges, to: view, in: window, of: vm, pace: passwordTyping ? 50 : 25) else {
                self.typingStatus("Typing stopped; inspect the guest field before continuing.")
                return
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
        // For tart_first_boot.run, which says what the setup was waiting for when its limit ended it.
        if !interrupted, let wait = progress.wait {
            print("qk-first-boot-waiting-\(wait.need.rawValue)-v1")
            fflush(stdout)
        }
        interrupted = true
        deactivateControls()
        if !startRequested { finish(2); return }
        if let machine, machine.canRequestStop { try? machine.requestStop() }
        guard stopTask == nil else { return }
        stopTask = Task { @MainActor [weak self] in await self?.stopUnansweredGuest() }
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
        speech?.terminate()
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
    let password = setupPassword
    precondition(password == "queuekeeper")
    let options = try! initialGuestOptions(password: "synthetic-test-password")
    let provisioning = options.guestProvisioningOptions!
    precondition(provisioning.username == "qk-admin")
    precondition(provisioning.password == "synthetic-test-password")
    precondition(provisioning.logsInAutomatically && !provisioning.enablesRemoteLogin)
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
    precondition(GuestKey.prepare(LaunchStep.launcher) != nil)
    for attempt in 0..<2 {
        var typed = "", presses: [[UInt16]] = []
        for case .keys(let edges) in LaunchStep.plan(attempt) {
            precondition(!edges.isEmpty && edges.allSatisfy { $0.event(windowNumber: 0) != nil })
            // Every way of stopping part way releases the keys still pressed.
            var pressed = GuestPressedKeys()
            for edge in edges {
                pressed.delivered(edge)
                var settled = pressed
                for release in pressed.releases.reversed() { settled.delivered(release) }
                precondition(settled.releases.isEmpty)
            }
            precondition(pressed.releases.isEmpty && edges.last!.flags.isEmpty)
            typed += edges.filter { $0.type == .keyDown }.map(\.text).joined()
            presses.append(edges.map(\.code))
        }
        precondition(typed.contains(LaunchStep.launcher) && !typed.contains(password))
        precondition(presses.contains(attempt == 0 ? [55, 56, 5, 5, 56, 55] : [55, 49, 49, 55]))
    }
    if case .keys(let edges) = LaunchStep.press(5, "g", command: true, shift: true) {
        precondition(edges.map { $0.flags.rawValue } == [0x100008, 0x12000a, 0x12000a, 0x12000a, 0x100008, 0])
    }
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try! FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: folder) }
    var facts = SetupSignals(folder)
    func write(_ name: String, at time: Double) {
        let file = folder.appendingPathComponent(name)
        try! Data("x".utf8).write(to: file)
        try! FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: time)], ofItemAtPath: file.path)
    }
    precondition(facts.poll().isEmpty)
    write("consent", at: 200); write("launched", at: 100); write("unknown", at: 50)
    precondition(facts.poll() == [.launched, .consent] && facts.poll().isEmpty)
    write("consent", at: 300)
    precondition(facts.poll() == [.consent])
    try! FileManager.default.createSymbolicLink(at: folder.appendingPathComponent("refused"),
                                                withDestinationURL: folder.appendingPathComponent("consent"))
    precondition(facts.poll().isEmpty)

    // Every wait for a person speaks, repeats itself and ends by its limit.
    for need in PersonWait.Need.allCases {
        var wait = PersonWait(need, now: 1000), reminders: [TimeInterval] = [], ended: TimeInterval?
        for now in stride(from: 1000.0, through: 2000, by: 1) where ended == nil {
            switch wait.step(now: now) {
            case .quiet: break
            case .remind: reminders.append(now)
            case .expired: ended = now
            }
        }
        precondition(ended == 1900 && reminders.count == 5 && reminders[0] <= 1020)
        precondition(!wait.status.contains("Nothing to do") && wait.status.contains("after 15 minutes") && !wait.spoken.isEmpty)
    }
    // The same waits as the guest signals them through the folder, unanswered and answered in time.
    for (offset, (name, need)) in [("launched", PersonWait.Need.launcher), ("consent", .consent), ("choice", .choice),
                                   ("password", .password)].enumerated() {
        let time = Double(1000 + offset * 100)
        var progress = SetupProgress()
        write(name, at: time)
        for fact in facts.poll() { progress.received(fact, now: 0) }
        precondition(progress.installerAnswered && progress.wait?.need == need && progress.step(now: 899) == .remind)
        var unanswered = progress
        // A question asked again is still the same wait.
        write(name, at: time + 10)
        for fact in facts.poll() { unanswered.received(fact, now: 899) }
        precondition(unanswered.step(now: 900) == .expired)
        write("working", at: time + 20)
        for fact in facts.poll() { progress.received(fact, now: 899) }
        precondition(progress.wait == nil && progress.step(now: 5000) == .quiet)
    }
    var progress = SetupProgress()
    progress.received(.refused, now: 0)
    precondition(progress.step(now: 0) == .remind)
    // Reopening a stopped installer starts another wait, not an endless one.
    progress.received(.launched, now: 800)
    precondition(progress.step(now: 900) == .remind && progress.step(now: 1700) == .expired)
    // The window's own two waits, before the installer has answered.
    for need in [PersonWait.Need.window, .installer] {
        progress = SetupProgress()
        progress.needs(need, now: 0)
        precondition(!progress.installerAnswered && progress.step(now: 0) == .remind)
        progress.met(need == .window ? .installer : .window)
        precondition(progress.wait?.need == need)
        var unanswered = progress
        precondition(unanswered.step(now: 900) == .expired)
        if need == .window { progress.met(.window) } else { progress.received(.working, now: 899) }
        precondition(progress.wait == nil && progress.step(now: 5000) == .quiet)
    }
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
    if #available(macOS 27.0, *), CommandLine.arguments.count == 4 {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let delegate = FirstBoot(directory: URL(fileURLWithPath: CommandLine.arguments[1]),
                                 materials: URL(fileURLWithPath: CommandLine.arguments[2]),
                                 status: URL(fileURLWithPath: CommandLine.arguments[3]))
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    } else {
        exit(2)
    }
}
#endif
