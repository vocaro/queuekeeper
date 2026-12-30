"""Installers on another Mac that outlive the connection that asked for them (detached.run; vocaro/queuekeeper#739),
over a stand-in for ssh whose connections drop, are cut short or never form."""
import base64
import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module
from host_isolation import stretched
from queuekeeper import detached, detached_host, processes, remote

# Takes one word from the file `plan` for each connection: `drop` ends it once `reached` exists, and then makes
# `dropped`; `cut` passes on only the start of what it is sent; `refuse` never connects; anything else is a connection
# that lasts. The other Mac's program keeps running when its connection goes, as under sshd, with its pipes closed.
SSH = """import os, subprocess, sys, threading, time
base = os.environ["FAKE_BASE"]
path = os.path.join(base, "plan")
words = open(path).read().split()
with open(path, "w") as file: file.write(" ".join(words[1:] if len(words) > 1 else words))
how = words[0] if words else "last"
if how == "refuse":
    sys.exit(print("ssh: connect to host fake port 22: Operation timed out", file=sys.stderr) or 255)
child = subprocess.Popen(["/bin/sh", "-c", sys.argv[-1]], cwd=base, env={**os.environ, "HOME": base, "SHELL": "/bin/sh"},
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
def inward():
    if how == "cut":
        child.stdin.write(os.read(0, 40))
        child.stdin.close()
        return
    while data := os.read(0, 65536):
        child.stdin.write(data)
        child.stdin.flush()
    child.stdin.close()
def outward():
    while data := child.stdout.read1(65536): os.write(1, data)
threading.Thread(target=inward, daemon=True).start()
relay = threading.Thread(target=outward, daemon=True)
relay.start()
while relay.is_alive():
    relay.join(0.05)
    if how == "drop" and os.path.exists(os.path.join(base, "reached")):
        open(os.path.join(base, "dropped"), "w").close()
        print("Timeout, server fake not responding.", file=sys.stderr, flush=True)
        os._exit(255)
os._exit(255 if how == "cut" else child.wait())
"""

# An installer that writes half of what it installs, and the rest only once its connection has dropped.
INSTALLER = """echo before; printf half > keg; : > reached
while [ ! -e dropped ]; do sleep 0.05; done
echo after; echo answer >&3; printf ' and half' >> keg"""


class DetachedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        tools = self.base / "bin"
        tools.mkdir()
        (self.base / "ssh.py").write_text(SSH)
        host_isolation.executable(tools / "ssh", f'#!/bin/sh\nexec "{sys.executable}" "{self.base}/ssh.py" "$@"\n')
        for change in (patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}", "FAKE_BASE": str(self.base)}),
                       patch.object(remote, "moved", return_value=[]), patch.object(remote, "REATTACH_PAUSE", 0.05)):
            change.start()
            self.addCleanup(change.stop)
        self.shown = []

    def run_there(self, script, *connections, **more):
        (self.base / "plan").write_text(" ".join(connections))
        with open(os.devnull, "w") as nowhere, contextlib.redirect_stderr(nowhere):
            return detached.run("fake", ["/bin/sh", "-c", script], **{"limit": stretched(60), "lock": "tools",
                                                                    "show": self.shown.append, **more})

    def until(self, found):
        deadline = time.monotonic() + stretched(30)
        while not found():
            self.assertLess(time.monotonic(), deadline, self.shown)
            time.sleep(0.05)

    def test_an_installer_outlives_its_connection_and_its_result_is_collected(self):
        script = INSTALLER.replace(">&3", "")
        self.assertEqual(self.run_there(script, "drop", "refuse", "last"), (0, b""))
        self.assertEqual((self.base / "keg").read_text(), "half and half")
        # Each line once, though two connections read the log.
        self.assertEqual(self.shown, ["before", "after", "answer"])

    def test_input_standard_output_and_status_come_back(self):
        self.assertEqual(self.run_there("cat; echo said >&2; exit 7", data=b"given \xff", separate=True), (7, b"given \xff"))
        self.assertEqual(self.shown, ["said"])

    def test_an_installer_ends_whole_when_its_sender_does_not_come_back(self):
        # As when the session that asked for it is stopped on waking, before it reconnects.
        stopped = lambda: signal.SIGTERM if (self.base / "reached").exists() else None
        with patch.object(processes, "requested", stopped), self.assertRaises(processes.Interrupted):
            (self.base / "dropped").unlink(missing_ok=True)
            self.run_there(INSTALLER.replace(">&3", ""), "last")
        self.assertEqual((self.base / "keg").read_text(), "half")
        (self.base / "dropped").touch()
        self.until(lambda: (self.base / "keg").read_text() == "half and half")

    def test_a_request_cut_short_installs_nothing_and_says_so(self):
        with self.assertRaisesRegex(remote.Unavailable, "nothing was installed. Run it again"):
            self.run_there(": > installed", "cut", "last")
        self.assertFalse((self.base / "installed").exists())

    def test_a_request_that_arrives_after_its_sender_was_told_nothing_started_starts_nothing(self):
        def host(words, given=b""):
            return subprocess.run([detached.PYTHON, detached_host.__file__, json.dumps({"root": "setups", **words})],
                                  input=given, capture_output=True, env={**os.environ, "HOME": str(self.base)},
                                  timeout=stretched(60)).stdout
        nothing = detached_host.MARK + b"N \n"
        self.assertEqual(host({"follow": "one", "offset": 0}), nothing)
        request = json.dumps({"command": ["/usr/bin/touch", str(self.base / "installed")], "lock": "tools", "limit": 30,
                              "separate": False, "input": base64.b64encode(b"").decode()}).encode()
        self.assertEqual(host({"start": "one", "size": len(request)}, request), nothing)
        self.assertFalse((self.base / "installed").exists())
        # The control: the same request under another ID installs.
        # Its input has ended, as when the sender has gone, so it does not wait for the end.
        self.assertEqual(host({"start": "two", "size": len(request)}, request), detached_host.MARK + b"J \n")
        self.until((self.base / "setups/two/status.json").exists)
        self.assertTrue((self.base / "installed").exists())

    def test_a_second_installer_waits_for_the_first(self):
        first = threading.Thread(target=self.run_there, args=(
            "echo first >> order; : > begun; while [ ! -e go ]; do sleep 0.05; done; echo first ends >> order",))
        first.start()
        self.addCleanup(first.join)
        self.addCleanup((self.base / "go").touch)
        self.until((self.base / "begun").exists)
        said = []
        second = threading.Thread(target=self.run_there, args=("echo second >> order",), kwargs={"show": said.append})
        second.start()
        self.until(lambda: said)
        self.assertIn("another setup is running on this Mac", said[0])
        (self.base / "go").touch()
        second.join()
        self.assertEqual((self.base / "order").read_text().splitlines(), ["first", "first ends", "second"])

    def test_an_installer_past_its_limit_is_stopped(self):
        status, _ = self.run_there("echo $$ > pid; exec sleep 600", limit=1)
        self.assertEqual(status, detached_host.OVERRAN)
        self.assertIn("setup: it reached its limit of 1 s; stopping it", self.shown)
        with self.assertRaises(ProcessLookupError): os.kill(int((self.base / "pid").read_text()), 0)

    def test_an_installer_that_ended_with_no_result_is_lost_not_passed(self):
        # Its runner is killed, as by a restart.
        with self.assertRaisesRegex(remote.Lost, "ended on .* without a result"):
            self.run_there("kill -9 $PPID")

    def test_a_mac_never_reached_is_unreachable_at_once(self):
        with self.assertRaises(remote.Unreachable): self.run_there("true", "refuse")
        self.assertFalse((self.base / remote.ROOT).exists())

    def test_a_result_no_connection_brings_is_lost(self):
        with patch.object(remote, "REATTACH_GRACE", 0), self.assertRaisesRegex(remote.Lost, "how it ended is unknown"):
            self.run_there(INSTALLER.replace(">&3", ""), "drop", "refuse", limit=2)


if __name__ == "__main__":
    unittest.main()
