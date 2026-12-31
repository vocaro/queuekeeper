"""What a VM gets from the other end of its Ethernet: an address, the run's names, and nothing else."""
import socket
import struct
import unittest

import host_isolation  # noqa: F401 (keeps the tests off the real hosts)
from queuekeeper_mac_desktop import tart_ethernet as ethernet

VM = bytes.fromhex("62d0dab5c1ca")
EVERY = b"\xff" * 6


def packet(source, target, source_port, port, data, protocol=17):
    header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 28 + len(data), 1, 0, 64, protocol, 0, source, target)
    return EVERY + VM + b"\x08\x00" + header + struct.pack("!HHHH", source_port, port, 8 + len(data), 0) + data


def dhcp(kind, *options):
    """A client's message as RFC 2131 lays it out."""
    data = struct.pack("!BBBBIHH4s4s4s4s16s64s128s4s", 1, 1, 6, 0, 0x11223344, 0, 0, bytes(4), bytes(4), bytes(4), bytes(4),
                       VM, b"", b"", b"\x63\x82\x53\x63") + bytes((53, 1, kind))
    return packet(bytes(4), b"\xff" * 4, 68, 67, data + b"".join(bytes((code, len(value))) + value for code, value in options) + b"\xff")


def lookup(name, kind=1):
    words = b"".join(bytes((len(label),)) + label.encode() for label in name.split(".")) + b"\0"
    return packet(ethernet.GUEST, ethernet.HERE, 50000, 53, struct.pack("!HHHHHH", 7, 0x0100, 1, 0, 0, 0) + words + struct.pack("!HH", kind, 1))


class Answers(unittest.TestCase):
    def setUp(self):
        near, self.far = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(near.close)
        self.addCleanup(self.far.close)
        self.refused = []
        self.end = ethernet.Ethernet(near, lambda name: name == "api.example.com", self.refused.append)

    def payload(self, answer):
        """An answer's UDP data, once its headers are found whole."""
        self.assertEqual(answer[6:14], ethernet.MAC + b"\x08\x00")
        self.assertEqual(ethernet.checksum(answer[14:34]), 0, "a header with its own checksum sums to nothing")
        self.assertEqual(int.from_bytes(answer[16:18], "big"), len(answer) - 14)
        return answer[42:]

    def options(self, data):
        found, at = {}, 240
        while data[at] != 255:
            found[data[at]] = data[at + 2:at + 2 + data[at + 1]]
            at += 2 + data[at + 1]
        return found

    def test_dhcp_gives_the_address_the_router_and_the_dns(self):
        for kind, extra, said in ((1, (), 2), (3, ((54, ethernet.HERE), (50, ethernet.GUEST)), 5)):
            data = self.payload(self.end.answer(dhcp(kind, *extra)))
            self.assertEqual((data[4:8], data[16:20], data[28:34]), (bytes.fromhex("11223344"), ethernet.GUEST, VM))
            found = self.options(data)
            self.assertEqual((found[53], found[3], found[6]), (bytes((said,)), ethernet.HERE, ethernet.HERE))
        self.assertEqual(self.options(self.payload(self.end.answer(dhcp(3, (50, bytes((10, 0, 0, 5)))))))[53], b"\x06")
        self.assertIsNone(self.end.answer(dhcp(3, (54, bytes((10, 0, 0, 1))))), "asked of another server")
        self.assertIsNone(self.end.answer(dhcp(7)))

    def test_only_this_ends_address_is_answered_for(self):
        def ask(address): return self.end.answer(EVERY + VM + bytes.fromhex("08060001080006040001") + VM + ethernet.GUEST + bytes(6) + address)
        said = ask(ethernet.HERE)
        self.assertEqual((said[:6], said[20:22], said[22:32]), (VM, b"\0\2", ethernet.MAC + ethernet.HERE))
        self.assertIsNone(ask(bytes((192, 168, 1, 1))))

    def test_a_named_host_is_the_vms_own_localhost_and_another_does_not_exist(self):
        said = self.payload(self.end.answer(lookup("API.example.com")))
        self.assertEqual((said[3] & 15, said[6:8], said[-4:]), (0, b"\0\1", ethernet.LOCALHOST))
        for kind in (28, 65):  # an IPv6 address and an HTTPS record
            said = self.payload(self.end.answer(lookup("api.example.com", kind)))
            self.assertEqual((said[3] & 15, said[6:8]), (0, b"\0\0"))
        said = self.payload(self.end.answer(lookup("evil.example.com")))
        self.assertEqual((said[3] & 15, said[6:8]), (3, b"\0\0"))
        self.assertEqual(self.refused, ["evil.example.com"])

    def test_nothing_else_is_answered_or_forwarded(self):
        elsewhere = bytes((1, 1, 1, 1))
        for frame in (packet(ethernet.GUEST, elsewhere, 50000, 443, b"x", protocol=6), packet(ethernet.GUEST, elsewhere, 50000, 53, b"x" * 30),
                      packet(ethernet.GUEST, ethernet.HERE, 50000, 80, b"x"), EVERY + VM + b"\x86\xdd" + bytes(60), b"", b"short"):
            with self.subTest(frame=frame[:50]): self.assertIsNone(self.end.answer(frame))

    def test_a_cut_or_broken_frame_does_not_end_it(self):
        self.end.start()
        self.addCleanup(self.end.close)
        self.far.settimeout(20)
        for whole in (dhcp(1), lookup("api.example.com")):
            for size in range(1, len(whole), 7):
                self.far.send(whole[:size])
                if size % 5 == 0:  # so that its buffer never fills
                    self.far.send(dhcp(1))
                    while len(self.far.recv(65536)) < 300: pass
        self.far.send(lookup("api.example.com"))
        while ethernet.LOCALHOST != self.far.recv(65536)[-4:]: pass
