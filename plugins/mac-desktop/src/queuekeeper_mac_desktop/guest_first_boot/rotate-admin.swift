// Invoked only by the reviewed offline installer inside the disposable guest.
// No credential is emitted, persisted, or passed through a process argument.
import Foundation
import OpenDirectory
import Security
import Darwin

private let setupPassword = "queuekeeper"
private enum RotationError: Error { case refused }

private func freshPassword() throws -> String {
    var bytes = [UInt8](repeating: 0, count: 32)
    let status = bytes.withUnsafeMutableBytes { SecRandomCopyBytes(kSecRandomDefault, $0.count, $0.baseAddress!) }
    guard status == errSecSuccess else {
        throw RotationError.refused
    }
    return Data(bytes).base64EncodedString()
}

private func rotate(verify: (String) throws -> Void, change: (String, String) throws -> Void) throws {
    let replacement = try freshPassword()
    try verify(setupPassword)
    try change(setupPassword, replacement)
    try verify(replacement)
    // A generic authentication or directory error is not proof of rejection.
    do {
        try verify(setupPassword)
    } catch let error as NSError {
        guard error.domain == ODFrameworkErrorDomain, error.code == Int(kODErrorCredentialsInvalid.rawValue) else {
            throw RotationError.refused
        }
        return
    }
    throw RotationError.refused
}

#if QK_TEST_ROTATION
let firstRandom = try freshPassword()
let secondRandom = try freshPassword()
precondition(firstRandom != secondRandom)
var stored = setupPassword
var accepted = false
try rotate(verify: { value in
    guard value == stored else {
        throw NSError(domain: ODFrameworkErrorDomain, code: Int(kODErrorCredentialsInvalid.rawValue))
    }
}, change: { old, new in
    precondition(old == setupPassword && new != old && Data(base64Encoded: new)?.count == 32)
    stored = new
    accepted = true
})
precondition(accepted && stored != setupPassword)
for failure in 0..<4 {
    var step = 0
    do {
        try rotate(verify: { _ in
            step += 1
            if failure == 0 && step == 1 || failure == 2 && step == 2 {
                throw RotationError.refused
            }
            if failure == 3 && step == 3 {
                throw NSError(domain: "unrelated", code: Int(kODErrorCredentialsInvalid.rawValue))
            }
        }, change: { _, _ in
            if failure == 1 { throw RotationError.refused }
        })
        preconditionFailure("unverified rotation accepted")
    } catch { }
}
do {
    try rotate(verify: { _ in }, change: { _, _ in })
    preconditionFailure("unchanged setup password accepted")
} catch { }
#else
do {
    var model = [CChar](repeating: 0, count: 256)
    var size = model.count
    guard geteuid() == 0, CommandLine.arguments.count == 2,
          sysctlbyname("hw.model", &model, &size, nil, 0) == 0,
          String(cString: model).hasPrefix("VirtualMac"),
          let expectedGUID = UUID(uuidString: CommandLine.arguments[1]) else {
        throw RotationError.refused
    }
    func localRecord() throws -> ODRecord {
        let node = try ODNode(session: ODSession.default(), type: UInt32(kODNodeTypeLocalNodes))
        let record = try node.record(withRecordType: kODRecordTypeUsers, name: "qk-admin",
                                     attributes: [kODAttributeTypeGUID])
        let values = try record.values(forAttribute: kODAttributeTypeGUID)
        guard values.count == 1, let raw = values.first as? String, UUID(uuidString: raw) == expectedGUID else {
            throw RotationError.refused
        }
        return record
    }
    try rotate(verify: { try localRecord().verifyPassword($0) },
               change: { try localRecord().changePassword($0, toPassword: $1) })
    print("qk-admin-rotation-verified-v1")
} catch {
    // Directory and password-policy errors may carry private record details.
    // Only the installer reports this fixed result.
    exit(2)
}
#endif
