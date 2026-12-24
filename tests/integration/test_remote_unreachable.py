"""RemoteUnreachableTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). A Mac that is away,
denied or misconfigured, and where the work runs then."""
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import lane_results, offload_host, remote
from queuekeeper import plugins
import host_isolation
from test_support import apple_host, farm as farm_fixture
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteUnreachableTests(RemoteCase):
    """A Mac that is away, denied or misconfigured, and where the work runs then."""

    def offline(self):
        """Each way another Mac cannot be reached, as a function that brings it about in an ExitStack,
        with what queuekeeper says of it."""
        def unresolved(stack):
            # RFC 6761: an .invalid name never resolves.
            stack.enter_context(patch.dict(os.environ, {"FAKE_HOSTNAME": "fake.invalid"}))

        def silent(stack):
            # A port nothing listens on refuses at once, as another Mac without sshd running does.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
                closed.bind(("127.0.0.1", 0))
                port = closed.getsockname()[1]
            stack.enter_context(patch.dict(os.environ, {"FAKE_PORT": str(port)}))

        def ssh(stack):
            # The check's connection answered, but ssh itself could not resolve the name.
            stack.enter_context(patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}))

        return [("unresolved", unresolved, "fake cannot be reached: ssh: Could not resolve hostname fake.invalid"),
                ("silent", silent, "fake cannot be reached: nothing answered on port"),
                ("ssh", ssh, "fake cannot be reached: ssh: Could not resolve hostname fake")]

    def test_a_farm_mac_that_cannot_be_reached_runs_the_lane_here_and_its_receipt_says_why(self):
        local = self.project / ".build/queuekeeper/gate"
        for name, take_offline, said in self.offline():
            with self.subTest(name), contextlib.ExitStack() as stack:
                shutil.rmtree(local, ignore_errors=True)
                take_offline(stack)
                started = time.monotonic()
                status, output, error = self.run_here("gate")
                self.assertEqual(status, 0, output + error)
                # One line says why, and the check took seconds, not ConnectTimeout for each address.
                lines = [line for line in error.splitlines() if line.startswith("queuekeeper: running gate on this Mac: ")]
                self.assertEqual(len(lines), 1, error)
                self.assertIn(said, lines[0])
                self.assertNotIn("not run", error)
                # Stretched by load: that each address has REACH_TIMEOUT, not ConnectTimeout, is proven exactly in
                # test_the_check_before_a_dispatch_tells_an_offline_farm_mac_from_a_misconfigured_one.
                self.assertLess(time.monotonic() - started, stretched(60))
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())
                receipt = json.loads((local / "source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertIn(said, receipt["hereBecause"])
                # Nothing was sent.
                self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # The negative control: reached, it goes there.
        self.assertEqual(self.run_here("gate")[0], 0)
        self.assertTrue((self.home / remote.ROOT / "checkouts").exists())

    LOST = remote.NoLocalNetwork("fake cannot be reached: 10.0.0.89: No route to host; macOS holds itself responsible "
                                 "for this process (PID 7), a Python with no app of its own", remote.LOST_FIX)

    AWAY = remote.Unreachable("fake cannot be reached: 10.0.0.89: No route to host", "wake it")

    def test_a_queue_gate_that_lost_the_local_network_runs_nothing_on_either_mac(self):
        """historical issue 300: the lane of a gate whose worker lost access since its last round."""
        with patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), patch.object(remote, "reachable", side_effect=self.LOST):
            status, output, error = self.run_here("gate")
            self.assertNotIn(remote.QUEUE_GATE, os.environ)
        self.assertEqual(status, remote.LOST_ACCESS, output + error)
        self.assertIn("queuekeeper: gate not run, here or there: " + self.LOST.problem, error)
        self.assertNotIn("running gate on this Mac", error)
        for place in (".build/queuekeeper/gate", ".build/queuekeeper/remote/gate"):
            self.assertFalse((self.project / place).exists(), place)
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())

    def test_a_lost_local_network_or_an_away_farm_mac_otherwise_keeps_the_fallback(self):
        """The negative controls of historical issue 300: a queue gate whose other Mac is only away, and a session's
        own qk run, which has its session's access and so is not stopped by what its reach check says."""
        local = self.project / ".build/queuekeeper/gate"
        for name, environment, reason in (("away in a gate", {remote.QUEUE_GATE: "1"}, self.AWAY),
                                          ("lost, in no gate", {}, self.LOST), ("away, in no gate", {}, self.AWAY)):
            with self.subTest(name), patch.dict(os.environ, environment), \
                    patch.object(remote, "reachable", side_effect=reason):
                shutil.rmtree(local, ignore_errors=True)
                status, output, error = self.run_here("gate")
                self.assertEqual(status, 0, output + error)
                self.assertIn("queuekeeper: running gate on this Mac: " + reason.problem, error)
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())
                self.assertEqual(json.loads((local / "source.json").read_text())["hereBecause"], reason.problem)

    def test_a_lane_that_stays_here_in_a_queue_gate_does_not_pass_the_gate_on(self):
        """What a lane run here starts is no queue worker's own qk run, and keeps its fallback."""
        with patch.dict(os.environ, {remote.QUEUE_GATE: "1"}):
            status, output, error = self.run_here("own")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn(remote.QUEUE_GATE, os.environ)

    def test_a_farm_mac_that_goes_offline_after_the_check_runs_the_lane_here_while_nothing_was_sent(self):
        # ssh fails at the connection that prepares another Mac, before anything is sent.
        with patch.object(remote, "reachable"), patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: running gate on this Mac: fake cannot be reached: ssh: Could not resolve hostname fake", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper/gate/run.log").read_text())

    def test_a_run_whose_connection_is_lost_after_it_was_sent_is_unmeasured_and_never_runs_here(self):
        marker = self.checkout(0) / ".build/slow.pid"
        lane = runner = None
        try:
            with self.dropping(marker, FAKE_NO_RECONNECT="1"), patch.object(remote, "detached_seconds", return_value=1), \
                    patch.object(remote, "REATTACH_PAUSE", 0.1), patch.object(remote, "REATTACH_GRACE", 1):
                status, output, error = self.run_here("slow")
            lane = int(marker.read_text())
            runner = self.runner()
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn("queuekeeper: No result from fake (ssh exited 255: Timeout, server fake not responding.)", error)
            self.assertIn("The run is unmeasured", error)
            self.assertNotIn("running slow on this Mac", error)
            self.assertFalse((self.project / ".build/queuekeeper/slow").exists())
            # Nobody attends it, so another Mac stopped the run at its bound.
            self.all_ended(lane, runner)
        finally:
            for pid in (lane, runner):
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)

    @without_toolkit
    def test_the_check_before_a_dispatch_tells_an_offline_farm_mac_from_a_misconfigured_one(self):
        reached = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                   "addresses": [{"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}]}
        silent = {**reached, "addresses": [{"address": "fe80::1%en0", "seconds": 3.0, "outcome": "no answer in 3 s"},
                                           {"address": "192.0.2.7", "seconds": 0.001, "outcome": "Connection refused"}]}
        done = lambda status, said="": subprocess.CompletedProcess([], status, "", said)
        cases = [
            ({**reached, "addresses": None, "unresolved": "[Errno 8] nodename nor servname provided"}, None,
             remote.Unreachable, "Could not resolve hostname fake.local: [Errno 8]"),
            (silent, None, remote.Unreachable, "nothing answered on port 22 of fake.local (fe80::1%en0: no answer in 3 s; "
                                               "192.0.2.7: Connection refused)"),
            (reached, done(255, "ssh: connect to host fake.local port 22: Operation timed out\n"), remote.Unreachable,
             "Operation timed out"),
            (reached, subprocess.TimeoutExpired(["ssh"], remote.REACH_SECONDS), remote.Unreachable,
             f"`ssh fake true` did not finish in {remote.REACH_SECONDS}s"),
            (reached, done(255, "someone@fake.local: Permission denied (publickey).\n"), remote.Misconfigured,
             "ssh reached fake but could not log in: someone@fake.local: Permission denied"),
            (reached, done(255, "Host key verification failed.\n"), remote.Misconfigured, "could not log in"),
            (reached, done(1, "zsh: no such file or directory: /opt/homebrew/bin/brew\n"), remote.Misconfigured,
             "fake's login shell could not run `true` (exit 1)"),
            # A host reached through a proxy is checked by ssh alone.
            ({"hostname": "fake.local", "port": 22, "addressFamily": "any", "unchecked": "through a proxy"}, done(0),
             None, None),
            (reached, done(0), None, None)]
        for found, checked, kind, said in cases:
            with self.subTest(found=found, checked=checked), \
                    patch.object(remote, "connection", return_value=found) as measured, \
                    patch.object(remote, "ssh", side_effect=[checked]) as ssh:
                if kind is None:
                    remote.reachable("fake")
                else:
                    with self.assertRaises(kind) as raised:
                        remote.reachable("fake")
                    self.assertIn(said, str(raised.exception))
                    # A misconfiguration is never taken for an offline Mac, nor the reverse.
                    self.assertEqual(isinstance(raised.exception, remote.Misconfigured), kind is remote.Misconfigured)
            # Each address has REACH_TIMEOUT, and ssh REACH_SECONDS, not ConnectTimeout for each address.
            self.assertEqual(measured.call_args.args, ("fake", remote.REACH_TIMEOUT))
            if ssh.called: self.assertEqual(ssh.call_args.kwargs["timeout"], remote.REACH_SECONDS)
        # After the work was sent, only a line that says ssh never connected is an offline Mac.
        self.assertIsInstance(remote.ssh_failure("fake", "Timeout, server fake not responding.", sent=True),
                              remote.Misconfigured)
        self.assertIsInstance(remote.ssh_failure("fake", "Timeout, server fake not responding."), remote.Unreachable)
        self.assertIsInstance(remote.ssh_failure("fake", "ssh: connect to host fake port 22: No route to host",
                                                 sent=True), remote.Unreachable)

    @without_toolkit
    def test_a_process_denied_the_local_network_says_so_not_that_the_farm_mac_is_away(self):
        """historical issue 282: a worker whose session ended got No route to host from another Mac that others
        reached; its check says its own process lost Local Network access, and searches for no rename."""
        refused = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                   "addresses": [{"address": "10.0.0.89", "seconds": 0.001, "outcome": "No route to host"}]}
        lost = "macOS holds itself responsible for this process (PID 7), a Python with no app of its own"
        for said, kind in ((lost, remote.NoLocalNetwork), (None, remote.Unreachable)):
            with self.subTest(lost=said), patch.object(remote, "connection", return_value=refused), \
                    patch.object(remote, "local_network_lost", return_value=said), \
                    patch.object(remote, "rediscover", return_value=None) as searched:
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                self.assertIs(type(raised.exception), kind)
                self.assertIn("10.0.0.89: No route to host", raised.exception.problem)
                self.assertEqual(lost in raised.exception.problem, said is not None)
                self.assertEqual(searched.called, said is None)
        # A refused login is a configuration problem whatever the process's access.
        with patch.object(remote, "connection", return_value={**refused, "addresses": [
                    {"address": "10.0.0.89", "seconds": 0.001, "outcome": "connected"}]}), \
                patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "x: Permission denied (publickey).\n")), \
                patch.object(remote, "local_network_lost", return_value=lost) as asked:
            with self.assertRaises(remote.Misconfigured): remote.reachable("fake")
            asked.assert_not_called()

    @without_toolkit
    def test_a_farm_mac_reached_over_a_vpn_is_not_called_a_privacy_denial_when_it_is_away(self):
        """#660: TN3179 counts neither a VPN's interface nor what a router forwards as the local network, so macOS's
        denial has no part in reaching such a Mac, and one that is away is only away. A VPN that is down leaves its
        address to the default route. A Mac on this network, or one whose route cannot be read, is judged as before."""
        refused = {"hostname": "192.0.2.10", "port": 22, "addressFamily": "any",
                   "addresses": [{"address": "192.0.2.10", "seconds": 0.001, "outcome": "No route to host"}]}
        lost = "macOS holds itself responsible for this process (PID 7), a Python with no app of its own"
        for way, kind in ((farm_fixture.VPN, remote.Unreachable), (farm_fixture.ROUTER, remote.Unreachable),
                          (farm_fixture.DIRECT, remote.NoLocalNetwork), (None, remote.NoLocalNetwork)):
            with self.subTest(way=way), farm_fixture.routes({"fake": way}), \
                    patch.object(remote, "connection", return_value=refused), \
                    patch.object(remote, "local_network_lost", return_value=lost), \
                    patch.object(remote, "rediscover", return_value=None):
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                self.assertIs(type(raised.exception), kind)
                self.assertEqual(lost in raised.exception.problem, kind is remote.NoLocalNetwork)

    @without_toolkit
    def test_how_a_farm_mac_is_reached_is_read_from_every_address_ssh_would_use(self):
        """#660: only a route that was read, for each address, says that a Mac is not on the local network."""
        tap = ("", "tap0", "UP,HOST,DONE", "UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST")
        loopback = ("", "lo0", "UP,HOST,DONE,LOCAL", "UP,LOOPBACK,RUNNING,MULTICAST")
        for way, expected in ((farm_fixture.VPN, True), (farm_fixture.ROUTER, True), (farm_fixture.DIRECT, False),
                              (tap, False), (loopback, False), (None, False)):
            with self.subTest(way=way), farm_fixture.routes({"fake": way}):
                self.assertIs(remote.off_local_network("fake"), expected)
        for settings in ({"proxyjump": "other"}, {"proxycommand": "nc %h %p"}, {"bindinterface": "en0"},
                         {"bindaddress": "192.0.2.2"}):
            with self.subTest(settings=settings), farm_fixture.routes({"fake": farm_fixture.VPN}, **settings):
                self.assertFalse(remote.off_local_network("fake"))
        with patch.object(remote, "ssh_settings", return_value={}):
            self.assertFalse(remote.off_local_network("fake"))
        with patch.object(remote, "ssh_settings", return_value={"hostname": "fake.invalid"}):
            self.assertFalse(remote.off_local_network("fake"))
        # A name with one address on this network is on it, whatever the others are reached through.
        both = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 22)) for address in ("192.0.2.10", "192.0.2.11")]
        ways = {"vpn": farm_fixture.VPN, "direct": farm_fixture.DIRECT}
        with farm_fixture.routes(ways), patch.object(remote.socket, "getaddrinfo", return_value=both):
            self.assertFalse(remote.off_local_network("vpn"))
        # An IPv6 address is asked of the IPv6 table.
        asked = []
        def said(command, **options):
            asked.append(command)
            return subprocess.CompletedProcess(command, 1, "", "")
        with patch.object(remote.subprocess, "run", said):
            self.assertFalse(remote.beyond_local_network(socket.AF_INET6, "2001:db8::1"))
        self.assertEqual(asked, [["/sbin/route", "-n", "get", "-inet6", "2001:db8::1"]])

    @without_toolkit
    def test_local_network_loss_is_read_from_the_process_macos_holds_responsible(self):
        python = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
        claude = "/Users/someone/Library/Application Support/Claude/claude-code/2.1.317/x/claude.app/Contents/MacOS/claude"
        cases = [((41, python), "macOS holds itself responsible for this process (PID 41)"),
                 ((40, "/opt/homebrew/bin/python3.14"), "macOS holds PID 40, /opt/homebrew/bin/python3.14, responsible"),
                 ((40, "/usr/bin/python3"), "macOS holds PID 40, /usr/bin/python3, responsible"),
                 ((40, claude), None), ((40, "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"), None),
                 ((40, "/usr/local/bin/pythonista-helper"), None), ((40, ""), None), (None, None)]
        for found, said in cases:
            with self.subTest(found=found), patch.object(remote, "responsible_for", return_value=found):
                lost = remote.local_network_lost(41)
                if said is None: self.assertIsNone(lost)
                else: self.assertIn(said, lost)

    @without_toolkit
    def test_a_recorded_answer_stands_in_for_macos_in_every_queuekeeper_a_test_starts(self):
        """vocaro/queuekeeper#220: the suite's own process is kept from asking macOS (host_isolation), and so is each
        queuekeeper it starts, by remote.RESPONSIBLE. Run by a queue worker a Python is held responsible for, a lane
        a test offered to a Mac that is not there read that it had lost the local network, and the test failed."""
        self.assertEqual(os.environ[remote.RESPONSIBLE], "unsaid")
        self.assertIn(remote.RESPONSIBLE, host_isolation.ISOLATION)
        python = "/opt/homebrew/bin/python3.14"
        asked = "import json, os; from queuekeeper import remote; " \
                "print(json.dumps([remote.responsible_for(os.getpid()), remote.local_network_lost()]))"
        def child(recorded):
            ran = subprocess.run([sys.executable, "-c", asked], capture_output=True, text=True, timeout=stretched(60),
                                 env={**os.environ, "PYTHONPATH": host_isolation.pythonpath(), remote.RESPONSIBLE: recorded})
            self.assertEqual(ran.returncode, 0, ran.stderr)
            return json.loads(ran.stdout)
        # As the suite sets it, and as any text that names no process: macOS does not say, so nothing is lost.
        for unsaid in ("unsaid", "", "0 /usr/bin/python3", "-4 x"):
            self.assertEqual(child(unsaid), [None, None], unsaid)
        # A recorded process is the answer, and a Python among them reads as the local network lost.
        found, lost = child(f"41 {python}")
        self.assertEqual(found, [41, python])
        self.assertIn(f"macOS holds PID 41, {python}, responsible for this process", lost)
        self.assertEqual(child("41 /Applications/Claude.app/Contents/MacOS/Claude"),
                         [[41, "/Applications/Claude.app/Contents/MacOS/Claude"], None])
        # In this process the call itself answers so, once host_isolation's stand-in is out of the way.
        with patch.object(remote, "responsible_for", host_isolation.ASKED_OF_MACOS):
            self.assertIsNone(remote.responsible_for(os.getpid()))
            with patch.dict(os.environ, {remote.RESPONSIBLE: f"7 {python}"}):
                self.assertEqual(remote.responsible_for(os.getpid()), (7, python))

    @without_toolkit
    @unittest.skipUnless(sys.platform == "darwin", "macOS's responsibility")
    def test_macos_names_a_live_process_and_its_executable_as_responsible(self):
        """Against the real call: this process's responsible process is alive and has an executable, and a child
        started detached, as Queue.start starts a worker, has the same one while this process's app runs."""
        found = host_isolation.RESPONSIBLE_FOR(os.getpid())
        self.assertIsNotNone(found)
        held, path = found
        # Alive, though it may be another user's, such as sshd's on another Mac, which a signal may not reach
        # (historical issue 296).
        try: os.kill(held, 0)
        except PermissionError: pass
        self.assertTrue(Path(path).is_file(), path)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try: self.assertEqual(host_isolation.RESPONSIBLE_FOR(child.pid)[0], held if held != os.getpid() else child.pid)
        finally:
            child.kill()
            child.wait()

    def misconfigurations(self):
        """Each configuration problem of another Mac's that stops a lane, as a function that
        brings it about in an ExitStack, with what queuekeeper says of it."""
        def login(stack):
            stack.enter_context(patch.dict(os.environ, {"FAKE_DENIED": "1"}))

        def xcode(stack):
            # Another Mac has another toolchain than a plugin asks it to match.
            stack.enter_context(patch.object(plugins, "DISPATCH_MATCH", [lambda location: self.toolchain_match()]))

        def toolkit(stack):
            # Another Mac's login shell has no python3 to run the toolkit.
            python = self.tools / "python3"
            target = os.readlink(python)
            python.unlink()
            python.write_text('#!/bin/sh\necho "zsh:1: command not found: python3" >&2\nexit 127\n')
            host_isolation.executable(python)
            stack.callback(lambda: (python.unlink(), python.symlink_to(target)))

        def provisioning(stack):
            # Another Mac lacks what provisioning needs, and this Mac, which provisions before a lane here too
            # (vocaro/queuekeeper#19), has it.
            settings = json.loads((self.project / "queuekeeper.json").read_text())
            settings["lanes"]["provision"]["command"] = [
                sys.executable, "-c", f"import os; raise SystemExit(4 if os.environ.get({remote.DISPATCHER!r}) else 0)"]
            (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
            commit_all(self.project)

        return [("login", login, ["ssh reached fake but could not log in: someone@fake: Permission denied",
                                  "authorized_keys, until `ssh fake true` succeeds"]),
                ("xcode", xcode,["fake refused it: the Xcode at", "not the dispatcher's Xcode 99.0 Build version 99A1",
                                  "install this Mac's Xcode at that path on another Mac"]),
                ("toolkit", toolkit, ["fake could not run the toolkit", "command not found: python3",
                                      "qk remote setup"]),
                ("provisioning", provisioning, ["fake could not provision its checkout: the provision lane exited 4",
                                                "what provisioning needs"])]

    def host_program(self, name, text):
        """A host program in a file of its own, as ask sends one: offload_host.py's stand-in, or a plugin's."""
        path = Path(self.temp.name) / "programs" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return str(path)

    def asked(self, name, text):
        """The problem and fix remote.ask raises of a host program that reads text, sent to the other Mac as
        offload_host.py, the program of a question that names none, or as a plugin's own."""
        path = self.host_program(name, text)
        own = name == "offload_host.py"
        with patch.object(offload_host, "__file__", path) if own else contextlib.nullcontext():
            with self.assertRaises(remote.Misconfigured) as raised:
                remote.ask("fake", {}, program=None if own else path)
        return raised.exception.problem, raised.exception.fix

    @without_toolkit
    def test_a_host_program_that_fails_on_another_mac_is_named_with_its_last_line(self):
        crash = "import sys\nprint('a first line', file=sys.stderr)\nraise RuntimeError('the census broke')\n"
        for name in ("offload_host.py", "readiness.py"):
            for text, problem in [
                    (crash, f"{name} crashed on fake (exit 1): RuntimeError: the census broke"),
                    ("print('half an answer')\nraise SystemExit(3)\n", f"{name} crashed on fake (exit 3): half an answer"),
                    ("raise SystemExit(4)\n", f"{name} crashed on fake (exit 4): no output"),
                    ("print('not JSON')\n", f"{name} gave no answer on fake (exit 0): not JSON")]:
                with self.subTest(name, problem=problem):
                    said, fix = self.asked(name, text)
                    self.assertEqual(said, problem)
                    self.assertNotIn("python", fix.lower())
            # The positive control: the same program, answering, is heard past what it says on standard error.
            with self.subTest(name, problem="answers"):
                path = self.host_program(name, "import sys\nprint('noise', file=sys.stderr)\nprint('{\"ran\": 1}')\n")
                self.assertEqual(remote.ask("fake", {}, program=path), {"ran": 1})

    @without_toolkit
    def test_a_connection_lost_after_a_host_program_started_does_not_give_the_start_as_the_reason(self):
        # ssh exits 255 when the connection drops, here with nothing said after the program started.
        said, _ = self.asked("offload_host.py", "raise SystemExit(255)\n")
        self.assertEqual(said, "fake cannot be reached: ssh exited 255")

    @without_toolkit
    def test_a_mac_with_no_python_for_a_host_program_is_told_to_give_its_login_shell_one(self):
        python = self.tools / "python3"
        python.unlink()
        python.write_text('#!/bin/sh\necho "zsh:1: command not found: python3" >&2\nexit 127\n')
        host_isolation.executable(python)
        for name in ("offload_host.py", "readiness.py"):
            with self.subTest(name):
                said, fix = self.asked(name, "print('{}')\n")
                self.assertEqual(said, "fake could not run the toolkit (exit 127): zsh:1: command not found: python3")
                self.assertIn("give fake's login shell a python3", fix)

    # A lane and an `qk admit` command, each sent as a dispatch.
    DISPATCHES = {"check": ("remote", "run", "check"), "admit": ("remote", "admit", "--", "echo", "from the command")}

    def failing_dispatch(self, statement):
        """offload_host.py with statement first in its main, as a dispatch then sends it: it starts, and ends
        before its first frame."""
        source = Path(offload_host.__file__).read_text()
        self.assertEqual(source.count("\ndef main(plan):\n"), 1)
        text = source.replace("\ndef main(plan):\n", f"\ndef main(plan):\n    {statement}\n")
        return patch.object(offload_host, "__file__", self.host_program("offload_host.py", text))

    def noisy_login(self):
        """Give the other Mac a login shell that says something first, the last of it with no newline."""
        (self.tools / "login-shell").write_text(
            '#!/bin/sh\n[ "$1" = -l ] && shift\nprintf "welcome to fake\\nlast login: never" >&2\nexec /bin/sh "$@"\n')

    def test_a_dispatch_whose_host_program_fails_before_it_starts_names_the_program(self):
        for noisy in (False, True):
            if noisy: self.noisy_login()
            for name, words in self.DISPATCHES.items():
                with self.subTest(name, noisy=noisy), self.failing_dispatch("raise RuntimeError('the plan broke')"):
                    status, output, error = self.qk(*words)
                    self.assertEqual(status, 2, output + error)
                    self.assertIn("offload_host.py crashed on fake (exit 1): RuntimeError: the plan broke", error)
                    self.assertNotIn("could not run the toolkit", error)
                    self.assertNotIn("a python3", error)
                    self.assertNotIn(remote.HOST_STARTED, output + error)

    def test_a_connection_lost_after_a_dispatched_program_started_is_still_reported_as_lost(self):
        for name, words in self.DISPATCHES.items():
            with self.subTest(name), self.failing_dispatch("raise SystemExit(255)"):
                status, output, error = self.qk(*words)
                self.assertNotEqual(status, 0, output + error)
                self.assertIn("fake cannot be reached: ssh exited 255", error)
                self.assertNotIn("crashed", error)
                self.assertNotIn(remote.HOST_STARTED, output + error)

    def test_a_dispatch_to_a_mac_with_no_python_is_told_to_give_its_login_shell_one(self):
        python = self.tools / "python3"
        python.unlink()
        python.write_text('#!/bin/sh\necho "zsh:1: command not found: python3" >&2\nexit 127\n')
        host_isolation.executable(python)
        for name, words in self.DISPATCHES.items():
            with self.subTest(name):
                status, output, error = self.qk(*words)
                self.assertEqual(status, 2, output + error)
                self.assertIn("fake could not run the toolkit (exit 127): zsh:1: command not found: python3", error)
                self.assertIn("give fake's login shell a python3", error)

    def test_a_dispatch_that_works_neither_prints_nor_keeps_that_its_program_started(self):
        for noisy in (False, True):
            if noisy: self.noisy_login()
            for name, words in self.DISPATCHES.items():
                with self.subTest(name, noisy=noisy):
                    status, output, error = self.qk(*words)
                    self.assertEqual(status, 0, output + error)
                    results = self.project / ".build/queuekeeper/remote" / name
                    kept = [(results / log).read_text() for log in ("run.log", "output.log")]
                    for text in (output, error, *kept):
                        self.assertNotIn(remote.HOST_STARTED, text)
                    self.assertIn("from the command" if name == "admit" else "Ran 2 tests", "".join(kept))
                    self.assertEqual("last login: never" in kept[1], noisy)

    def test_a_misconfigured_farm_mac_stops_the_lane_until_here_runs_it_on_this_mac(self):
        local = self.project / ".build/queuekeeper/gate"
        for name, misconfigure, said in self.misconfigurations():
            with self.subTest(name), contextlib.ExitStack() as stack:
                shutil.rmtree(local, ignore_errors=True)
                misconfigure(stack)
                status, output, error = self.run_here("gate")
                # A configuration problem waits for the owner's decision: nothing runs here.
                self.assertFalse(local.exists(), f"{name} ran the lane here:\n{error}")
                self.assertEqual(status, remote.MISCONFIGURED, output + error)
                for text in ["queuekeeper: gate not run: ", *said, "queuekeeper: to fix it, ", "the owner's decision",
                             "`qk run --here gate`"]:
                    self.assertIn(text, error)
                self.assertNotIn("running gate on this Mac", error)
                status, output, error = self.run_here("--here", "gate")
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())

    def test_uncommitted_work_runs_here_when_the_farm_mac_cannot_be_reached_and_stops_for_a_misconfigured_one(self):
        self.work_in_progress()
        before = self.session()
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("running gate on this Mac: fake cannot be reached", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper/gate/run.log").read_text())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("ssh reached fake but could not log in", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertEqual(self.session(), before)


if __name__ == "__main__":
    unittest.main()
