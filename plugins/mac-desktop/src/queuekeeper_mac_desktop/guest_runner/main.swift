// Queuekeeper's standalone guest executable. Only the guest agent starts this program.
// The host independently verifies the artifact and its disconnected link.
import Foundation
import Security
import SQLite3
import SystemConfiguration
import Darwin

let runnerVersion = "qk-cli-1"
let runnerProtocol = 1

enum ProbeFailure: String, Error {
    case identity = "use the dedicated standard qk-test login"
    case accounts = "confirm the dedicated guest has only the test login and its account store is accessible and empty"
    case keychain = "confirm the login and system keychains are unlocked and contain no private keys"
    case privacy = "confirm the privacy databases are accessible and contain no authorization entries"
    case console = "log out the guest console before qualifying this CLI runner"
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
    return groups.contains("staff") && !groups.contains("admin") && !groups.contains("wheel")
}

// Require an actual database and a recognized table. Missing or unreadable databases
// and changed schema are unknown. Query only counts, never account names or grants.
func databaseIdentity(_ path: String) -> [Int64]? {
    var info = stat()
    guard lstat(path, &info) == 0, info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_nlink == 1 else { return nil }
    // An immutable read cannot see a WAL or journal. Refuse if either exists,
    // if absence is uncertain, or if the database changes during the read.
    for suffix in ["-wal", "-shm", "-journal"] {
        var sidecar = stat()
        guard lstat(path + suffix, &sidecar) != 0, errno == ENOENT else { return nil }
    }
    return [Int64(info.st_dev), Int64(info.st_ino), info.st_size,
            Int64(info.st_mtimespec.tv_sec), Int64(info.st_mtimespec.tv_nsec),
            Int64(info.st_ctimespec.tv_sec), Int64(info.st_ctimespec.tv_nsec)]
}

func emptyTable(_ path: String, table: String) -> Bool? {
    guard let before = databaseIdentity(path) else { return nil }
    let address = URL(fileURLWithPath: path).absoluteString + "?immutable=1&mode=ro"
    var database: OpaquePointer?
    guard sqlite3_open_v2(address, &database, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK else {
        sqlite3_close(database)
        return nil
    }
    defer { sqlite3_close(database) }
    var statement: OpaquePointer?
    guard sqlite3_prepare_v2(database, "SELECT COUNT(*) FROM " + table, -1, &statement, nil) == SQLITE_OK else {
        return nil
    }
    defer { sqlite3_finalize(statement) }
    guard sqlite3_step(statement) == SQLITE_ROW, sqlite3_column_type(statement, 0) == SQLITE_INTEGER else {
        return nil
    }
    let empty = sqlite3_column_int64(statement, 0) == 0
    guard sqlite3_step(statement) == SQLITE_DONE, databaseIdentity(path) == before else { return nil }
    return empty
}

func accountsEmpty() -> Bool? {
    // A standard process cannot prove the state of another interactive user's
    // protected account store. A second local login is therefore unknown.
    guard let users = try? command("/usr/bin/dscl", [".", "-list", "/Users", "UniqueID"]) else { return nil }
    var foundTest = false
    for line in users.split(separator: "\n") {
        let fields = line.split(whereSeparator: \.isWhitespace)
        guard fields.count == 2, let uid = Int(fields[1]) else { return nil }
        if fields[0] == "qk-test" && uid == Int(getuid()) {
            foundTest = true
        } else if uid >= 501 && !(fields[0] == "nobody" && uid == 65534) {
            return nil
        }
    }
    guard foundTest else { return nil }
    let directory = "/Users/qk-test/Library/Accounts"
    guard let names = try? FileManager.default.contentsOfDirectory(atPath: directory) else { return nil }
    let databases = names.filter { $0.range(of: #"^Accounts[0-9]+\.sqlite$"#, options: .regularExpression) != nil }
    guard !databases.isEmpty, names.filter({ $0.hasSuffix(".sqlite") }).count == databases.count else { return nil }
    for database in databases {
        guard emptyTable(directory + "/" + database, table: "ZACCOUNT") == true else { return nil }
    }
    return true
}

func keychainsEmpty() -> Bool? {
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
    // The search list is configurable. Do not mistake an omitted login keychain
    // or an unobservable local keychain store for evidence of absence.
    let login = "/Users/qk-test/Library/Keychains"
    let systemDirectory = "/Library/Keychains"
    guard inspected.contains(login + "/login.keychain-db") || inspected.contains(login + "/login.keychain"),
          inspected.contains(systemDirectory + "/System.keychain") else { return nil }
    for directory in [login, systemDirectory] {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: directory) else { return nil }
        for name in names where name != ".DS_Store" {
            let path = directory + "/" + name
            // Data-protection keychains and additional, unobserved stores
            // cannot be qualified through the file-keychain enumeration.
            guard inspected.contains(path),
                  let attributes = try? FileManager.default.attributesOfItem(atPath: path),
                  attributes[.type] as? FileAttributeType == .typeRegular else { return nil }
        }
    }
    return true
}

func privacyEmpty() -> Bool? {
    let suffix = "/Library/Application Support/com.apple.TCC/TCC.db"
    guard emptyTable("/Users/qk-test" + suffix, table: "access") == true,
          emptyTable(suffix, table: "access") == true else { return nil }
    return true
}

func consoleAbsent() -> Bool? {
    // The loginwindow's console device belongs to root. A standard login must
    // have no console ownership for this CLI probe.
    var info = stat()
    guard stat("/dev/console", &info) == 0 else { return nil }
    guard info.st_uid == 0 else { return false }
    var uid: uid_t = 0
    var gid: gid_t = 0
    guard let user = SCDynamicStoreCopyConsoleUser(nil, &uid, &gid) else { return nil }
    return user as String == "loginwindow"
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

func measure() throws -> Observations {
    guard try standardIdentity() else { throw ProbeFailure.identity }
    return Observations(testIdentity: true, emptyAccounts: accountsEmpty(), emptyKeychains: keychainsEmpty(),
                        emptyPrivacy: privacyEmpty(), noConsole: consoleAbsent(), localMounts: localMountsOnly(),
                        disconnectedAddresses: noRoutableAddresses())
}

#if !QK_RUNNER_TEST
do {
    guard CommandLine.arguments == [CommandLine.arguments[0], "baseline-probe"] else {
        FileHandle.standardError.write(Data("unsupported guest runner operation\n".utf8))
        exit(2)
    }
    let result = try measure().report()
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
