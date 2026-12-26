// Native observations inside the root broker's hardened standard-user helper.
// No permission request, real-user action or host foreground hook is used.
import AppKit
import ApplicationServices
import CoreGraphics
import CoreServices
import CoreMedia
import CoreVideo
import CryptoKit
import Darwin
import Foundation
import IOKit.pwr_mgt
import ScreenCaptureKit

enum ConsoleRefusal: String, Error {
    case console, capture, notifications, consent, library, speech
    case guardLost = "guard"
    case automation, accessibility, screenCapture = "screen-capture"

    var reply: [String: String] {
        switch self {
        case .automation, .accessibility, .screenCapture:
            return ["permission": rawValue]
        default:
            return ["unsupported": rawValue]
        }
    }
}

// This latch can be set by workspace notifications, the display callback or
// an independent reading. Regaining focus never clears it.
final class FocusFence {
    private let lock = NSLock()
    private let target: pid_t
    private var lost = false
    private let onLoss: (() -> Void)?

    init(target: pid_t, onLoss: (() -> Void)? = nil) {
        self.target = target
        self.onLoss = onLoss
    }

    func activated(_ pid: pid_t?) {
        if pid != target { interrupt() }
    }

    func interrupt() {
        lock.lock()
        let first = !lost
        lost = true
        lock.unlock()
        if first { onLoss?() }
    }

    var intact: Bool {
        lock.lock()
        defer { lock.unlock() }
        return !lost
    }
}

final class ConsoleNotifications {
    let fence: FocusFence
    private var tokens: [NSObjectProtocol] = []
    private var lockToken: NSObjectProtocol?
    private var displayRegistered = false

    init(target: pid_t, onLoss: (() -> Void)? = nil) {
        fence = FocusFence(target: target, onLoss: onLoss)
        let center = NSWorkspace.shared.notificationCenter
        tokens.append(center.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) {
            [weak self] event in
            let app = event.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            self?.fence.activated(app?.processIdentifier)
        })
        for name in [NSWorkspace.sessionDidResignActiveNotification, NSWorkspace.willSleepNotification,
                     NSWorkspace.screensDidSleepNotification] {
            tokens.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                self?.fence.interrupt()
            })
        }
        tokens.append(center.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) {
            [weak self] event in
            if (event.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)?.processIdentifier == target {
                self?.fence.interrupt()
            }
        })
        lockToken = DistributedNotificationCenter.default().addObserver(
            forName: Notification.Name("com.apple.screenIsLocked"), object: nil, queue: .main) { [weak self] _ in
                self?.fence.interrupt()
            }
        let opaque = Unmanaged.passUnretained(fence).toOpaque()
        displayRegistered = CGDisplayRegisterReconfigurationCallback(interruptedDisplay, opaque) == .success
        if !displayRegistered { fence.interrupt() }
    }

    deinit {
        for token in tokens { NSWorkspace.shared.notificationCenter.removeObserver(token) }
        if let lockToken { DistributedNotificationCenter.default().removeObserver(lockToken) }
        if displayRegistered {
            CGDisplayRemoveReconfigurationCallback(interruptedDisplay, Unmanaged.passUnretained(fence).toOpaque())
        }
    }
}

func interruptedDisplay(_ display: CGDirectDisplayID, _ flags: CGDisplayChangeSummaryFlags,
                        _ context: UnsafeMutableRawPointer?) {
    if let context { Unmanaged<FocusFence>.fromOpaque(context).takeUnretainedValue().interrupt() }
}

struct WindowFact: Equatable {
    let number: CGWindowID
    let pid: pid_t
    let bounds: CGRect
}

func programName(_ pid: pid_t) -> String? {
    var path = [CChar](repeating: 0, count: 4096)
    guard proc_pidpath(pid, &path, UInt32(path.count)) > 0 else { return nil }
    return URL(fileURLWithPath: String(cString: path)).lastPathComponent
}

// Whether macOS shows a notification or asks something. The window list names
// its owner for people, in their language and with spaces ("Notification
// Center"), so the owner's program decides and the name is only a second way
// to recognize it. Widgets and the desktop are below layer 0.
func systemWindow(_ rows: [[String: Any]], except target: pid_t? = nil, program: (pid_t) -> String? = programName) -> Bool {
    let system = ["SecurityAgent", "UserNotificationCenter", "CoreServicesUIAgent", "NotificationCenter"]
    return rows.contains { row in
        guard let owner = row[kCGWindowOwnerPID as String] as? pid_t, owner != target,
              let layer = row[kCGWindowLayer as String] as? Int, layer >= 0,
              (row[kCGWindowAlpha as String] as? Double ?? 1) > 0 else { return false }
        let name = (row[kCGWindowOwnerName as String] as? String ?? "").replacingOccurrences(of: " ", with: "")
        return system.contains(name) || system.contains(program(owner) ?? "")
    }
}

func screenWindows() -> [[String: Any]]? {
    CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]
}

// The Dock keeps one transparent window over the whole display at its own
// level, whatever it shows, so that window covers nothing by itself. Its other
// windows, as for Mission Control, are at other levels and still count.
func dockBackdrop(_ owner: pid_t, layer: Int, bounds: CGRect, display: CGRect, program: (pid_t) -> String?) -> Bool {
    layer == Int(CGWindowLevelForKey(.dockWindow)) && bounds == display && program(owner) == "Dock"
}

// The part of the main display, in window list coordinates, that the menu bar
// and the visible Dock leave free. Nil when the screen cannot be read.
func freeArea(_ display: CGRect) -> CGRect? {
    guard let screen = NSScreen.screens.first, screen.frame.size == display.size else { return nil }
    let area = screen.visibleFrame
    return CGRect(x: display.minX + area.minX - screen.frame.minX, y: display.minY + screen.frame.maxY - area.maxY,
                  width: area.width, height: area.height)
}

// The ordered Quartz on-screen window list is independent of capture. Refuse
// unknown geometry, multiple candidates and anything overlapping the target.
func visibleWindow(_ rows: [[String: Any]], pid: pid_t, display: CGRect,
                   program: (pid_t) -> String? = programName) -> WindowFact? {
    // A system permission or notification window is unsafe anywhere on the
    // dedicated display, even if it does not overlap the test window.
    if systemWindow(rows, except: pid, program: program) { return nil }
    var candidates: [WindowFact] = []
    var earlier: [CGRect] = []
    for row in rows {
        guard let owner = row[kCGWindowOwnerPID as String] as? pid_t,
              let layer = row[kCGWindowLayer as String] as? Int,
              let alpha = row[kCGWindowAlpha as String] as? Double,
              let boundsDict = row[kCGWindowBounds as String] as? [String: Any],
              let bounds = CGRect(dictionaryRepresentation: boundsDict as CFDictionary),
              let number = row[kCGWindowNumber as String] as? CGWindowID else { return nil }
        if alpha <= 0 || bounds.isEmpty || dockBackdrop(owner, layer: layer, bounds: bounds, display: display, program: program) {
            continue
        }
        if owner == pid && layer == 0 {
            guard display.contains(bounds), bounds.width >= 16, bounds.height >= 16,
                  !earlier.contains(where: { $0.intersects(bounds) }) else { return nil }
            candidates.append(WindowFact(number: number, pid: owner, bounds: bounds))
        }
        earlier.append(bounds)
    }
    return candidates.count == 1 ? candidates[0] : nil
}

func virtualMac() -> Bool {
    var size = 0
    guard sysctlbyname("hw.model", nil, &size, nil, 0) == 0, 1 < size && size < 128 else { return false }
    var value = [CChar](repeating: 0, count: size)
    guard sysctlbyname("hw.model", &value, &size, nil, 0) == 0 else { return false }
    return String(cString: value).hasPrefix("VirtualMac")
}

func processStart(_ pid: pid_t) -> UInt64? {
    var info = proc_bsdinfo()
    let count = proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, Int32(MemoryLayout<proc_bsdinfo>.size))
    guard count == Int32(MemoryLayout<proc_bsdinfo>.size), info.pbi_uid == getuid(), info.pbi_start_tvsec > 0 else {
        return nil
    }
    return info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec
}

func axWindow(_ target: WindowFact) throws {
    guard AXIsProcessTrusted() else { throw ConsoleRefusal.accessibility }
    let application = AXUIElementCreateApplication(target.pid)
    AXUIElementSetMessagingTimeout(application, 1.0)
    var chosen: CFTypeRef?
    guard AXUIElementCopyAttributeValue(application, kAXFocusedWindowAttribute as CFString, &chosen) == .success,
          let chosen, CFGetTypeID(chosen) == AXUIElementGetTypeID() else { throw ConsoleRefusal.guardLost }
    let window = unsafeBitCast(chosen, to: AXUIElement.self)
    var pid: pid_t = 0
    var position: CFTypeRef?
    var extent: CFTypeRef?
    guard AXUIElementGetPid(window, &pid) == .success, pid == target.pid,
          AXUIElementCopyAttributeValue(window, kAXPositionAttribute as CFString, &position) == .success,
          AXUIElementCopyAttributeValue(window, kAXSizeAttribute as CFString, &extent) == .success,
          let position, let extent, CFGetTypeID(position) == AXValueGetTypeID(),
          CFGetTypeID(extent) == AXValueGetTypeID() else { throw ConsoleRefusal.guardLost }
    var point = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetValue(unsafeBitCast(position, to: AXValue.self), .cgPoint, &point),
          AXValueGetValue(unsafeBitCast(extent, to: AXValue.self), .cgSize, &size),
          CGRect(origin: point, size: size) == target.bounds else { throw ConsoleRefusal.guardLost }
}

func appleProperty(_ pid: pid_t, path: [FourCharCode]) throws -> NSAppleEventDescriptor {
    let target = NSAppleEventDescriptor(processIdentifier: pid)
    let eventClass = AEEventClass(kAECoreSuite)
    let eventID = AEEventID(kAEGetData)
    guard AEDeterminePermissionToAutomateTarget(target.aeDesc, eventClass, eventID, false) == noErr else {
        throw ConsoleRefusal.automation
    }
    var container = NSAppleEventDescriptor.null()
    for code in path {
        let property = NSAppleEventDescriptor.record()
        property.setDescriptor(NSAppleEventDescriptor(typeCode: DescType(cProperty)), forKeyword: AEKeyword(keyAEDesiredClass))
        property.setDescriptor(NSAppleEventDescriptor(enumCode: FourCharCode(formPropertyID)), forKeyword: AEKeyword(keyAEKeyForm))
        property.setDescriptor(NSAppleEventDescriptor(typeCode: code), forKeyword: AEKeyword(keyAEKeyData))
        property.setDescriptor(container, forKeyword: AEKeyword(keyAEContainer))
        guard let specifier = property.coerce(toDescriptorType: DescType(typeObjectSpecifier)) else { throw ConsoleRefusal.guardLost }
        container = specifier
    }
    let event = NSAppleEventDescriptor(eventClass: eventClass, eventID: eventID, targetDescriptor: target,
                                       returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
    event.setParam(container, forKeyword: AEKeyword(keyDirectObject))
    do {
        let reply = try event.sendEvent(options: [.waitForReply, .neverInteract], timeout: 2)
        guard (reply.paramDescriptor(forKeyword: AEKeyword(keyErrorNumber))?.int32Value ?? 0) == 0,
              let value = reply.paramDescriptor(forKeyword: AEKeyword(keyDirectObject)) else { throw ConsoleRefusal.guardLost }
        return value
    } catch { throw ConsoleRefusal.guardLost }
}

func automation(_ pid: pid_t) throws {
    // A successful noninteractive read is required in addition to preflight.
    guard let name = try appleProperty(pid, path: [DescType(pName)]).stringValue,
          !name.isEmpty else { throw ConsoleRefusal.guardLost }
}

struct VoicePublication {
    let pid: pid_t
    let start: UInt64
    let phrase: String
    let cursor: CGRect
}

func voiceRectangle(_ bytes: Data) -> CGRect? {
    guard bytes.count == 8 else { return nil }
    let input = Array(bytes)
    let words = stride(from: 0, to: 8, by: 2).map {
        CGFloat(Int16(bitPattern: UInt16(input[$0]) << 8 | UInt16(input[$0 + 1])))
    }
    guard words[2] > words[0], words[3] > words[1] else { return nil }
    return CGRect(x: words[1], y: words[0], width: words[3] - words[1], height: words[2] - words[0])
}

// VoiceOver's published last phrase and cursor are obtained from the identified
// system app. They are not read from project output or echoed from a request.
func voicePublication() throws -> VoicePublication {
    guard voiceState() == true,
          let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.VoiceOver").first,
          let start = processStart(app.processIdentifier) else { throw ConsoleRefusal.speech }
    let pid = app.processIdentifier
    // VoiceOver.sdef: last phrase (lapr), content (lptx), vo cursor (vocu), bounds (pbnd).
    let phrase = try appleProperty(pid, path: [0x6c617072, 0x6c707478])
    let bounds = try appleProperty(pid, path: [0x766f6375, 0x70626e64])
    guard let text = phrase.stringValue, !text.isEmpty, text.utf8.count <= 4096,
          bounds.descriptorType == DescType(typeRectangle), let cursor = voiceRectangle(bounds.data),
          voiceState() == true, processStart(pid) == start else { throw ConsoleRefusal.speech }
    return VoicePublication(pid: pid, start: start, phrase: text, cursor: cursor)
}

func freshVoicePublication(before: VoicePublication, after: VoicePublication, expected: String,
                           window: CGRect, uninterrupted: Bool, navigated: Bool) -> Bool {
    uninterrupted && navigated && before.pid == after.pid && before.start == after.start &&
        before.phrase != expected && after.phrase == expected && window.contains(after.cursor)
}

struct FrameFact {
    let time: UInt64
    let rgb: Data
}

final class FrameCollector: NSObject, SCStreamOutput, SCStreamDelegate {
    private let lock = NSLock()
    private var first: UInt64?
    private var latest: FrameFact?
    private var failed = false
    private var interrupted = false
    private var maximumAge: UInt64?
    private var onLoss: (() -> Void)?
    private var receivedAt: UInt64?
    private let clock: () -> UInt64

    init(clock: @escaping () -> UInt64 = { DispatchTime.now().uptimeNanoseconds }) {
        self.clock = clock
        super.init()
    }

    private func nonblank(_ data: Data) -> Bool {
        let pixels = Array(data)
        return pixels.count == 768 && stride(from: 3, to: pixels.count, by: 3).contains(where: {
            pixels[$0] != pixels[0] || pixels[$0 + 1] != pixels[1] || pixels[$0 + 2] != pixels[2]
        })
    }

    func armContinuous(maximumAge: UInt64, onLoss: @escaping () -> Void) {
        lock.lock()
        self.maximumAge = maximumAge
        self.onLoss = onLoss
        let now = clock()
        if failed || latest.map({ !nonblank($0.rgb) }) != false ||
            receivedAt.map({ now < $0 || now - $0 > maximumAge }) != false {
            interrupted = true
        }
        let lost = interrupted
        lock.unlock()
        if lost { onLoss() }
    }

    func record(_ frame: FrameFact) {
        lock.lock()
        let now = clock()
        let advancing = frame.rgb.count == 768 && frame.time > 0 && (latest?.time ?? 0) < frame.time
        let wasInterrupted = interrupted
        if let maximumAge, let receivedAt,
           now < receivedAt || now - receivedAt > maximumAge || (advancing && !nonblank(frame.rgb)) {
            interrupted = true
        }
        if advancing {
            if first == nil { first = frame.time }
            latest = frame
            receivedAt = now
        }
        let reportLoss = interrupted && !wasInterrupted ? onLoss : nil
        lock.unlock()
        reportLoss?()
    }

    var stoppedWithError: Bool {
        lock.lock()
        defer { lock.unlock() }
        return failed
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        lock.lock()
        failed = true
        let reportLoss = interrupted ? nil : onLoss
        interrupted = true
        lock.unlock()
        reportLoss?()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid,
              let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
              let info = attachments.first, let status = info[.status] as? Int,
              SCFrameStatus(rawValue: status) == .complete,
              let timestamp = info[.displayTime] as? UInt64,
              let buffer = CMSampleBufferGetImageBuffer(sampleBuffer),
              CVPixelBufferGetWidth(buffer) == 16, CVPixelBufferGetHeight(buffer) == 16,
              CVPixelBufferGetPixelFormatType(buffer) == kCVPixelFormatType_32BGRA,
              CVPixelBufferLockBaseAddress(buffer, .readOnly) == kCVReturnSuccess else { return }
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(buffer) else { return }
        let stride = CVPixelBufferGetBytesPerRow(buffer)
        guard stride >= 64 else { return }
        var rgb = Data(capacity: 768)
        for row in 0..<16 {
            let pixels = base.advanced(by: row * stride).assumingMemoryBound(to: UInt8.self)
            for column in 0..<16 {
                let offset = column * 4
                rgb.append(contentsOf: [pixels[offset + 2], pixels[offset + 1], pixels[offset]])
            }
        }
        record(FrameFact(time: timestamp, rgb: rgb))
    }

    func advancing(after previous: UInt64 = 0, within age: UInt64? = nil) -> FrameFact? {
        lock.lock()
        defer { lock.unlock() }
        guard !failed, !interrupted, let first, let latest, latest.time > first, latest.time > previous else { return nil }
        if let age {
            let now = clock()
            guard let receivedAt, now >= receivedAt, now - receivedAt <= age else { return nil }
        }
        guard nonblank(latest.rgb) else { return nil }
        return latest
    }
}

// Keep one genuine display stream running throughout an authorized lease. A
// stalled, blank or stopped stream cannot be rehabilitated by a fresh capture
// at the next protocol boundary.
@MainActor
final class VisibleCapture {
    static let maximumAge: UInt64 = 2_000_000_000
    let stream: SCStream
    let collector: FrameCollector
    private var stopped = false

    private init(stream: SCStream, collector: FrameCollector) {
        self.stream = stream
        self.collector = collector
    }

    // Without a window, the whole display.
    static func start(window: WindowFact?, display: CGDirectDisplayID) async throws -> VisibleCapture {
        guard CGPreflightScreenCaptureAccess() else { throw ConsoleRefusal.screenCapture }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let source = content.displays.first(where: { $0.displayID == display }),
              window == nil || content.windows.contains(where: { $0.windowID == window?.number &&
                  $0.owningApplication?.processID == window?.pid }) else { throw ConsoleRefusal.capture }
        let filter = SCContentFilter(display: source, excludingWindows: [])
        let config = SCStreamConfiguration()
        let bounds = CGDisplayBounds(display)
        config.sourceRect = (window?.bounds ?? bounds).offsetBy(dx: -bounds.minX, dy: -bounds.minY)
        config.width = 16
        config.height = 16
        config.pixelFormat = kCVPixelFormatType_32BGRA
        config.showsCursor = false
        config.minimumFrameInterval = CMTime(value: 1, timescale: 30)
        let collector = FrameCollector()
        let stream = SCStream(filter: filter, configuration: config, delegate: collector)
        try stream.addStreamOutput(collector, type: .screen, sampleHandlerQueue: DispatchQueue(label: "qk.capture"))
        try await stream.startCapture()
        return VisibleCapture(stream: stream, collector: collector)
    }

    var healthy: Bool { !stopped && collector.advancing(within: Self.maximumAge) != nil }

    func arm(fence: FocusFence) {
        collector.armContinuous(maximumAge: Self.maximumAge, onLoss: { fence.interrupt() })
    }

    func sample(after previous: UInt64 = 0, fence: FocusFence) async throws -> FrameFact {
        let end = DispatchTime.now().uptimeNanoseconds + Self.maximumAge
        while DispatchTime.now().uptimeNanoseconds < end {
            guard fence.intact, !stopped, !collector.stoppedWithError else { throw ConsoleRefusal.guardLost }
            if let frame = collector.advancing(after: previous, within: Self.maximumAge) { return frame }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        throw ConsoleRefusal.capture
    }

    func stop() async throws {
        if stopped { return }
        if !collector.stoppedWithError {
            do { try await stream.stopCapture() }
            catch { if !collector.stoppedWithError { throw error } }
        }
        stopped = true
    }
}

@MainActor
func captureWindow(_ window: WindowFact, display: CGDirectDisplayID, fence: FocusFence) async throws -> FrameFact {
    let capture = try await VisibleCapture.start(window: window, display: display)
    do {
        let frame = try await capture.sample(fence: fence)
        try await capture.stop()
        return frame
    } catch {
        try? await capture.stop()
        throw error
    }
}

func axAttribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success ? value : nil
}

func axElements(_ value: CFTypeRef?) -> [AXUIElement]? {
    guard let value, CFGetTypeID(value) == CFArrayGetTypeID() else { return nil }
    return value as? [AXUIElement]
}

func voiceState() -> Bool? {
    let enabled = NSWorkspace.shared.isVoiceOverEnabled
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.VoiceOver")
    let voicePath = "/System/Library/CoreServices/VoiceOver.app/Contents/MacOS/VoiceOver"
    if !enabled && apps.isEmpty { return false }
    guard enabled, apps.count == 1, let app = apps.first,
          app.executableURL?.path == voicePath, processStart(app.processIdentifier) != nil else { return nil }
    return true
}

// The Account menu is a scoped UI indicator. It cannot establish sync
// settings, hidden purchases or the complete local library.
func booksAccountIndicator(_ titles: [String]) -> String {
    let signIn = titles.filter { $0 == "Sign In…" || $0 == "Sign In..." || $0 == "Sign In" }.count
    let signOut = titles.filter { $0 == "Sign Out" }.count
    if signIn == 1 && signOut == 0 { return "sign-in-shown" }
    if signOut == 1 && signIn == 0 { return "sign-out-shown" }
    return "unknown"
}

func booksAccountIndicator(_ target: TargetIdentity) -> String {
    guard target.bundle == "com.apple.iBooks", AXIsProcessTrusted(),
          let app = NSRunningApplication(processIdentifier: target.window.pid),
          app.executableURL?.path == "/System/Applications/Books.app/Contents/MacOS/Books",
          processStart(target.window.pid) == target.start else { return "unknown" }
    let element = AXUIElementCreateApplication(target.window.pid)
    AXUIElementSetMessagingTimeout(element, 0.2)
    guard let bar = axAttribute(element, kAXMenuBarAttribute), CFGetTypeID(bar) == AXUIElementGetTypeID(),
          let items = axElements(axAttribute(unsafeBitCast(bar, to: AXUIElement.self), kAXChildrenAttribute)),
          items.count <= 32 else { return "unknown" }
    let account = items.filter { axAttribute($0, kAXTitleAttribute) as? String == "Account" }
    guard account.count == 1, let submenus = axElements(axAttribute(account[0], kAXChildrenAttribute)),
          submenus.count == 1, let menu = axElements(axAttribute(submenus[0], kAXChildrenAttribute)),
          menu.count <= 64 else { return "unknown" }
    return booksAccountIndicator(menu.compactMap { axAttribute($0, kAXTitleAttribute) as? String })
}

// Whether macOS's Automation question is still open. Every query about that
// permission, even one that asks nothing, then waits for the operator's answer.
final class OpenQuestion: @unchecked Sendable {
    private let lock = NSLock()
    private var open = false
    var isOpen: Bool {
        get { lock.lock(); defer { lock.unlock() }; return open }
        set { lock.lock(); defer { lock.unlock() }; open = newValue }
    }
}
let automationQuestion = OpenQuestion()

func automationPreflight(_ bundle: String) -> String {
    if automationQuestion.isOpen { return "unknown" }
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundle).first else { return "unknown" }
    let target = NSAppleEventDescriptor(processIdentifier: app.processIdentifier)
    return AEDeterminePermissionToAutomateTarget(target.aeDesc, AEEventClass(kAECoreSuite), AEEventID(kAEGetData),
                                                 false) == noErr ? "confirmed" : "refused"
}

// Beside the Screen Recording switch, macOS asks once, at the first real
// recording, whether the program may record without the system's window picker.
// Nothing reports the answer, so record for a moment and see whether it asks.
@MainActor
final class DirectCapture {
    private var settled = false

    func state() async -> String {
        if settled { return "confirmed" }
        // An open question or a banner: do not add another.
        guard let rows = screenWindows(), !systemWindow(rows) else { return "unknown" }
        guard let capture = try? await VisibleCapture.start(window: nil, display: CGMainDisplayID()) else { return "unknown" }
        var asked = false
        let end = DispatchTime.now().uptimeNanoseconds + 4_000_000_000
        while !asked && DispatchTime.now().uptimeNanoseconds < end {
            try? await Task.sleep(nanoseconds: 100_000_000)
            asked = screenWindows().map { systemWindow($0) } ?? true
        }
        try? await capture.stop()
        settled = !asked
        return asked ? "refused" : "confirmed"
    }
}

// Have macOS ask its own questions, which also lists the right program in
// System Settings. The operator answers; nothing here grants or clicks. The
// Automation question waits for its answer, so it must not hold the reply.
@MainActor
func askPermissions(_ bundle: String) -> Bool {
    guard desktopDiagnostics()["testConsole"] as? String == "confirmed", virtualMac() else { return false }
    _ = AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
    _ = CGRequestScreenCaptureAccess()
    if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle) {
        automationQuestion.isOpen = true
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { app, _ in
            guard let app else { automationQuestion.isOpen = false; return }
            let pid = app.processIdentifier
            DispatchQueue.global().asyncAfter(deadline: .now() + 2) {
                let target = NSAppleEventDescriptor(processIdentifier: pid)
                _ = AEDeterminePermissionToAutomateTarget(target.aeDesc, AEEventClass(kAECoreSuite),
                                                          AEEventID(kAEGetData), true)
                automationQuestion.isOpen = false
            }
        }
    }
    return true
}

// A disposable clone has only just signed in, with nothing open. Bring the
// target up a step at a time and say what is still missing, so that no single
// call has to outlast a login or an app's launch.
@MainActor
func openTarget(_ bundle: String, policy: [String: Any]) -> String {
    let ready = desktopDiagnostics()
    guard ready["testConsole"] as? String == "confirmed", ready["unlocked"] as? String == "confirmed", virtualMac(),
          NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock").first?.isFinishedLaunching == true,
          let rows = screenWindows() else { return "sign-in" }
    // Never act under a system question. A banner leaves by itself.
    if systemWindow(rows) { return "system-window" }
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle) else { return "app" }
    let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundle).first
    if let app, !app.isFinishedLaunching { return "app" }
    let shown = app.map { app in
        rows.contains { $0[kCGWindowOwnerPID as String] as? pid_t == app.processIdentifier
            && $0[kCGWindowLayer as String] as? Int == 0 }
    } ?? false
    if !shown {
        // Opening a running app that has no window asks it for one.
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration())
        return app == nil ? "app" : "window"
    }
    if (try? targetIdentity(policy)) != nil { return "nothing" }
    app?.activate(options: [.activateIgnoringOtherApps])
    return "front"
}

// macOS 27 leaves out the session number and gives only the audit session, which
// is as constant for one login.
func consoleSession(_ session: [String: Any]) -> String? {
    for (key, kind) in [("kCGSSessionIDKey", "console-"), ("kCGSSessionAuditIDKey", "console-audit-")] {
        if let identity = session[key] as? Int, identity > 0 { return kind + String(identity) }
    }
    return nil
}

func consoleSessionID() -> String? {
    guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
          session[kCGSessionUserIDKey as String] as? uid_t == getuid() else { return nil }
    return consoleSession(session)
}

struct TargetIdentity: Equatable {
    let window: WindowFact
    let start: UInt64
    let bundle: String
    let display: CGDirectDisplayID
    let width: Int
    let height: Int

    var fields: [String: Any] {
        ["bundle": bundle, "owned": true, "uid": getuid(), "pid": window.pid,
         "start": start, "window": window.number]
    }
}

func targetIdentity(_ policy: [String: Any]) throws -> TargetIdentity {
    let ready = desktopDiagnostics()
    guard let bundle = policy["bundle"] as? String,
          ready["testConsole"] as? String == "confirmed", ready["unlocked"] as? String == "confirmed",
          ready["displayAwake"] as? String == "confirmed", virtualMac(),
          let front = NSWorkspace.shared.frontmostApplication, front.bundleIdentifier == bundle,
          let started = processStart(front.processIdentifier) else { throw ConsoleRefusal.console }
    let display = CGMainDisplayID()
    let width = CGDisplayPixelsWide(display)
    let height = CGDisplayPixelsHigh(display)
    guard width == policy["width"] as? Int, height == policy["height"] as? Int,
          let rows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            as? [[String: Any]],
          let target = visibleWindow(rows, pid: front.processIdentifier, display: CGDisplayBounds(display)),
          // The Dock's backdrop does not say where the Dock is, and the window must not be under it.
          freeArea(CGDisplayBounds(display))?.contains(target.bounds) == true else {
        throw ConsoleRefusal.guardLost
    }
    return TargetIdentity(window: target, start: started, bundle: bundle, display: display, width: width, height: height)
}

// Fast, read-only observations used by the persistent monitor, independent of
// the slower permission and capture probes used at protocol boundaries.
func stillVisible(_ target: TargetIdentity, session: String) -> Bool {
    guard primaryConsole() == "test-user-present", consoleSessionID() == session,
          let current = CGSessionCopyCurrentDictionary() as? [String: Any],
          nativeUnlocked(current, uid: getuid()) == true, CGDisplayIsAsleep(target.display) == 0,
          CGMainDisplayID() == target.display, CGDisplayPixelsWide(target.display) == target.width,
          CGDisplayPixelsHigh(target.display) == target.height,
          NSWorkspace.shared.frontmostApplication?.processIdentifier == target.window.pid,
          processStart(target.window.pid) == target.start,
          let rows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            as? [[String: Any]] else { return false }
    return visibleWindow(rows, pid: target.window.pid, display: CGDisplayBounds(target.display)) == target.window
}

@MainActor
func realEvidence(_ policy: [String: Any], target: TargetIdentity, monitor: ConsoleNotifications) async throws -> FrameFact {
    guard monitor.fence.intact, try targetIdentity(policy) == target else { throw ConsoleRefusal.guardLost }
    try axWindow(target.window)
    try automation(target.window.pid)
    let frame = try await captureWindow(target.window, display: target.display, fence: monitor.fence)
    guard monitor.fence.intact, try targetIdentity(policy) == target else { throw ConsoleRefusal.guardLost }
    return frame
}
@MainActor
func authorizedEvidence(_ policy: [String: Any]) async throws -> [String: Any] {
    guard policy["mode"] as? String != "picker" else { throw ConsoleRefusal.consent }
    let target = try targetIdentity(policy)
    let monitor = ConsoleNotifications(target: target.window.pid)
    let frame = try await realEvidence(policy, target: target, monitor: monitor)
    return ["automation": "confirmed", "accessibility": "confirmed", "capture": "confirmed",
            "advancingFrames": true, "targetVisible": true, "frame": frame.time,
            "desktopQualified": false]
}

// Scratch writes run as the dedicated user through a hardened helper, never
// through the privileged broker. Every directory is opened relative to its
// verified parent; unfamiliar existing lease directories are refused.
struct ScratchFixture {
    let id: String
    let name: String
    let digest: String

    init(_ raw: [String: Any]) throws {
        guard Set(raw.keys) == ["id", "name", "sha256"], let id = raw["id"] as? String,
              UUID(uuidString: id)?.uuidString.lowercased() == id,
              let name = raw["name"] as? String, name == id + ".epub",
              let digest = raw["sha256"] as? String,
              digest.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else { throw ConsoleRefusal.guardLost }
        self.id = id
        self.name = name
        self.digest = digest
    }

    var fields: [String: String] { ["id": id, "name": name, "sha256": digest] }

    func matches(_ data: Data) -> Bool {
        !data.isEmpty && data.count <= 64 * 1024 &&
            SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() == digest
    }
}

struct ScratchStore {
    let home: String
    let uid: uid_t

    func checkedDirectory(_ fd: Int32, privateOnly: Bool) throws {
        var info = stat()
        guard fd >= 0, fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFDIR, info.st_uid == uid,
              info.st_mode & (privateOnly ? 0o077 : 0o022) == 0 else { throw ConsoleRefusal.guardLost }
    }

    func child(_ parent: Int32, _ name: String, create: Bool, exclusive: Bool = false) throws -> Int32 {
        if create && mkdirat(parent, name, 0o700) != 0 && (exclusive || errno != EEXIST) {
            throw ConsoleRefusal.guardLost
        }
        let fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        do { try checkedDirectory(fd, privateOnly: true) }
        catch { if fd >= 0 { close(fd) }; throw error }
        return fd
    }

    func withScratch<T>(_ lease: String, create: Bool, _ work: (Int32) throws -> T) throws -> T {
        guard lease.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { throw ConsoleRefusal.guardLost }
        let homeFD = open(home, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        defer { if homeFD >= 0 { close(homeFD) } }
        try checkedDirectory(homeFD, privateOnly: false)
        let root = try child(homeFD, ".qk-desktop", create: create)
        defer { close(root) }
        let leaseFD = try child(root, lease, create: create, exclusive: true)
        defer { close(leaseFD) }
        let scratch = try child(leaseFD, "scratch", create: create, exclusive: true)
        defer { close(scratch) }
        return try work(scratch)
    }

    func stage(_ fixture: ScratchFixture, data: Data, lease: String) throws -> [String: Any] {
        guard fixture.matches(data) else { throw ConsoleRefusal.guardLost }
        return try withScratch(lease, create: true) { scratch in
            let fd = openat(scratch, fixture.name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
            guard fd >= 0 else { throw ConsoleRefusal.guardLost }
            let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? file.close() }
            try file.write(contentsOf: data)
            guard fsync(fd) == 0 else { throw ConsoleRefusal.guardLost }
            let info = try verified(fd, fixture: fixture)
            guard fsync(scratch) == 0 else { throw ConsoleRefusal.guardLost }
            return ["scratch": fixture.fields, "regular": true, "private": true, "links": 1,
                    "fileIdentity": ["device": Int64(info.st_dev), "inode": info.st_ino]]
        }
    }

    func verified(_ fd: Int32, fixture: ScratchFixture) throws -> stat {
        var before = stat()
        guard fstat(fd, &before) == 0, before.st_mode & S_IFMT == S_IFREG, before.st_uid == uid,
              before.st_mode & 0o077 == 0, before.st_nlink == 1, before.st_size > 0,
              before.st_size <= 64 * 1024 else { throw ConsoleRefusal.guardLost }
        let duplicate = dup(fd)
        guard duplicate >= 0 else { throw ConsoleRefusal.guardLost }
        let handle = FileHandle(fileDescriptor: duplicate, closeOnDealloc: true)
        defer { try? handle.close() }
        try handle.seek(toOffset: 0)
        var data = Data()
        while let chunk = try handle.read(upToCount: 64 * 1024 + 1 - data.count), !chunk.isEmpty {
            data.append(chunk)
            guard data.count <= 64 * 1024 else { throw ConsoleRefusal.guardLost }
        }
        var after = stat()
        guard fstat(fd, &after) == 0, before.st_dev == after.st_dev, before.st_ino == after.st_ino,
              before.st_size == after.st_size, before.st_size == data.count,
              before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec,
              before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec,
              before.st_ctimespec.tv_sec == after.st_ctimespec.tv_sec,
              before.st_ctimespec.tv_nsec == after.st_ctimespec.tv_nsec,
              fixture.matches(data) else { throw ConsoleRefusal.guardLost }
        return after
    }

    func remove(_ fixture: ScratchFixture, lease: String, identity: [String: Any]) throws -> Bool {
        guard let device = identity["device"] as? Int64, let inode = identity["inode"] as? UInt64 else {
            throw ConsoleRefusal.guardLost
        }
        return try withScratch(lease, create: false) { scratch in
            let fd = openat(scratch, fixture.name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
            if fd < 0 && errno == ENOENT { return true }
            guard fd >= 0 else { throw ConsoleRefusal.guardLost }
            defer { close(fd) }
            let info = try verified(fd, fixture: fixture)
            var current = stat()
            guard Int64(info.st_dev) == device, info.st_ino == inode,
                  fstatat(scratch, fixture.name, &current, AT_SYMLINK_NOFOLLOW) == 0,
                  current.st_dev == info.st_dev, current.st_ino == info.st_ino,
                  unlinkat(scratch, fixture.name, 0) == 0, fsync(scratch) == 0 else { throw ConsoleRefusal.guardLost }
            return fstatat(scratch, fixture.name, &current, AT_SYMLINK_NOFOLLOW) != 0 && errno == ENOENT
        }
    }
}

// The native lease owns the display assertion and the asynchronous focus
// fence. The root broker owns the durability and request authentication.
func assertionConfirmed() -> Bool? {
    var raw: Unmanaged<CFDictionary>?
    guard IOPMCopyAssertionsByProcess(&raw) == kIOReturnSuccess,
          let dictionary = raw?.takeRetainedValue() as? [NSNumber: [[String: Any]]] else { return nil }
    let assertions = dictionary[NSNumber(value: getpid())] ?? []
    let owned = assertions.filter {
        $0["AssertName"] as? String == "Queuekeeper isolated guest desktop" &&
            $0["AssertType"] as? String == kIOPMAssertionTypePreventUserIdleDisplaySleep as String
    }
    return owned.count == 1 && owned[0]["AssertLevel"] as? Int == Int(kIOPMAssertionLevelOn)
}

@MainActor
final class ConsoleLease {
    let policy: [String: Any]
    let target: TargetIdentity
    let session: String
    let original: [String: Any]
    let monitor: ConsoleNotifications
    private var assertion: IOPMAssertionID = 0
    private var timer: Timer?
    private var capture: VisibleCapture?
    private var lastFrame: UInt64 = 0
    private var restored: Set<String> = []

    init(policy: [String: Any], original: [String: Any]) async throws {
        self.policy = policy
        self.original = original
        guard policy["mode"] as? String == "ui",
              let session = consoleSessionID() else { throw ConsoleRefusal.console }
        guard let voice = voiceState(), original["voiceOver"] as? Bool == voice else { throw ConsoleRefusal.speech }
        self.session = session
        target = try targetIdentity(policy)
        guard original["focusPid"] as? pid_t == target.window.pid,
              original["focusStart"] as? UInt64 == target.start else { throw ConsoleRefusal.guardLost }
        monitor = ConsoleNotifications(target: target.window.pid, onLoss: {
            // An unsolicited refusal interrupts the broker's bounded pipe
            // read and causes it to stop the workload, including a lost focus
            // that returns before the next scheduled observation.
            FileHandle.standardOutput.write(Data("{\"event\":\"guard-lost\"}\n".utf8))
        })
        let result = IOPMAssertionCreateWithName(kIOPMAssertionTypePreventUserIdleDisplaySleep as CFString,
                                               IOPMAssertionLevel(kIOPMAssertionLevelOn),
                                               "Queuekeeper isolated guest desktop" as CFString, &assertion)
        guard result == kIOReturnSuccess else { throw ConsoleRefusal.guardLost }
        do {
            let stream = try await VisibleCapture.start(window: target.window, display: target.display)
            capture = stream
            lastFrame = try await stream.sample(fence: monitor.fence).time
            stream.arm(fence: monitor.fence)
            try guardCheck()
        } catch {
            try? await capture?.stop()
            _ = IOPMAssertionRelease(assertion)
            assertion = 0
            throw error
        }
        timer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if !stillVisible(self.target, session: self.session) || self.capture?.healthy != true ||
                    localMountsOnly() != true || noRoutableAddresses() != true {
                    self.monitor.fence.interrupt()
                }
            }
        }
    }

    func guardCheck() throws {
        guard assertion != 0, assertionConfirmed() == true, monitor.fence.intact,
              stillVisible(target, session: session), capture?.healthy == true,
              localMountsOnly() == true, noRoutableAddresses() == true,
              CGPreflightScreenCaptureAccess(), AXIsProcessTrusted() else {
            monitor.fence.interrupt()
            throw ConsoleRefusal.guardLost
        }
        let descriptor = NSAppleEventDescriptor(processIdentifier: target.window.pid)
        guard AEDeterminePermissionToAutomateTarget(descriptor.aeDesc, AEEventClass(kAECoreSuite),
                                                    AEEventID(kAEGetData), false) == noErr else {
            monitor.fence.interrupt()
            throw ConsoleRefusal.automation
        }
    }

    func observe() async throws -> [String: Any] {
        try guardCheck()
        guard try targetIdentity(policy) == target, let capture else { throw ConsoleRefusal.guardLost }
        try axWindow(target.window)
        try automation(target.window.pid)
        let frame = try await capture.sample(after: lastFrame, fence: monitor.fence)
        try guardCheck()
        lastFrame = frame.time
        guard let voice = voiceState() else { throw ConsoleRefusal.speech }
        return ["held": true, "exclusive": true, "active": true, "unlocked": true, "awake": true,
                "virtual": true, "displayAssertion": true, "guarded": true, "notificationsAbsent": true,
                "uninterrupted": monitor.fence.intact, "uid": getuid(), "consoleUid": getuid(),
                "dedicated": true, "standard": true, "width": target.width, "height": target.height,
                "context": "console", "grants": ["automation", "accessibility", "screen-capture"],
                "session": session, "runnerPid": getpid(), "target": target.fields, "voiceOver": voice,
                "frame": frame.time, "frontmostPid": target.window.pid, "windowPid": target.window.pid,
                "visible": true, "responsibleBundle": target.bundle, "responsiblePid": target.window.pid,
                "launch": "console", "automationPid": target.window.pid, "axPid": target.window.pid,
                "capturePid": getpid(), "captureWindow": target.window.number, "captureSource": "on-screen",
                "captureFrame": frame.time, "rgb": frame.rgb.base64EncodedString()]
    }

    func restore(_ step: String, record: [String: Any]) async -> Bool {
        if restored.contains(step) { return true }
        switch step {
        case "voiceRestored":
            guard let old = original["voiceOver"] as? Bool, let now = voiceState() else { return false }
            if old != now {
                // Global Command-F5 is allowed only while the same owned
                // window remains visible in the dedicated unlocked login.
                guard (try? targetIdentity(policy)) == target, AXIsProcessTrusted(), CGPreflightPostEventAccess(),
                      let down = CGEvent(keyboardEventSource: nil, virtualKey: 96, keyDown: true),
                      let up = CGEvent(keyboardEventSource: nil, virtualKey: 96, keyDown: false) else { return false }
                down.flags = .maskCommand
                up.flags = .maskCommand
                down.post(tap: .cghidEventTap)
                up.post(tap: .cghidEventTap)
                let deadline = DispatchTime.now().uptimeNanoseconds + 5_000_000_000
                while voiceState() != old && DispatchTime.now().uptimeNanoseconds < deadline {
                    try? await Task.sleep(nanoseconds: 100_000_000)
                }
                guard voiceState() == old else { return false }
            }
        case "fixtureAbsent":
            if policy["mode"] as? String != "ui" {
                // Books additionally needs an independent library observation.
                guard policy["mode"] as? String == "picker",
                      let book = record["fixture"] as? [String: Any],
                      let base = record["base"] as? [String: Any], let token = base["lease"] as? String,
                      let identity = record["fileIdentity"] as? [String: Any],
                      let fixture = try? ScratchFixture(book),
                      (try? ScratchStore(home: "/Users/qk-test", uid: getuid()).remove(fixture, lease: token, identity: identity)) == true else { return false }
            }
        case "focusRestored":
            if (try? targetIdentity(policy)) != target {
                let ready = desktopDiagnostics()
                guard ready["testConsole"] as? String == "confirmed", ready["unlocked"] as? String == "confirmed",
                      processStart(target.window.pid) == target.start,
                      let app = NSRunningApplication(processIdentifier: target.window.pid),
                      app.bundleIdentifier == target.bundle else { return false }
                // Only reacquire the original owned application. Never accept
                // a substituted process or dismiss a permission prompt.
                guard let rows = screenWindows(), !systemWindow(rows), app.activate(options: [.activateIgnoringOtherApps]) else { return false }
                let end = DispatchTime.now().uptimeNanoseconds + 2_000_000_000
                while (try? targetIdentity(policy)) != target && DispatchTime.now().uptimeNanoseconds < end {
                    try? await Task.sleep(nanoseconds: 50_000_000)
                }
                guard (try? targetIdentity(policy)) == target else { return false }
            }
        case "assertionReleased":
            timer?.invalidate()
            do { try await capture?.stop() }
            catch { return false }
            capture = nil
            if assertion != 0 {
                guard IOPMAssertionRelease(assertion) == kIOReturnSuccess else { return false }
                assertion = 0
            }
            guard assertionConfirmed() == false else { return false }
        default: return false
        }
        restored.insert(step)
        return true
    }

    func restoration() -> [String: Any]? {
        let expected = Set(["voiceRestored", "fixtureAbsent", "focusRestored", "assertionReleased"])
        guard restored == expected, capture == nil, assertion == 0, assertionConfirmed() == false, let voice = voiceState(),
              voice == original["voiceOver"] as? Bool, (try? targetIdentity(policy)) == target else { return nil }
        return ["quiescent": true, "voiceRestored": true, "fixtureAbsent": true, "focusRestored": true,
                "assertionReleased": true, "released": true,
                "remaining": [String](), "unrelatedChanges": false, "voiceOver": voice]
    }
}
// Only a root-started helper accepts the private inherited command pipe.
@MainActor
final class ConsoleController {
    var lease: ConsoleLease?
    let directCapture = DirectCapture()
}

@MainActor
func desktopConsole() throws {
    guard try standardIdentity(), rootParent(), primaryConsole() == "test-user-present",
          localMountsOnly() == true, noRoutableAddresses() == true else { throw ProbeFailure.identity }
    let input = FileHandle.standardInput
    let controller = ConsoleController()
    DispatchQueue.global().async {
        // One request at a time from the broker. A pipe EOF ends the helper.
        while let line = readLine() {
            guard line.utf8.count <= 64 * 1024,
                  let request = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                  let operation = request["operation"] as? String,
                  let requestID = request["requestId"] as? String else { exit(2) }
            let complete = DispatchSemaphore(value: 0)
            Task { @MainActor in
                let answer: [String: Any]
                do {
                    if operation == "status" {
                        var diagnostics = desktopDiagnostics()
                        // Setup asks every few seconds while it waits for the operator, whose guest must not
                        // turn its screen off and lock meanwhile. macOS ends this by itself.
                        if controller.lease == nil, diagnostics["testConsole"] as? String == "confirmed" {
                            var activity = IOPMAssertionID(0)
                            IOPMAssertionDeclareUserActivity("Queuekeeper guest setup" as CFString, kIOPMUserActiveLocal, &activity)
                        }
                        if diagnostics["testConsole"] as? String == "confirmed" {
                            diagnostics["signingIdentity"] = signingIdentity()
                        }
                        if diagnostics["testConsole"] as? String == "confirmed",
                           let policy = request["policy"] as? [String: Any], policy["mode"] as? String != "picker",
                           let bundle = policy["bundle"] as? String {
                            diagnostics["automationPreflight"] = automationPreflight(bundle)
                            if controller.lease == nil, ["accessibilityPreflight", "capturePreflight", "automationPreflight"]
                                .allSatisfy({ diagnostics[$0] as? String == "confirmed" }) {
                                diagnostics["directCapture"] = await controller.directCapture.state()
                            }
                        }
                        if let policy = request["policy"] as? [String: Any], policy["mode"] as? String == "books" {
                            diagnostics["booksLibrary"] = "unknown"
                            diagnostics["booksSync"] = "unknown"
                            diagnostics["booksAccountMenu"] = "unknown"
                            diagnostics["voicePublication"] = "unknown"
                            if let target = try? targetIdentity(policy) {
                                diagnostics["booksAccountMenu"] = booksAccountIndicator(target)
                                if voiceState() == true, (try? voicePublication()) != nil {
                                    diagnostics["voicePublication"] = "readable"
                                }
                            }
                        }
                        answer = diagnostics
                    } else if operation == "permissions", let policy = request["policy"] as? [String: Any],
                              policy["mode"] as? String != "picker", let bundle = policy["bundle"] as? String {
                        answer = ["asked": askPermissions(bundle)]
                    } else if operation == "open", controller.lease == nil, let policy = request["policy"] as? [String: Any],
                              policy["mode"] as? String == "ui", let bundle = policy["bundle"] as? String {
                        answer = ["waiting": openTarget(bundle, policy: policy)]
                    } else if operation == "evidence", let policy = request["policy"] as? [String: Any] {
                        answer = try await authorizedEvidence(policy)
                    } else if operation == "snapshot", let policy = request["policy"] as? [String: Any] {
                        guard policy["mode"] as? String != "picker" else { throw ConsoleRefusal.consent }
                        guard let rows = screenWindows(), !systemWindow(rows) else { throw ConsoleRefusal.notifications }
                        let target = try targetIdentity(policy)
                        _ = try await authorizedEvidence(policy)
                        if policy["mode"] as? String == "books" {
                            // VoiceOver can expose a real publication, but its last phrase has
                            // no book/source token. An empty and unsynced Books library still
                            // must be established independently before any import or navigation.
                            _ = booksAccountIndicator(target)
                            if voiceState() == true { _ = try voicePublication() }
                            throw ConsoleRefusal.library
                        }
                        guard let voice = voiceState() else { throw ConsoleRefusal.speech }
                        answer = ["voiceOver": voice, "focusPid": target.window.pid, "focusStart": target.start]
                    } else if operation == "reserve", let policy = request["policy"] as? [String: Any],
                              let original = request["original"] as? [String: Any], controller.lease == nil {
                        controller.lease = try await ConsoleLease(policy: policy, original: original)
                        answer = ["confirmed": true]
                    } else if operation == "picker-ready", let lease = controller.lease,
                              lease.policy["mode"] as? String == "picker", let ready = request["target"] as? [String: Any] {
                        try lease.guardCheck()
                        let target = try targetIdentity(lease.policy)
                        guard ready["pid"] as? pid_t == target.window.pid,
                              ready["window"] as? CGWindowID == target.window.number else { throw ConsoleRefusal.guardLost }
                        answer = ["confirmed": true]
                    } else if operation == "observe", let lease = controller.lease {
                        answer = try await lease.observe()
                    } else if operation == "guard", let lease = controller.lease {
                        try lease.guardCheck()
                        answer = ["confirmed": true]
                    } else if operation == "stage", let lease = controller.lease,
                              lease.policy["mode"] as? String != "ui", let fixture = request["fixture"] as? [String: Any],
                              let text = request["data"] as? String, let data = Data(base64Encoded: text),
                              let token = request["lease"] as? String {
                        try lease.guardCheck()
                        answer = try ScratchStore(home: "/Users/qk-test", uid: getuid()).stage(ScratchFixture(fixture), data: data, lease: token)
                    } else if operation == "restore", let lease = controller.lease, let step = request["step"] as? String, let record = request["record"] as? [String: Any] {
                        answer = ["confirmed": await lease.restore(step, record: record)]
                    } else if operation == "restored", let lease = controller.lease, let restored = lease.restoration() {
                        answer = restored
                    } else {
                        throw ConsoleRefusal.guardLost
                    }
                } catch let error as ConsoleRefusal {
                    answer = error.reply
                } catch {
                    answer = ConsoleRefusal.capture.reply
                }
                var reply = answer
                reply["requestId"] = requestID
                if let raw = try? JSONSerialization.data(withJSONObject: reply, options: [.sortedKeys]) {
                    FileHandle.standardOutput.write(raw + Data([10]))
                } else { exit(2) }
                complete.signal()
            }
            if complete.wait(timeout: .now() + 15) != .success { exit(2) }
        }
        _ = input
        exit(0)
    }
    RunLoop.main.run()
}
