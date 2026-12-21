// Classify the same visible key references as the
// pinned runner, without outputting paths, labels, keys or identities.
import Foundation
import Security
import Darwin

private enum Presence: String {
    case present = "private-key-present"
    case empty = "no-visible-private-key"
    case unknown = "unavailable"
    case absent = "not-listed"
}

private func combine(_ values: [Presence]) -> Presence {
    if values.contains(.present) { return .present }
    if values.contains(.unknown) { return .unknown }
    return values.isEmpty ? .absent : .empty
}

private func classify(_ path: String) -> String {
    if ["/Users/qk-test/Library/Keychains/login.keychain-db", "/Users/qk-test/Library/Keychains/login.keychain"].contains(path) {
        return "testLogin"
    }
    if path == "/Library/Keychains/System.keychain" { return "system" }
    return "other"
}

private func visibility(_ keychain: SecKeychain) -> Presence {
    var status: SecKeychainStatus = 0
    guard SecKeychainGetStatus(keychain, &status) == errSecSuccess,
          status & SecKeychainStatus(kSecUnlockStateStatus) != 0,
          status & SecKeychainStatus(kSecReadPermStatus) != 0 else { return .unknown }
    let query: [String: Any] = [
        kSecClass as String: kSecClassKey,
        kSecAttrKeyClass as String: kSecAttrKeyClassPrivate,
        kSecUseDataProtectionKeychain as String: false,
        kSecMatchSearchList as String: [keychain],
        kSecMatchLimit as String: kSecMatchLimitOne,
        kSecReturnRef as String: true
    ]
    // Only an opaque reference, immediately discarded. No key attributes,
    // extraction, signing, authentication or change of keychain settings.
    var reference: CFTypeRef?
    let result = SecItemCopyMatching(query as CFDictionary, &reference)
    if result == errSecSuccess { return .present }
    if result == errSecItemNotFound { return .empty }
    return .unknown
}

private func observations() -> [String: String] {
    let unavailable = ["testLogin": Presence.unknown.rawValue,
                       "system": Presence.unknown.rawValue, "other": Presence.unknown.rawValue]
    var model = [CChar](repeating: 0, count: 256)
    var length = model.count
    guard getuid() >= 501, let user = getpwuid(getuid()),
          String(cString: user.pointee.pw_name) == "qk-test",
          sysctlbyname("hw.model", &model, &length, nil, 0) == 0,
          String(cString: model).hasPrefix("VirtualMac"),
          SecKeychainSetUserInteractionAllowed(false) == errSecSuccess else {
        return unavailable
    }
    var searchList: CFArray?
    guard SecKeychainCopySearchList(&searchList) == errSecSuccess,
          let keychains = searchList as? [SecKeychain] else { return unavailable }

    var categories: [String: [Presence]] = ["testLogin": [], "system": [], "other": []]
    for keychain in keychains {
        var length: UInt32 = 4096
        var path = [CChar](repeating: 0, count: Int(length))
        guard SecKeychainGetPath(keychain, &length, &path) == errSecSuccess else {
            // An unclassified reference must never be attributed to System.
            let presence = visibility(keychain)
            categories["other"]!.append(presence == .present ? .present : .unknown)
            continue
        }
        let category = path.withUnsafeBufferPointer { classify(String(cString: $0.baseAddress!)) }
        categories[category]!.append(visibility(keychain))
    }
    // The headless agent's search list may omit its own login keychain.
    // Check only the two known standard-login locations without creating them.
    for path in ["/Users/qk-test/Library/Keychains/login.keychain-db",
                 "/Users/qk-test/Library/Keychains/login.keychain"] {
        var info = stat()
        if lstat(path, &info) != 0 {
            if errno != ENOENT { categories["testLogin"]!.append(.unknown) }
            continue
        }
        var login: SecKeychain?
        if SecKeychainOpen(path, &login) == errSecSuccess, let login {
            categories["testLogin"]!.append(visibility(login))
        } else {
            categories["testLogin"]!.append(.unknown)
        }
    }
    var system: SecKeychain?
    if SecKeychainOpen("/Library/Keychains/System.keychain", &system) == errSecSuccess,
       let system {
        categories["system"]!.append(visibility(system))
    } else {
        categories["system"]!.append(.unknown)
    }
    return categories.mapValues { combine($0).rawValue }
}

#if QK_TEST_KEYCHAIN
precondition(classify("/Users/qk-test/Library/Keychains/login.keychain-db") == "testLogin")
precondition(classify("/Library/Keychains/System.keychain") == "system")
precondition(classify("/synthetic/unrelated") == "other")
precondition(combine([]) == .absent)
precondition(combine([.empty, .unknown]) == .unknown)
precondition(combine([.empty, .present, .unknown]) == .present)
precondition(combine([.empty, .empty]) == .empty)
#else
let data = try JSONSerialization.data(withJSONObject: observations(), options: [.sortedKeys])
FileHandle.standardOutput.write(data + Data([10]))
#endif
