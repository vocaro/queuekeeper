"""The Git that fixtures run many times: Apple's own binary rather than its /usr/bin launcher, and with no housekeeping
of its own in repositories that last one test (vocaro/queuekeeper#588)."""
import functools
import os
from pathlib import Path
import shutil
import subprocess

import host_isolation
from host_isolation import stretched

USES = ()

APPLE_LAUNCHER = "/usr/bin/git"

# What a fixture's git reads as the account's configuration, in place of the account's own. Git otherwise starts
# `git maintenance run --auto` after each commit, fetch, merge, rebase and push it receives, which finds nothing to do in
# a repository this small. The login is host_isolation's made-up one, not one from this Mac's keychain.
CONFIG = host_isolation.ROOT / "gitconfig"
CONFIG.write_text("[maintenance]\n\tauto = false\n[receive]\n\tautogc = false\n" + host_isolation.GIT_LOGIN)

# The words of a `git add` that stores each file as it is, in one pack: compressing a copy of the toolkit, a file at a
# time, took most of the time of adding it. The objects' names are the same either way.
QUICK_ADD = ("-c", "core.bigFileThreshold=1", "-c", "core.compression=0", "add")


@functools.cache
def native_directory():
    """A folder that holds only git, a link to the binary /usr/bin/git would start, or None if Xcode cannot name one of
    the same version. The launcher looks for that binary again at each start, which takes as long as a small Git command
    (vocaro/queuekeeper#493), so this looks once in a process. The tests only read the folder."""
    try:
        found = subprocess.run(["/usr/bin/xcrun", "--find", "git"], capture_output=True, text=True, timeout=stretched(10))
        native = Path(found.stdout.strip())
        if found.returncode or not native.is_file() or native == Path(APPLE_LAUNCHER): return None
        versions = [subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=stretched(10))
                    for binary in (APPLE_LAUNCHER, str(native))]
    except (OSError, subprocess.SubprocessError): return None
    if any(item.returncode for item in versions) or not versions[0].stdout.strip() \
            or versions[0].stdout.strip() != versions[1].stdout.strip(): return None
    directory = host_isolation.ROOT / "native-git"
    directory.mkdir()
    # This is the actual executable, like the remote fixture's python3 symlink, not a stand-in.
    (directory / "git").symlink_to(native)
    return directory


def path():
    """PATH with Apple's underlying git first. A git of another kind is left alone. Only git is added: putting Xcode's
    entire bin directory on PATH would change the tests' other tools too."""
    found = os.environ["PATH"]
    directory = native_directory() if shutil.which("git") == APPLE_LAUNCHER else None
    return f"{directory}{os.pathsep}{found}" if directory else found
