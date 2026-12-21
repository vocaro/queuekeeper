// Optional disposable-guest-only companion. No daemon, persistent data or
// clipboard observation outside one explicitly armed setup request.
import AppKit
import Foundation
import Darwin

@main
struct GuestSetupCopy {
    @MainActor static func main() async {
        guard CommandLine.arguments.count == 1, getuid() != 0, let account = getpwuid(getuid()), String(cString: account.pointee.pw_name) == "qk-admin", virtualMac() else {
            fputs("Refused: use the disposable guest administrator only.\n", stderr)
            return
        }
        let server = socket(AF_VSOCK, SOCK_STREAM, 0)
        guard server >= 0 else { print("Copy unavailable in this guest."); return }
        defer { close(server) }
        var address = sockaddr_vm()
        address.svm_len = UInt8(MemoryLayout<sockaddr_vm>.size)
        address.svm_family = sa_family_t(AF_VSOCK)
        address.svm_port = SetupCopy.port
        address.svm_cid = UInt32.max  // VMADDR_CID_ANY
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(server, $0, socklen_t(MemoryLayout<sockaddr_vm>.size)) }
        }
        guard bound == 0, listen(server, 1) == 0, fcntl(server, F_SETFL, O_NONBLOCK) == 0 else {
            print("Copy unavailable: the private guest endpoint could not start."); return
        }
        print("Copy ready for this guest setup. Select text in the guest, then click Copy in the host toolbar. Keep this window open.")
        let expiry = ProcessInfo.processInfo.systemUptime + 7200
        while ProcessInfo.processInfo.systemUptime < expiry && !Task.isCancelled {
            var peer = sockaddr_vm()
            var length = socklen_t(MemoryLayout<sockaddr_vm>.size)
            let connection = withUnsafeMutablePointer(to: &peer) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { accept(server, $0, &length) }
            }
            if connection >= 0 {
                if peer.svm_family == sa_family_t(AF_VSOCK) && peer.svm_cid == UInt32(VMADDR_CID_HOST) { await serve(connection) }
                close(connection)
            } else if errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR { break }
            do { try await Task.sleep(for: .milliseconds(50)) } catch { break }
        }
    }

    static func virtualMac() -> Bool {
        var size = 0
        guard sysctlbyname("hw.model", nil, &size, nil, 0) == 0, size > 0, size < 128 else { return false }
        var value = [CChar](repeating: 0, count: size)
        return sysctlbyname("hw.model", &value, &size, nil, 0) == 0 && String(cString: value).hasPrefix("VirtualMac")
    }

    @MainActor static func serve(_ fd: Int32) async {
        let wire = SetupCopyWire(fd: fd)
        do {
            try wire.prepare()
            let request = try await wire.receive(SetupCopy.requestSize, deadline: ProcessInfo.processInfo.systemUptime + 3)
            guard let request = SetupCopy.requestFields(request) else { return }
            let nonce = request.nonce
            // This is the first pasteboard access, after the host's explicit arm.
            let pasteboard = NSPasteboard.general
            let before = pasteboard.changeCount
            guard before >= 0 else { return }
            let deadline = ProcessInfo.processInfo.systemUptime + SetupCopy.timeout
            try await wire.send(SetupCopy.acknowledgement(nonce, before: UInt64(before)), deadline: deadline)
            while ProcessInfo.processInfo.systemUptime < deadline && wire.awaitingRequestOnly() {
                let after = pasteboard.changeCount
                if before != after {
                    guard after >= 0, wire.awaitingRequestOnly() else { return }
                    guard let items = pasteboard.pasteboardItems, items.count == 1, items[0].types.contains(.string),
                          let value = items[0].string(forType: .string), value.utf8.count <= SetupCopy.maxBytes,
                          let text = SetupCopy.freshText(before: before, after: after, confirmed: pasteboard.changeCount,
                                                        items: items.count, data: Data(value.utf8)),
                          SetupCopy.permittedInGuest(text, request: request),
                          let reply = SetupCopy.reply(nonce, before: UInt64(before), after: UInt64(after), text: text) else { return }
                    try await wire.send(reply, deadline: deadline)
                    return
                }
                try await Task.sleep(for: .milliseconds(50))
            }
        } catch { return }
    }
}
