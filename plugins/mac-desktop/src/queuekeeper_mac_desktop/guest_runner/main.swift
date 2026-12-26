// Queuekeeper's standalone guest executable. Only the guest agent starts this program.
// The host independently verifies the artifact and its disconnected link.
import Foundation
import Security
import SystemConfiguration
import Darwin
import CoreGraphics
import ApplicationServices
import IOKit
import AppKit

let runnerVersion = "qk-cli-7"
let runnerProtocol = 1

enum ProbeFailure: String, Error {
    case fresh = "fresh-provisioning scoped observations did not meet the CLI contract"
    case identity = "use the dedicated standard qk-test login"
    case accounts = "guest-wide personal accounts, data-protection keys and privacy grants cannot be verified through supported standard-login interfaces; inspect baseline-diagnostics"
    case keychain = "guest-wide reusable signing keys are unobservable through the available keychain access groups"
    case privacy = "guest-wide privacy grants are not observable through supported process-scoped interfaces"
    case console = "the primary console observation cannot establish absence of other console sessions"
    case mounts = "remove guest filesystem shares and resolve unknown mounts"
    case network = "disconnect the guest network and remove non-link-local guest addresses"
}

struct Observations {
    var testIdentity: Bool?
    var emptyAccounts: Bool?
    var emptyKeychains: Bool?
    var emptyPrivacy: Bool?
    var noConsole: Bool?
    var localMounts: Bool?
    var disconnectedAddresses: Bool?

    func report() throws -> [String: Any] {
        guard testIdentity == true else { throw ProbeFailure.identity }
        guard emptyAccounts == true else { throw ProbeFailure.accounts }
        guard emptyKeychains == true else { throw ProbeFailure.keychain }
        guard emptyPrivacy == true else { throw ProbeFailure.privacy }
        guard noConsole == true else { throw ProbeFailure.console }
        guard localMounts == true else { throw ProbeFailure.mounts }
        guard disconnectedAddresses == true else { throw ProbeFailure.network }
        return [
            "runnerVersion": runnerVersion, "runnerProtocol": runnerProtocol,
            "accountState": "pre-consent", "guiGrants": [String](), "gui": false,
            "network": "none", "personalAccounts": false, "reusableSigningKeys": false,
            "hostShares": false, "testIdentity": true
        ]
    }
}

func command(_ executable: String, _ arguments: [String]) throws -> String {
    let process = Process()
    let output = Pipe()
    process.executableURL = URL(fileURLWithPath: executable)
    process.arguments = arguments
    process.environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"]
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    try process.run()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    guard process.terminationStatus == 0, let result = String(data: data, encoding: .utf8) else {
        throw ProbeFailure.identity
    }
    return result.trimmingCharacters(in: .whitespacesAndNewlines)
}

func standardIdentity() throws -> Bool {
    guard getuid() >= 501, getuid() == geteuid(),
          try command("/usr/bin/id", ["-un"]) == "qk-test",
          let entry = getpwuid(getuid()),
          String(cString: entry.pointee.pw_dir) == "/Users/qk-test" else { return false }
    let groups = try command("/usr/bin/id", ["-Gn"]).split(separator: " ")
    let local = try command("/usr/bin/dscl", [".", "-read", "/Users/qk-test", "UniqueID", "NFSHomeDirectory"])
    return standardRecord(uid: getuid(), groups: groups.map(String.init), local: local)
}

func standardRecord(uid: uid_t, groups: [String], local: String) -> Bool {
    let fields = local.split(separator: "\n").map(String.init)
    return uid >= 501 && groups.contains("staff") && !groups.contains("admin") && !groups.contains("wheel")
        && Set(fields) == Set(["UniqueID: " + String(uid), "NFSHomeDirectory: /Users/qk-test"])

}

func visibleFileKeysEmpty() -> Bool? {
    // Process-local suppression prevents a locked keychain from prompting for credentials.
    guard SecKeychainSetUserInteractionAllowed(false) == errSecSuccess else { return nil }
    var searchList: CFArray?
    guard SecKeychainCopySearchList(&searchList) == errSecSuccess,
          var keychains = searchList as? [SecKeychain], !keychains.isEmpty else { return nil }
    var system: SecKeychain?
    guard SecKeychainOpen("/Library/Keychains/System.keychain", &system) == errSecSuccess,
          let system else { return nil }
    keychains.append(system)
    var inspected = Set<String>()
    for keychain in keychains {
        var count: UInt32 = 4096
        var path = [CChar](repeating: 0, count: Int(count))
        guard SecKeychainGetPath(keychain, &count, &path) == errSecSuccess else { return nil }
        let file = path.withUnsafeBufferPointer { String(cString: $0.baseAddress!) }
        inspected.insert(file)
        var status: SecKeychainStatus = 0
        guard SecKeychainGetStatus(keychain, &status) == errSecSuccess,
              status & SecKeychainStatus(kSecUnlockStateStatus) != 0,
              status & SecKeychainStatus(kSecReadPermStatus) != 0 else { return nil }
        // Query the actual file keychain, asking only for an opaque key
        // reference. Never export a private key or attempt a signing operation.
        let query: [String: Any] = [
            kSecClass as String: kSecClassKey,
            kSecAttrKeyClass as String: kSecAttrKeyClassPrivate,
            kSecUseDataProtectionKeychain as String: false,
            kSecMatchSearchList as String: [keychain],
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnRef as String: true
        ]
        var result: CFTypeRef?
        let found = SecItemCopyMatching(query as CFDictionary, &result)
        guard found == errSecItemNotFound else { return found == errSecSuccess ? false : nil }
    }
    // This conclusion is scoped to the actual search list and System
    // keychain. A data-protection access group is a different security domain.
    let login = "/Users/qk-test/Library/Keychains"
    guard inspected.contains(login + "/login.keychain-db") || inspected.contains(login + "/login.keychain"),
          inspected.contains("/Library/Keychains/System.keychain") else { return nil }
    return true
}

func primaryConsole() -> String {
    var uid: uid_t = 0
    var gid: gid_t = 0
    // Apple documents nil as either no user or an error, and this function
    // says nothing about fast-switched or secondary consoles.
    guard let user = SCDynamicStoreCopyConsoleUser(nil, &uid, &gid) else { return "unknown" }
    if user as String == "loginwindow" { return "loginwindow" }
    if user as String == "qk-test" && uid == getuid() { return "test-user-present" }
    return "user-present"
}

func localMountsOnly() -> Bool? {
    var mounts: UnsafeMutablePointer<statfs>?
    let count = getmntinfo(&mounts, MNT_WAIT)
    guard count > 0, let mounts else { return nil }
    for index in 0..<Int(count) {
        var mount = mounts[index]
        let type = withUnsafeBytes(of: &mount.f_fstypename) {
            String(cString: $0.baseAddress!.assumingMemoryBound(to: CChar.self))
        }
        // VirtioFS, SMB, NFS and unsupported filesystem types are refused.
        guard ["apfs", "devfs", "autofs"].contains(type) else { return false }
        if type != "autofs" && mount.f_flags & UInt32(MNT_LOCAL) == 0 { return false }
    }
    return true
}

func noRoutableAddresses() -> Bool? {
    var list: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&list) == 0, let list else { return nil }
    defer { freeifaddrs(list) }
    var sawLoopback = false
    var cursor: UnsafeMutablePointer<ifaddrs>? = list
    while let current = cursor {
        let interface = current.pointee
        cursor = interface.ifa_next
        guard let address = interface.ifa_addr else { continue }
        if interface.ifa_flags & UInt32(IFF_LOOPBACK) != 0 {
            if Int32(address.pointee.sa_family) == AF_INET { sawLoopback = true }
            continue
        }
        switch Int32(address.pointee.sa_family) {
        case AF_INET:
            let bytes = UnsafeRawPointer(address).assumingMemoryBound(to: sockaddr_in.self).pointee.sin_addr
            let value = UInt32(bigEndian: bytes.s_addr)
            guard value & 0xffff0000 == 0xa9fe0000 else { return false }
        case AF_INET6:
            let address = UnsafeRawPointer(address).assumingMemoryBound(to: sockaddr_in6.self).pointee.sin6_addr
            let local = withUnsafeBytes(of: address) { $0[0] == 0xfe && $0[1] & 0xc0 == 0x80 }
            guard local else { return false }
        default:
            continue
        }
    }
    return sawLoopback ? true : nil
}

func expectedTransportParent(_ path: String?) -> Bool? {
    guard let path else { return nil }
    return path == "/Library/Application Support/Queuekeeper/tart-guest-agent"
}

func transportParent() -> Bool? {
    let parent = getppid()
    guard parent > 1 else { return nil }
    var path = [CChar](repeating: 0, count: 4 * Int(MAXPATHLEN))
    let count = path.withUnsafeMutableBytes { proc_pidpath(parent, $0.baseAddress, UInt32($0.count)) }
    guard count > 0, getppid() == parent else { return nil }
    return path.withUnsafeBufferPointer { expectedTransportParent(String(cString: $0.baseAddress!)) }
}

struct NativeFacts {
    var testIdentity: Bool?
    var visibleFileKeysEmpty: Bool?
    var primaryConsole: String
    var localMounts: Bool?
    var noRoutableAddresses: Bool?
    var transportParent: Bool? = nil

    func diagnostic() -> [String: Any] {
        func status(_ measured: Bool?) -> String {
            guard let measured else { return "unknown" }
            return measured ? "confirmed" : "refused"
        }
        return ["runnerVersion": runnerVersion, "diagnosticProtocol": 1,
                "testIdentity": status(testIdentity), "visibleFileKeysEmpty": status(visibleFileKeysEmpty),
                "primaryConsole": primaryConsole, "localMounts": status(localMounts),
                "noRoutableAddresses": status(noRoutableAddresses), "transportParent": status(transportParent),
                "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"]
    }

    func freshReport(desktop: Bool = false) throws -> [String: Any] {
        guard testIdentity == true, localMounts == true, noRoutableAddresses == true,
              transportParent == true, desktop || visibleFileKeysEmpty != false, primaryConsole != "user-present",
              desktop || primaryConsole != "test-user-present" else {
            throw ProbeFailure.fresh
        }
        var report = diagnostic()
        report["mode"] = "fresh-provisioning"
        return report
    }

    func baseline() -> Observations {
        // A standard login cannot enumerate other apps' data-protection
        // keychains, guest-wide account stores or all privacy authorizations.
        // A positive scoped measurement never substitutes for any of these.
        Observations(testIdentity: testIdentity, emptyAccounts: nil, emptyKeychains: nil,
                     emptyPrivacy: nil, noConsole: nil, localMounts: localMounts,
                     disconnectedAddresses: noRoutableAddresses)
    }
}

func measure() -> NativeFacts {
    let standard = try? standardIdentity()
    // Do not inspect keychains or other guest state under an unexpected user.
    guard standard == true else {
        return NativeFacts(testIdentity: standard, visibleFileKeysEmpty: nil, primaryConsole: "unknown",
                           localMounts: nil, noRoutableAddresses: nil)
    }
    return NativeFacts(testIdentity: standard, visibleFileKeysEmpty: visibleFileKeysEmpty(),
                       primaryConsole: primaryConsole(), localMounts: localMountsOnly(),
                       noRoutableAddresses: noRoutableAddresses(), transportParent: transportParent())
}

// Whether a desktop login could sign anything: a private key with its
// certificate, in its search list, its login keychain or System. macOS puts
// private keys of its own in both at the first login, so a key alone says
// nothing. Only an opaque reference, immediately discarded.
func signingIdentity() -> String {
    guard SecKeychainSetUserInteractionAllowed(false) == errSecSuccess else { return "unknown" }
    var searchList: CFArray?
    guard SecKeychainCopySearchList(&searchList) == errSecSuccess,
          var keychains = searchList as? [SecKeychain] else { return "unknown" }
    var login: SecKeychain?
    var status: SecKeychainStatus = 0
    // A locked login keychain does not say what it holds.
    guard SecKeychainOpen("/Users/qk-test/Library/Keychains/login.keychain-db", &login) == errSecSuccess, let login,
          SecKeychainGetStatus(login, &status) == errSecSuccess,
          status & SecKeychainStatus(kSecUnlockStateStatus) != 0 else { return "unknown" }
    var system: SecKeychain?
    guard SecKeychainOpen("/Library/Keychains/System.keychain", &system) == errSecSuccess, let system else { return "unknown" }
    keychains += [login, system]
    let query: [String: Any] = [
        kSecClass as String: kSecClassIdentity,
        kSecUseDataProtectionKeychain as String: false,
        kSecMatchSearchList as String: keychains,
        kSecMatchLimit as String: kSecMatchLimitOne,
        kSecReturnRef as String: true
    ]
    var result: CFTypeRef?
    switch SecItemCopyMatching(query as CFDictionary, &result) {
    case errSecItemNotFound: return "absent"
    case errSecSuccess: return "present"
    default: return "unknown"
    }
}

// Use the same two independent lock observations as Queuekeeper's native
// host check. macOS leaves the session's flag out until a screen has been
// locked, so its absence says nothing: the console's own flag has to be there.
// Neither the console registry nor its private account fields leave the process.
func booleanFact(_ value: Any?) -> Bool? {
    guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
    return number.boolValue
}

func unlockedObservation(uid: uid_t, session: [String: Any], users: [[String: Any]]?,
                         consoleLocked: Any?) -> Bool? {
    guard let users else { return nil }
    let consoles = users.filter { booleanFact($0["kCGSSessionOnConsoleKey"]) == true }
    guard consoles.count == 1, consoles[0]["kCGSSessionUserIDKey"] as? uid_t == uid else { return nil }
    let flags = [session["CGSSessionScreenIsLocked"], consoles[0]["CGSSessionScreenIsLocked"]].compactMap { $0 }
    let facts = flags.map(booleanFact) + [booleanFact(consoleLocked)]
    if facts.contains(where: { $0 == true }) { return false }
    return facts.allSatisfy { $0 == false } ? true : nil
}

func nativeUnlocked(_ session: [String: Any], uid: uid_t) -> Bool? {
    let root = IORegistryGetRootEntry(kIOMainPortDefault)
    guard root != 0 else { return nil }
    defer { IOObjectRelease(root) }
    let users = IORegistryEntryCreateCFProperty(root, "IOConsoleUsers" as CFString, nil, 0)?
        .takeRetainedValue() as? [[String: Any]]
    let lock = IORegistryEntryCreateCFProperty(root, "IOConsoleLocked" as CFString, nil, 0)?
        .takeRetainedValue()
    return unlockedObservation(uid: uid, session: session, users: users, consoleLocked: lock)
}

// These are scoped readiness observations. The OS's permission bits do not
// prove a successful capture or automation event, and a console without a
// protected service has no continuous guard. Never return qualification facts
// from this diagnostic command.
func desktopReadiness(identity: Bool, console: String, sessionUID: uid_t?,
                      onConsole: Bool?, loginDone: Bool?, displayAwake: Bool?,
                      accessibility: Bool?, capture: Bool?, unlocked: Bool? = nil) -> [String: Any] {
    func status(_ measured: Bool?) -> String {
        guard let measured else { return "unknown" }
        return measured ? "confirmed" : "refused"
    }
    let dedicatedConsole = identity && console == "test-user-present" && sessionUID == getuid()
    return ["runnerVersion": runnerVersion, "desktopDiagnosticProtocol": 1,
            "testConsole": status(dedicatedConsole && onConsole == true && loginDone == true),
            "displayAwake": status(displayAwake), "accessibilityPreflight": status(accessibility),
            "capturePreflight": status(capture), "unlocked": status(unlocked),
            "continuousGuard": "unavailable", "desktopQualified": false]
}

func desktopDiagnostics() -> [String: Any] {
    let identity = (try? standardIdentity()) == true
    guard identity else {
        return desktopReadiness(identity: false, console: "unknown", sessionUID: nil,
                                onConsole: nil, loginDone: nil, displayAwake: nil,
                                accessibility: nil, capture: nil)
    }
    let console = primaryConsole()
    // Do not inspect a different user's desktop.
    guard console == "test-user-present" else {
        return desktopReadiness(identity: identity, console: console, sessionUID: nil,
                                onConsole: nil, loginDone: nil, displayAwake: nil,
                                accessibility: nil, capture: nil)
    }
    let session = CGSessionCopyCurrentDictionary() as? [String: Any]
    let uid = session?[kCGSessionUserIDKey as String] as? uid_t
    let onConsole = session?[kCGSessionOnConsoleKey as String] as? Bool
    let loginDone = session?[kCGSessionLoginDoneKey as String] as? Bool
    let dedicated = uid == getuid() && onConsole == true && loginDone == true
    let display = CGMainDisplayID()
    return desktopReadiness(identity: identity, console: console, sessionUID: uid,
                            onConsole: onConsole, loginDone: loginDone,
                            displayAwake: dedicated && display != 0 ? CGDisplayIsAsleep(display) == 0 : nil,
                            accessibility: dedicated ? AXIsProcessTrusted() : nil,
                            capture: dedicated ? CGPreflightScreenCaptureAccess() : nil,
                            unlocked: dedicated ? session.flatMap { nativeUnlocked($0, uid: getuid()) } : nil)
}

// Relay a bounded signed message to the protected root broker. The relay owns
// no key, cannot create a valid reply and forwards no local desktop action.
func desktopRelay(work: Bool) throws {
    let limit = work ? (256 * 1024 * 1024 * 4 / 3 + 1024 * 1024 + 65536) : 65536
    guard try standardIdentity(), transportParent() == true else { throw ProbeFailure.identity }
    var request = Data()
    while let block = try FileHandle.standardInput.read(upToCount: min(65536, limit + 1 - request.count)),
          !block.isEmpty {
        request.append(block)
        guard request.count <= limit else { throw ProbeFailure.fresh }
    }
    guard !request.isEmpty else { throw ProbeFailure.fresh }
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { throw ProbeFailure.fresh }
    let connection = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? connection.close() }
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let path = Array("/var/run/queuekeeper-desktop/control.sock".utf8CString)
    guard path.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw ProbeFailure.fresh }
    withUnsafeMutableBytes(of: &address.sun_path) { destination in
        path.withUnsafeBytes { source in
            destination.copyBytes(from: source)
        }
    }
    address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    let connected = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard connected == 0 else { throw ProbeFailure.fresh }
    var length = UInt64(request.count).bigEndian
    try withUnsafeBytes(of: &length) { try connection.write(contentsOf: Data($0)) }
    try connection.write(contentsOf: request)
    var forwarded = 0
    let outputLimit = work ? 96 * 1024 * 1024 : 65536
    while let block = try connection.read(upToCount: 65536), !block.isEmpty {
        forwarded += block.count
        guard forwarded <= outputLimit else { throw ProbeFailure.fresh }
        try FileHandle.standardOutput.write(contentsOf: block)
    }
    guard forwarded > 0 else { throw ProbeFailure.fresh }
}

// The persistent console helper is started by the root broker in the assigned
// GUI bootstrap domain. Its code is the same reviewed hardened artifact. No
// project or arbitrary parent receives a native command channel.
// macOS refuses the full PROC_PIDTBSDINFO about another account's process to a
// standard account, and gives it only this short form.
func rootProcess(_ pid: pid_t) -> Bool {
    var info = proc_bsdshortinfo()
    let count = proc_pidinfo(pid, PROC_PIDT_SHORTBSDINFO, 0, &info, Int32(MemoryLayout<proc_bsdshortinfo>.size))
    return count == Int32(MemoryLayout<proc_bsdshortinfo>.size) && info.pbsi_uid == 0
}

func rootParent() -> Bool {
    let parent = getppid()
    return parent > 1 && rootProcess(parent) && getppid() == parent
}


#if !QK_RUNNER_TEST && !QK_PICKER_BUILD
do {
    let operation = Array(CommandLine.arguments.dropFirst())
    let fresh = operation == ["baseline-probe", "fresh-provisioning"]
    let desktopFresh = operation == ["baseline-probe", "fresh-provisioning", "desktop"]
    if operation == ["desktop-diagnostics"] {
        let data = try JSONSerialization.data(withJSONObject: desktopDiagnostics(), options: [.sortedKeys])
        FileHandle.standardOutput.write(data + Data([10]))
        exit(0)
    }
    if operation == ["desktop-v1"] || operation == ["desktop-work-v1"] {
        do {
            try desktopRelay(work: operation == ["desktop-work-v1"])
            exit(0)
        } catch {
            FileHandle.standardError.write(Data("guest desktop: protected console service unavailable; run desktop-diagnostics\n".utf8))
            exit(2)
        }
    }
    if operation == ["desktop-console-v1"] {
        try MainActor.assumeIsolated { try desktopConsole() }
        exit(0)
    }
    guard operation == ["baseline-probe"] || operation == ["baseline-diagnostics"] || fresh || desktopFresh else {
        FileHandle.standardError.write(Data("unsupported guest runner operation\n".utf8))
        exit(2)
    }
    let facts = measure()
    let result: [String: Any]
    if fresh || desktopFresh {
        result = try facts.freshReport(desktop: desktopFresh)
    } else if operation == ["baseline-probe"] {
        result = try facts.baseline().report()
    } else {
        result = facts.diagnostic()
    }
    let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
    FileHandle.standardOutput.write(data + Data([10]))
} catch let failure as ProbeFailure {
    FileHandle.standardError.write(Data(("guest baseline: " + failure.rawValue + "\n").utf8))
    exit(2)
} catch {
    FileHandle.standardError.write(Data("guest baseline observation unavailable\n".utf8))
    exit(2)
}
#endif
