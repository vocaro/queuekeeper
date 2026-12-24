"""A clean, committed copy of the Queuekeeper under test, for tests that package it as an isolated run's toolkit.

An isolated run refuses a toolkit checkout with uncommitted changes. A test that offered it this checkout would
fail whenever someone runs the tests before committing (vocaro/queuekeeper#670)."""
import contextlib
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from queuekeeper import cli, config, isolated_execution

USES = ()


def commit(root):
    """Commit everything in root, a plain folder or a repository, through the Git the packaging itself uses."""
    isolated_execution.git(root, "init", "--quiet", "--template=", "--initial-branch=main")
    isolated_execution.git(root, "add", "--all", "--force")
    isolated_execution.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet",
                           "--message=fixture")


@contextlib.contextmanager
def snapshot():
    """Use a commit of this checkout's files as they are now as the toolkit, and yield its folder.

    It holds uncommitted edits and new files too, so the code under test is what the guest runs, not HEAD's. The
    checkout is only read. It takes a copy of every file, so enter it once for a class."""
    source = config.TOOLKIT_ROOT
    names = isolated_execution.git(source, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    with tempfile.TemporaryDirectory(prefix="queuekeeper-toolkit-") as folder:
        root = Path(folder).resolve() / "toolkit"
        root.mkdir()
        for name in map(os.fsdecode, filter(None, names.split(b"\0"))):
            if not os.path.lexists(source / name): continue   # deleted, and the deletion not committed
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, root / name, follow_symlinks=False)
        commit(root)
        # The sender packages cli's toolkit, and the receiver compares it with config's.
        with patch.object(cli, "TOOLKIT_ROOT", root), patch.object(config, "TOOLKIT_ROOT", root):
            yield root
