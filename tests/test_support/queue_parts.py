"""Helpers that the merge queue's test modules share."""
import contextlib
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import merge_queue as mq
import host_isolation

USES = ()



def BOTH_HERE(mac, hosts, waits):
    """mq.apart for a fixture with no other Mac: the second gate of a pair runs on this Mac beside the first, with no
    placement option, so that a test sees both run."""
    return (), None, "on this Mac, as the fixture has no other"


# What each check saw, a line a run, and it fails while the file its first argument names is in the tree.
CHECK = """import pathlib, subprocess, sys
seen = subprocess.run(["git", "diff", "--name-only", sys.argv[3], "HEAD"], capture_output=True, text=True).stdout.split()
with open(sys.argv[2], "a") as log: log.write(" ".join(seen) + "\\n")
sys.exit(1 if pathlib.Path(sys.argv[1]).exists() else 0)
"""


def installed_qk_refuses(test):
    """Put first on PATH, for test, an installed qk that fails, so that a lane's bare qk that ran it, not the selected
    toolkit's bin/qk, fails the test rather than passing by the owner's own installed qk."""
    folder = Path(test.enterContext(tempfile.TemporaryDirectory())) / "bin"
    folder.mkdir()
    host_isolation.executable(folder / "qk", "#!/bin/sh\necho 'the installed qk ran' >&2\nexit 97\n")
    test.enterContext(patch.dict(os.environ, {"PATH": os.pathsep.join([str(folder), os.environ.get("PATH", "")])}))


LAUNCHER_APP = "/Applications/Queue Launcher.app"


def launcher_process(pid, queue, toolkit):
    """A signed queue launcher as its LaunchAgent runs it (Queue.launcher_plist): the launcher's executable with the
    worker's command from toolkit as its arguments, at the queue's main checkout, as ps and lsof show it."""
    return mq.disk.Process(pid=pid, command=mq.LAUNCHER_PROGRAM, cwd=str(queue.main_checkout),
                           args=" ".join([f"{LAUNCHER_APP}/Contents/MacOS/{mq.LAUNCHER_PROGRAM}",
                                          *queue.command(toolkit, if_waiting=True)]))


@contextlib.contextmanager
def under_launcher(processes, verified=True):
    """The host's census is processes and a launcher app verifies as signed when verified; yields the apps checked."""
    checked = []
    def signed(app):
        checked.append(app)
        return verified
    with patch.object(mq.disk, "census", return_value=processes), patch.object(mq, "signed_launcher", signed):
        yield checked


# What git prints when GitHub answered and refused, which holds at once.
REFUSED = {
    "https authentication": "remote: Invalid username or token.\nfatal: Authentication failed for "
                            "'https://github.com/x/y.git/'",
    "https forbidden": "fatal: unable to access 'https://github.com/x/y.git/': The requested URL returned error: 403",
    "https no prompt": "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    "ssh key": "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "ssh host key": "Host key verification failed.\nfatal: Could not read from remote repository.",
    "missing": "ERROR: Repository not found.\nfatal: Could not read from remote repository.",
    "rejected": " ! [remote rejected] HEAD -> main (protected branch hook declined)\nerror: failed to push some refs",
    "not git": "fatal: 'origin' does not appear to be a git repository",
    # A local path with no repository: git adds the line a dropped SSH connection ends with.
    "no repository": "fatal: '/x/gone.git' does not appear to be a git repository\nfatal: Could not read from remote "
                     "repository.\n\nPlease make sure you have the correct access rights\nand the repository exists.",
}


# A host reading that keeps a gate waiting: the CPU over its limit.
BUSY_CPU = ("cpu", "the CPU is 95% busy, at or above HEAVY_BUSY_LIMIT=75%")
