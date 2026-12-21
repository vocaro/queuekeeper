// Setup-only guest text copy: one fixed-size challenge, acknowledgement and
// bounded plain-text reply per connection. No general command channel.
import Foundation
import CryptoKit
import Darwin

enum CopyWireError: Error { case refused, disconnected, expired }

enum SetupCopy {
    static let port: UInt32 = 48173
    static let maxBytes = 4096
    static let nonceSize = 16
    static let timeout: TimeInterval = 20
    static let requestSize = 4 + nonceSize + 1 + 32
    static let ackSize = 1 + nonceSize + 8
    static let replySize = 1 + nonceSize + 8 + 8 + 4

    struct Reply {
        let length: Int
        let before: UInt64
        let after: UInt64
    }

    static func nonce() -> Data {
        var random = SystemRandomNumberGenerator()
        return Data((0..<nonceSize).map { _ in UInt8.random(in: .min ... .max, using: &random) })
    }

    struct Request {
        let nonce: Data
        let credentialLength: Int
        let exclusionDigest: Data
    }

    // A fresh salted exclusion digest lets the companion reject the generated
    // credential before sending text, without disclosing the credential itself.
    static func request(_ nonce: Data, credential: String) -> Data? {
        let normalized = normalizedText(credential)
        guard nonce.count == nonceSize, !normalized.isEmpty, normalized.count <= 64 else { return nil }
        let digest = Data(SHA256.hash(data: nonce + normalized))
        return Data("QKC1".utf8) + nonce + Data([UInt8(normalized.count)]) + digest
    }

    static func requestFields(_ data: Data) -> Request? {
        guard data.count == requestSize, data.prefix(4) == Data("QKC1".utf8) else { return nil }
        let length = Int(data[4 + nonceSize])
        guard length > 0, length <= 64 else { return nil }
        return Request(nonce: Data(data.dropFirst(4).prefix(nonceSize)), credentialLength: length,
                       exclusionDigest: Data(data.suffix(32)))
    }

    private static func normalizedText(_ text: String) -> Data {
        Data(text.filter { !$0.isWhitespace }.lowercased().utf8)
    }

    static func permittedInGuest(_ data: Data, request: Request) -> Bool {
        guard let text = validText(data) else { return false }
        let normalized = normalizedText(text)
        let length = request.credentialLength
        guard normalized.count >= length else { return true }
        for offset in 0...(normalized.count - length) {
            let candidate = normalized.subdata(in: offset..<(offset + length))
            if Data(SHA256.hash(data: request.nonce + candidate)) == request.exclusionDigest { return false }
        }
        return true
    }

    private static func bytes(_ value: UInt64, count: Int) -> Data {
        Data((0..<count).reversed().map { UInt8(truncatingIfNeeded: value >> ($0 * 8)) })
    }

    private static func number(_ data: Data.SubSequence) -> UInt64 {
        data.reduce(0) { ($0 << 8) | UInt64($1) }
    }

    static func acknowledgement(_ nonce: Data, before: UInt64) -> Data {
        Data([1]) + nonce + bytes(before, count: 8)
    }

    static func acknowledged(_ data: Data, nonce: Data) -> UInt64? {
        guard data.count == ackSize, data.first == 1, Data(data.dropFirst().prefix(nonceSize)) == nonce else { return nil }
        return number(data.suffix(8))
    }

    static func reply(_ nonce: Data, before: UInt64, after: UInt64, text: Data) -> Data? {
        guard before != after, validText(text) != nil else { return nil }
        return Data([2]) + nonce + bytes(before, count: 8) + bytes(after, count: 8) + bytes(UInt64(text.count), count: 4) + text
    }

    static func replyHeader(_ data: Data, nonce: Data, before: UInt64) -> Reply? {
        guard data.count == replySize, data.first == 2, Data(data.dropFirst().prefix(nonceSize)) == nonce else { return nil }
        let counts = data.dropFirst(1 + nonceSize)
        let original = number(counts.prefix(8)), fresh = number(counts.dropFirst(8).prefix(8))
        let length = number(data.suffix(4))
        guard original == before, fresh != before, length > 0, length <= UInt64(maxBytes) else { return nil }
        return Reply(length: Int(length), before: original, after: fresh)
    }

    static func validText(_ data: Data) -> String? {
        guard !data.isEmpty, data.count <= maxBytes, let text = String(data: data, encoding: .utf8),
              text.unicodeScalars.allSatisfy({ scalar in
                  scalar == "\n" || scalar == "\t" || scalar == "\r" ||
                      (scalar.properties.generalCategory != .control && scalar.properties.generalCategory != .format)
              }) else { return nil }
        return text
    }

    static func permittedText(_ data: Data, credential: String) -> String? {
        guard let text = validText(data), !credential.isEmpty else { return nil }
        // Refuse the generated credential even if a copied line wraps it.
        let folded = text.filter { !$0.isWhitespace }.lowercased()
        guard !folded.contains(credential.lowercased()) else { return nil }
        return text
    }

    static func freshText(before: Int, after: Int, confirmed: Int, items: Int, data: Data?) -> Data? {
        guard before != after, after == confirmed, items == 1, let data, validText(data) != nil else { return nil }
        return data
    }
}

// Nonblocking, bounded I/O on the original per-VM socket only. These helpers
// are also used by the GUI-user companion, and never access a pasteboard.
@MainActor
struct SetupCopyWire {
    let fd: Int32

    func prepare() throws {
        let flags = fcntl(fd, F_GETFL)
        var enabled: Int32 = 1
        guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0,
              setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, socklen_t(MemoryLayout<Int32>.size)) == 0 else {
            throw CopyWireError.disconnected
        }
    }

    private func check(_ deadline: TimeInterval) throws {
        try Task.checkCancellation()
        guard ProcessInfo.processInfo.systemUptime < deadline else { throw CopyWireError.expired }
    }

    private func wouldWait() -> Bool { errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR }

    func send(_ data: Data, deadline: TimeInterval) async throws {
        guard data.count <= SetupCopy.maxBytes + SetupCopy.replySize else { throw CopyWireError.refused }
        var offset = 0
        while offset < data.count {
            try check(deadline)
            let count = data.withUnsafeBytes { Darwin.write(fd, $0.baseAddress!.advanced(by: offset), data.count - offset) }
            if count > 0 { offset += count }
            else if count < 0 && wouldWait() { try await Task.sleep(for: .milliseconds(20)) }
            else { throw CopyWireError.disconnected }
        }
    }

    func receive(_ length: Int, deadline: TimeInterval) async throws -> Data {
        guard length > 0, length <= SetupCopy.maxBytes + SetupCopy.replySize else { throw CopyWireError.refused }
        var data = Data(count: length)
        var offset = 0
        while offset < length {
            try check(deadline)
            let count = data.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress!.advanced(by: offset), length - offset) }
            if count > 0 { offset += count }
            else if count < 0 && wouldWait() { try await Task.sleep(for: .milliseconds(20)) }
            else { throw CopyWireError.disconnected }
        }
        return data
    }

    func awaitingRequestOnly() -> Bool {
        var byte: UInt8 = 0
        let count = recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT)
        return count < 0 && wouldWait()
    }
}
