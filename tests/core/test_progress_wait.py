from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import processes, progress_wait


class WaitTests(unittest.TestCase):
    def test_pipe_endpoints_and_groups_name_only_identity_checked_outside_processes(self):
        rows = {10: (1, 10, "root"), 11: (10, 10, "child"), 12: (1, 10, "orphan"),
                13: (1, 13, "pipe holder"), 14: (1, 14, "unrelated")}
        listing = ("p10\ncroot\nf3\ntPIPE\nD0xabc\nn->0xdef\n"
                   "p11\ncchild\nf4\ntPIPE\nD0x111\nn->0x222\n"
                   "p12\nccat\nf0\ntPIPE\nD0x333\nn->0x444\n"
                   "p13\nccat\nf1\ntPIPE\nD0xdef\nn->0xabc\n"
                   "p14\ncunrelated\nf0\ntREG\nD0xabc\n")
        for reuse in (False, True):
            after = {**rows, **({13: (1, 13, "reused")} if reuse else {})}
            with patch.object(processes, "snapshot", side_effect=[rows, after]), \
                    patch.object(progress_wait.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, listing)):
                detail = progress_wait.waiting_on({10: "root", 11: "child"}, 10)
            self.assertIn("PID 12 (cat, parent 1", detail)
            self.assertIn("in lane process group 10", detail)
            self.assertEqual("PID 13" in detail, not reuse)
            if not reuse: self.assertIn("holding a lane pipe", detail)
            self.assertNotIn("PID 11", detail)
            self.assertNotIn("PID 14", detail)

    def test_missing_pipe_evidence_keeps_group_evidence_but_a_reused_root_is_unknown(self):
        rows = {10: (1, 10, "root"), 12: (1, 10, "orphan")}
        with patch.object(processes, "snapshot", return_value=rows), \
                patch.object(progress_wait.subprocess, "run", side_effect=subprocess.TimeoutExpired("lsof", 2)):
            detail = progress_wait.waiting_on({10: "root"}, 10)
        self.assertIn("PID 12", detail)
        self.assertIn("pipe listing unavailable", detail)
        with patch.object(processes, "snapshot", return_value=rows):
            self.assertEqual(progress_wait.waiting_on({10: "old root"}, 10),
                             "unknown (command identity unavailable)")

    def test_real_orphan_holding_a_pipe_is_named(self):
        # The middle process exits before the handshake, so cat is outside the parent's tree.
        # cat shares the root's group; stopping that group in cleanup cannot touch the test.
        script = '''import os, pathlib, subprocess, sys
here = pathlib.Path(sys.argv[1])
r, w = os.pipe()
ir, iw = os.pipe()
spawn = "import pathlib, subprocess, sys; child = subprocess.Popen(['/bin/cat'], stdin=int(sys.argv[2]), stdout=int(sys.argv[3])); pathlib.Path(sys.argv[1]).write_text(str(child.pid))"
middle = subprocess.Popen([sys.executable, '-c', spawn, str(here / 'cat'), str(ir), str(w)], pass_fds=(ir, w))
middle.wait()
os.close(w)
(here / 'ready').touch()
os.read(r, 1)
'''
        with tempfile.TemporaryDirectory() as folder:
            root = subprocess.Popen([sys.executable, "-c", script, folder], start_new_session=True,
                                    stderr=subprocess.DEVNULL)
            self.addCleanup(processes.stop, root)
            deadline = time.monotonic() + stretched(30)
            while not (Path(folder) / "ready").exists():
                self.assertIsNone(root.poll())
                self.assertLess(time.monotonic(), deadline, "orphan handshake stopped making progress")
                time.sleep(.02)
            cat = int((Path(folder) / "cat").read_text())
            born = processes.snapshot()[root.pid][2]
            detail = progress_wait.waiting_on({root.pid: born}, root.pid)
            self.assertIn(f"PID {cat} (cat, parent 1", detail)
            self.assertIn("holding a lane pipe", detail)

