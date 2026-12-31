"""The other end of a disposable VM's Ethernet, for a run whose operator approved its network.

Xcode and much else on macOS take no proxy from the environment, and give up at once on a Mac without a default route or
DNS. So this gives the VM an address, and answers the names the run may reach with the VM's own localhost, where its relay
listens (tart_relay). It speaks ARP, DHCP and DNS to the VM alone and forwards nothing: a packet for any other address
is dropped here. The addresses are from a range kept for documentation, so none is a real machine's.
"""
import ipaddress
import socket
import struct
import threading

MAC = bytes.fromhex("02716b000001")
HERE, GUEST = (ipaddress.ip_address(address).packed for address in ("192.0.2.1", "192.0.2.2"))
MASK = bytes((255, 255, 255, 0))
LOCALHOST = bytes((127, 0, 0, 1))
BROADCAST = b"\xff" * 4
A = 1


def checksum(data):
    if len(data) % 2: data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16: total = (total & 0xffff) + (total >> 16)
    return ~total & 0xffff


def udp(target, address, source_port, port, data):
    """An Ethernet frame to the machine target at address. UDP over IPv4 may leave its own checksum out."""
    header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 28 + len(data), 0, 0, 64, 17, 0, HERE, address)
    header = header[:10] + struct.pack("!H", checksum(header)) + header[12:]
    return target + MAC + b"\x08\x00" + header + struct.pack("!HHHH", source_port, port, 8 + len(data), 0) + data


def arp(frame):
    """The answer to a question for this end's address, and for no other."""
    body = frame[14:42]
    if len(body) < 28 or body[:8] != bytes.fromhex("0001080006040001") or body[24:28] != HERE: return None
    return body[8:14] + MAC + b"\x08\x06" + bytes.fromhex("0001080006040002") + MAC + HERE + body[8:18]


def dhcp(frame, data):
    if len(data) < 241 or data[0] != 1 or data[236:240] != b"\x63\x82\x53\x63": return None
    options, at = {}, 240
    while at + 1 < len(data) and data[at] != 255:
        if data[at] == 0: at += 1; continue
        options[data[at]] = data[at + 2:at + 2 + data[at + 1]]
        at += 2 + data[at + 1]
    asked = options.get(53)
    if asked not in (b"\x01", b"\x03"): return None
    if asked == b"\x03" and options.get(54, HERE) != HERE: return None
    wanted = options.get(50, data[12:16])
    refused = asked == b"\x03" and wanted != GUEST  # an address kept from another network
    given = [(53, b"\x06" if refused else b"\x02" if asked == b"\x01" else b"\x05"), (54, HERE)]
    if not refused: given += [(51, struct.pack("!I", 86400)), (1, MASK), (3, HERE), (6, HERE)]
    reply = (bytes((2, 1, 6, 0)) + data[4:8] + bytes(2) + b"\x80\x00" + bytes(4) + (bytes(4) if refused else GUEST) + HERE
             + bytes(4) + data[28:44] + bytes(192) + data[236:240]
             + b"".join(bytes((kind, len(value))) + value for kind, value in given) + b"\xff")
    return udp(b"\xff" * 6, BROADCAST, 67, 68, reply.ljust(300, b"\0"))


def question(data):
    """(the name asked, its type, the question's own bytes), or None for anything but one plain question."""
    if len(data) < 17 or data[2] & 0xf8 or data[4:6] != b"\0\1": return None
    labels, at = [], 12
    while at < len(data) and data[at]:
        length = data[at]
        if length > 63 or at + 1 + length >= len(data): return None
        labels.append(data[at + 1:at + 1 + length].decode("latin-1"))
        at += 1 + length
    if at + 5 > len(data) or data[at + 3:at + 5] != b"\0\1": return None
    return ".".join(labels).lower(), int.from_bytes(data[at + 1:at + 3], "big"), data[12:at + 5]


class Ethernet:
    """Serves the VM at the other end of link, a datagram socket that carries whole frames. named(name) says whether
    the run may reach the name on some port; the proxy still judges each connection."""

    def __init__(self, link, named, refused):
        self.link, self.named, self.refused = link, named, refused
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def start(self):
        self.link.settimeout(0.5)
        self.thread.start()
        return self

    def close(self):
        self.closed.set()
        if self.thread.is_alive(): self.thread.join()

    def serve(self):
        while not self.closed.is_set():
            try: frame = self.link.recv(65536)
            except TimeoutError: continue
            except OSError: return
            if not frame: return
            try: answer = self.answer(frame)
            except (struct.error, IndexError): continue  # cut short
            if answer:
                try: self.link.send(answer)
                except OSError: pass  # its buffer is full or it is gone: it asks again

    def answer(self, frame):
        kind = frame[12:14]
        if kind == b"\x08\x06": return arp(frame)
        packet = frame[14:]
        if kind != b"\x08\x00" or len(packet) < 28 or packet[0] >> 4 != 4 or packet[9] != 17: return None
        if int.from_bytes(packet[6:8], "big") & 0x3fff: return None  # a fragment
        start, total = (packet[0] & 15) * 4, int.from_bytes(packet[2:4], "big")
        source, port, length = struct.unpack("!HHH", packet[start:start + 6])
        data = packet[start + 8:min(start + length, total)]
        if port == 67: return dhcp(frame, data)
        if port == 53 and packet[16:20] == HERE:
            reply = self.dns(data)
            return reply and udp(frame[6:12], packet[12:16], 53, source, reply)
        return None

    def dns(self, data):
        asked = question(data)
        if asked is None: return None
        name, kind, words = asked
        named = self.named(name)
        # An allowed name has an IPv4 address and nothing else, so that no client tries IPv6 or QUIC. Another does not exist.
        given = [b"\xc0\x0c" + struct.pack("!HHIH", A, 1, 30, 4) + LOCALHOST] if named and kind == A else []
        if not named and kind == A: self.refused(name)
        return (data[:2] + bytes((0x81 if data[2] & 1 else 0x80, 0x80 if named else 0x83))
                + struct.pack("!HHHH", 1, len(given), 0, 0) + words + b"".join(given))
