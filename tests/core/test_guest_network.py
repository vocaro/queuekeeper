"""The operator's approval of one networked VM run, the proxy it gets, and what is taken out of its output."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import socket
import ssl
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 (keeps the tests off the real hosts)
from queuekeeper import farm, guest_network, isolation, sandbox

COMMIT = "a" * 40
HOSTS = ["api.example.com:443"]
# Made up for these tests: no key.
SECRET = (b"-----BEGIN PRIVATE KEY-----\nAAAAthisIsNotAKeyButHasItsShape0123456789\n"
          b"BBBBsecondLineOfTheSameMadeUpThing\n-----END PRIVATE KEY-----\n")


def workload(commit=COMMIT, lane="export", profile="cli-v1", network=HOSTS, arguments=()):
    return SimpleNamespace(project=SimpleNamespace(commit=commit), lane=lane, arguments=arguments,
                           requirement=isolation.requirement("lane", {"kind": "clean-vm", "profile": profile, "network": network}))


class Approvals(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(guest_network.offload_host, "admission_directory", return_value=self.base / "here"))
        self.key = self.base / "key.p8"
        self.key.write_bytes(SECRET)
        self.key.chmod(0o600)

    def approve(self, **options):
        return guest_network.approve(**{"profile": "cli-v1", "commit": COMMIT, "lane": "export", "network": HOSTS,
                                        "files": {"KEY": self.key}, "seconds": 60, **options})

    def test_an_approval_serves_one_run_and_its_record_holds_no_secret(self):
        record = self.approve()
        path, = guest_network.directory().glob("*.json")
        self.assertNotIn("AAAAthis", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(guest_network.covering(workload())["id"], record["id"])
        grant = guest_network.take(workload())
        self.assertEqual((grant.network, grant.secrets), (tuple(HOSTS), {"KEY": SECRET}))
        self.assertNotIn("AAAAthis", repr(grant))
        with self.assertRaisesRegex(isolation.Unavailable, "no approval"): guest_network.take(workload())

    def test_another_commit_lane_profile_host_or_argument_is_not_covered(self):
        self.approve()
        for other in ({"commit": "b" * 40}, {"lane": "upload"}, {"profile": "cli-v2"}, {"arguments": ("--upload",)},
                      {"network": [*HOSTS, "upload.example.com:443"]}, {"network": ["*.example.com:443"]}):
            with self.subTest(other), self.assertRaisesRegex(isolation.Unavailable, "Nothing ran"):
                guest_network.take(workload(**other))
        guest_network.take(workload())

    def test_an_expired_or_revoked_approval_and_a_changed_secret_do_not_serve(self):
        self.approve()
        with patch.object(guest_network.time, "time", return_value=time.time() + 61):
            with self.assertRaises(isolation.Unavailable): guest_network.take(workload())
        self.assertEqual(guest_network.approvals(), [])
        guest_network.revoke(self.approve()["id"])
        with self.assertRaises(isolation.Unavailable): guest_network.take(workload())
        self.approve()
        self.key.chmod(0o644)
        with self.assertRaisesRegex(isolation.Unavailable, "no longer be read") as refused: guest_network.take(workload())
        self.assertNotIn(str(self.base), str(refused.exception))

    def test_a_secret_is_a_private_regular_file(self):
        link = self.base / "link"
        link.symlink_to(self.key)
        shared, empty = self.base / "shared", self.base / "empty"
        for path in (shared, empty): path.touch(mode=0o600)
        shared.write_text("readable by all")
        shared.chmod(0o644)
        for path in (link, shared, empty, self.base, self.base / "absent"):
            with self.subTest(path.name), self.assertRaises(ValueError): self.approve(files={"KEY": path})
        for bad in ({"files": {"../KEY": self.key}}, {"commit": "abc123"}, {"seconds": 90000}, {"network": ["*:443"]}):
            with self.subTest(bad), self.assertRaises(ValueError): self.approve(**bad)
        self.assertEqual(guest_network.approvals(), [])

    def command(self, *words, answer=None):
        """qk farm vm network, with a terminal that gives answer, or without one."""
        terminal = SimpleNamespace(isatty=lambda: answer is not None, write=lambda text: None, flush=lambda: None)
        with patch.object(guest_network.offload_host, "environment_operator"), patch.object(guest_network.sys, "stdin", terminal), \
                patch("builtins.input", return_value=answer), contextlib.redirect_stdout(StringIO()) as out, \
                contextlib.redirect_stderr(StringIO()) as errors:
            errors.isatty = lambda: answer is not None
            status = farm.main(["vm", "network", *words])
        return status, out.getvalue() + errors.getvalue()

    def test_only_a_person_at_a_terminal_approves(self):
        words = ["cli-v1", "--commit", COMMIT, "--lane", "export", "--allow", HOSTS[0], "--secret", f"KEY={self.key}"]
        status, said = self.command(*words)
        self.assertEqual(status, 2)
        self.assertIn("at a terminal", said)
        self.assertEqual(self.command(*words, answer="")[0], 1)
        self.assertEqual(guest_network.approvals(), [])
        status, said = self.command(*words, answer="approve")
        self.assertEqual(status, 0)
        self.assertIn("KEY", said)
        self.assertNotIn("AAAAthis", said)
        record, = guest_network.approvals()
        self.assertIn(record["id"], self.command()[1])
        self.assertEqual(self.command("--revoke", record["id"])[0], 0)
        self.assertEqual(guest_network.approvals(), [])


class Proxy(unittest.TestCase):
    def ask(self, proxy, target):
        near, far = socket.socketpair()
        with near:
            near.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            proxy.handle(far)
            return near.recv(100)

    def test_a_named_host_that_leads_to_a_local_address_is_refused(self):
        proxy = guest_network.PublicProxy(HOSTS)
        for addresses in (["127.0.0.1"], ["192.168.1.20"], ["10.0.0.1"], ["169.254.1.1"], ["100.64.0.1"], ["224.0.0.251"],
                          ["93.184.216.34", "192.168.1.20"], []):
            found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]
            with self.subTest(addresses), patch.object(guest_network.socket, "getaddrinfo", return_value=found), \
                    patch.object(socket, "create_connection", side_effect=AssertionError("connected")):
                self.assertIn(b" 403 ", self.ask(proxy, HOSTS[0]))
        self.assertEqual(proxy.refused, HOSTS)
        self.assertEqual(proxy.reached, {})

    def test_it_connects_to_the_address_it_checked_and_says_what_was_reached(self):
        proxy = guest_network.PublicProxy(HOSTS)
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        near, far = socket.socketpair()
        near.close()
        with patch.object(guest_network.socket, "getaddrinfo", return_value=found) as resolved, \
                patch.object(socket, "create_connection", return_value=far) as connected:
            self.assertIn(b" 200 ", self.ask(proxy, HOSTS[0]))
        self.assertEqual(resolved.call_args.args[2], socket.AF_INET)
        self.assertEqual(connected.call_args.args[0], ("93.184.216.34", 443))
        self.assertIn(b" 403 ", self.ask(proxy, "other.example.com:443"))
        self.assertIn(b" 403 ", self.ask(proxy, "93.184.216.34:443"))
        self.assertEqual(proxy.summary(), "queuekeeper: guest network: reached api.example.com:443 (1); "
                                          "refused 93.184.216.34:443, other.example.com:443\n")


def hello(name, version=None):
    """The first message of a TLS connection to name, by Python's own TLS."""
    context = ssl.create_default_context()
    context.check_hostname = False
    if version: context.maximum_version = version
    out = ssl.MemoryBIO()
    with contextlib.suppress(ssl.SSLWantReadError): context.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name).do_handshake()
    return out.read()


class ServerNames(unittest.TestCase):
    def test_the_host_is_read_once_the_message_is_whole(self):
        for version in (None, ssl.TLSVersion.TLSv1_2):
            data = hello("API.example.com", version)
            self.assertEqual(guest_network.server_name(data + b"more"), "api.example.com")
            for size in range(len(data)): self.assertIsNone(guest_network.server_name(data[:size]), size)
        # The same message in two records.
        body = data[5:]
        split = b"".join(b"\x16\x03\x01" + len(part).to_bytes(2, "big") + part for part in (body[:50], body[50:]))
        self.assertEqual(guest_network.server_name(split), "api.example.com")

    def test_no_name_and_no_tls_give_nothing(self):
        self.assertEqual(guest_network.server_name(hello(None)), "")
        self.assertEqual(guest_network.server_name(b"GET / HTTP/1.1\r\n\r\n"), "")
        whole = hello("api.example.com")
        for at in range(5, len(whole)):  # none of these may raise
            found = guest_network.server_name(whole[:at] + b"\xff" + whole[at + 1:])
            self.assertTrue(found is None or isinstance(found, str))

    def connection(self, proxy, first, port=443):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        near.settimeout(20)
        near.sendall(first)
        with contextlib.suppress(OSError): near.shutdown(socket.SHUT_WR)
        proxy.handle_tls(far, port)
        return near.recv(65536)

    def test_a_direct_connection_reaches_only_the_named_host_and_port(self):
        proxy = guest_network.PublicProxy(HOSTS)
        with patch.object(proxy, "connect", side_effect=AssertionError("connected")):
            for first, port in ((hello("evil.example.com"), 443), (hello("api.example.com"), 8443), (hello(None), 443),
                                (b"GET / HTTP/1.1\r\n\r\n", 443), (b"", 443)):
                self.assertEqual(self.connection(proxy, first, port), b"")
        self.assertEqual(proxy.refused, ["evil.example.com:443", "api.example.com:8443", "no name:443"])
        server, upstream = socket.socketpair()
        self.addCleanup(server.close)
        first = hello("api.example.com")
        server.sendall(b"its answer")
        server.shutdown(socket.SHUT_WR)
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        near.sendall(first)
        with patch.object(proxy, "connect", return_value=upstream) as connected: proxy.handle_tls(far, 443)
        connected.assert_called_once_with("api.example.com", 443)
        self.assertEqual((near.recv(100), server.recv(65536)), (b"its answer", first), "passed on whole, still encrypted")


class Redaction(unittest.TestCase):
    def test_a_secret_is_removed_however_its_output_is_split(self):
        printed = b"before\n" + SECRET + b'json: ' + json.dumps(SECRET.decode()).encode() + b"\nafter"
        for size in (1, 7, 64, len(printed)):
            with self.subTest(size=size):
                redactor = guest_network.Redactor([SECRET])
                said = b"".join(redactor.feed("stdout", printed[start:start + size]) for start in range(0, len(printed), size))
                said += redactor.rest("stdout")
                self.assertNotIn(b"NotAKey", said)
                self.assertNotIn(b"secondLine", said)
                self.assertTrue(said.startswith(b"before\n") and said.endswith(b"\nafter"), said)

    def test_a_joined_key_a_token_and_a_line_too_long_to_hold_are_cleaned(self):
        redactor = guest_network.Redactor([SECRET])
        joined = b"".join(SECRET.split(b"\n")[1:3])
        self.assertEqual(redactor.clean(joined), guest_network.HIDDEN)
        token = b"eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJtYWRlLXVwIn0.c2lnbmF0dXJlLW9m"
        self.assertEqual(redactor.clean(b"Bearer " + token), b"Bearer " + guest_network.HIDDEN)
        with patch.object(guest_network, "LINE", 20000):
            said = redactor.feed("stdout", b"x" * 19990) + redactor.feed("stdout", joined[:30]) + redactor.feed("stdout", joined[30:])
            said += redactor.rest("stdout")
        self.assertNotIn(b"NotAKey", said)
        self.assertEqual(said.count(b"x"), 19990)


class Unchanged(unittest.TestCase):
    def test_a_lanes_own_proxy_still_reaches_what_its_mac_does(self):
        self.assertIs(guest_network.PublicProxy.handle, sandbox.Proxy.handle)
        with patch.object(socket, "create_connection", return_value="there") as connected:
            self.assertEqual(sandbox.Proxy([("example.com", 443)]).connect("example.com", 443), "there")
        self.assertEqual(connected.call_args.args[0], ("example.com", 443))
