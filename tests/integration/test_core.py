"""Executable entry points. The repository-rules preflight selects integration.test_core.EntryPointTests."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import host_isolation


def script_modes(root):
    """{path: whether Git holds it as executable, or would once added} of each file in bin/ and scripts/ that starts
    with a shebang."""
    def listed(*options):
        return filter(None, subprocess.run(["git", "ls-files", "-z", *options, "--", "bin", "scripts"], cwd=root,
                                           capture_output=True, text=True, check=True).stdout.split("\0"))
    # A checkout on another Mac takes its modes from the index, not this working tree. A script just written is not in
    # the index yet, and `git add` would take its mode from here (vocaro/queuekeeper#737).
    modes = {path: entry.startswith("100755 ") for entry, path in (line.split("\t", 1) for line in listed("--stage"))}
    modes |= {path: os.access(root / path, os.X_OK) for path in listed("--others", "--exclude-standard")}
    # A tracked script may be deleted from the working tree.
    return {path: mode for path, mode in modes.items()
            if (root / path).is_file() and (root / path).read_bytes().startswith(b"#!")}


class EntryPointTests(unittest.TestCase):
    def test_every_script_with_a_shebang_is_executable(self):
        modes = script_modes(Path(__file__).resolve().parents[2])
        self.assertTrue(modes)
        self.assertEqual([path for path, executable in modes.items() if not executable], [])

    def test_a_script_not_in_git_yet_is_read_and_an_ignored_or_deleted_one_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("tracked", "deleted", "new", "new-executable", "ignored"):
                (root / "scripts" / name).write_text("#!/bin/sh\n")
            (root / "scripts/data").write_text("no shebang\n")
            host_isolation.executable(root / "scripts/new-executable")
            (root / ".gitignore").write_text("ignored\n")
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run(["git", "-C", directory, "add", "scripts/tracked", "scripts/deleted"], check=True)
            (root / "scripts/deleted").unlink()
            host_isolation.executable(root / "scripts/tracked")   # the index's mode counts, not this one
            self.assertEqual(script_modes(root), {"scripts/tracked": False, "scripts/new": False,
                                                  "scripts/new-executable": True})
