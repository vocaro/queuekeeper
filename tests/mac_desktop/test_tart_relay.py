"""A VM's way to the approved hosts. The two processes of the VM run here, on this Mac, and reach a server of the test's."""
import contextlib
import socket
import ssl
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 (keeps the tests off the real hosts)
from queuekeeper import guest_network
from queuekeeper.waiting import stretched
from queuekeeper_mac_desktop import tart_relay


class Server:
    """Answers each connection with what it was sent, in capitals, until that side closes."""

    def __init__(self):
        self.socket = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.port = self.socket.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try: client, _ = self.socket.accept()
            except OSError: return
            threading.Thread(target=self.answer, args=(client,), daemon=True).start()

    def answer(self, client):
        with client:
            while data := client.recv(65536): client.sendall(data.upper())


class Relays(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.socket.close)
        self.started = []
        # A port of its own, which the relay listens on, and not one that a service here could have.
        with socket.create_server(("127.0.0.1", 0)) as free: self.tls = free.getsockname()[1]
        self.host = f"api.example.com:{self.tls}"
        self.enterContext(patch.object(tart_relay, "OUTSIDE", ()))
        self.addresses = self.enterContext(patch.object(tart_relay, "own_addresses", return_value=[]))
        # The name stands for the test's server, which a VM could not reach otherwise.
        real = socket.create_connection
        self.enterContext(patch.object(guest_network.PublicProxy, "connect", lambda proxy, host, port: real(
            ("127.0.0.1", self.server.port), timeout=10)))
        self.connect = real

    def start(self, words):
        process = subprocess.Popen(words, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.started.append(process)
        self.addCleanup(process.stdout.close)
        return process

    def relay(self):
        relay = tart_relay.Relay([self.host], self.start)
        self.addCleanup(relay.close)
        return relay

    def ask(self, relay, target):
        client = self.connect(("127.0.0.1", relay.port), timeout=20)
        self.addCleanup(client.close)
        client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        return client, client.recv(200)

    def test_a_named_host_is_reached_and_another_refused(self):
        relay = self.relay().open(stretched(30))
        self.assertEqual(relay.proxy.refused, [], "the check of the relay itself is not the run's")
        client, said = self.ask(relay, self.host)
        self.assertIn(b" 200 ", said)
        client.sendall(b"hello")
        self.assertEqual(client.recv(100), b"HELLO")
        self.assertIn(b" 403 ", self.ask(relay, "192.168.1.1:443")[1])
        self.assertEqual(relay.proxy.refused, ["192.168.1.1:443"])

    def test_a_program_that_uses_no_proxy_is_taken_by_the_name_it_asks_tls_for(self):
        relay = self.relay().open(stretched(30))
        for name, answered in (("api.example.com", True), ("evil.example.com", False)):
            context, out = ssl.create_default_context(), ssl.MemoryBIO()
            with contextlib.suppress(ssl.SSLWantReadError):
                context.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name).do_handshake()
            first = out.read()
            with self.connect(("127.0.0.1", self.tls), timeout=20) as client:
                client.sendall(first)
                got = b""
                while len(got) < len(first) and (data := client.recv(65536)): got += data
            self.assertEqual(got, first.upper() if answered else b"", name)
        self.assertEqual(relay.proxy.refused, [f"evil.example.com:{self.tls}"])

    def test_many_connections_at_once_each_keep_their_own_bytes(self):
        relay = self.relay().open(stretched(30))
        failures = []

        def transfer(number):
            try:
                client, said = self.ask(relay, self.host)
                sent = (f"connection-{number}-" * 20000).encode()
                threading.Thread(target=client.sendall, args=(sent,), daemon=True).start()
                got = b""
                while len(got) < len(sent) and (data := client.recv(65536)): got += data
                if got != sent.upper(): failures.append(number)
            except OSError as error: failures.append((number, error))
        threads = [threading.Thread(target=transfer, args=(number,)) for number in range(3 * tart_relay.IDLE)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(60)
        self.assertEqual(failures, [])

    def test_a_vm_that_reaches_the_network_by_itself_is_refused(self):
        self.addresses.return_value = ["127.0.0.1"]  # refuses port 443, which is an answer all the same
        with self.assertRaisesRegex(ValueError, "without the relay"): self.relay().open(stretched(30))

    def test_a_relay_that_does_not_refuse_or_does_not_start_is_not_used(self):
        with patch.object(guest_network.PublicProxy, "admits", return_value=True), \
                self.assertRaisesRegex(ValueError, "did not refuse"):
            self.relay().open(stretched(30))
        relay = tart_relay.Relay([self.host], lambda words: self.start(["/usr/bin/true"]))
        self.addCleanup(relay.close)
        with self.assertRaisesRegex(ValueError, "did not start"): relay.open(stretched(30))

    def test_closing_ends_every_process_and_connection(self):
        relay = self.relay().open(stretched(30))
        client, _ = self.ask(relay, self.host)
        self.assertTrue(relay.alive())
        relay.close()
        self.assertFalse(relay.alive())
        deadline = time.monotonic() + stretched(10)
        while any(process.poll() is None for process in self.started) and time.monotonic() < deadline: time.sleep(0.05)
        self.assertEqual([process.args for process in self.started if process.poll() is None], [])
        with self.assertRaises(OSError):
            self.connect(("127.0.0.1", relay.port), timeout=2)


class Addresses(unittest.TestCase):
    def test_this_macs_own_addresses_are_read_from_ifconfig(self):
        # From macOS 27.3's `ifconfig -a inet`, with the addresses changed.
        said = ("lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384\n\tinet 127.0.0.1 netmask 0xff000000\n"
                "en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n"
                "\tinet 192.0.2.10 netmask 0xffffff00 broadcast 192.0.2.255\n")
        with patch.object(tart_relay.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, said)):
            self.assertEqual(tart_relay.own_addresses(), ["192.0.2.10"])
