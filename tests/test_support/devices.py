from datetime import datetime, timedelta, timezone


import os


from pathlib import Path


import subprocess


import sys


import tempfile


from queuekeeper_mac_desktop import reservations


import host_isolation


from host_isolation import stretched


USES = ("queuekeeper_mac_desktop",)


PHONE = "00008130-001A2C3E0C38001C"


TABLET = "00008103-000E4C1A3E90801E"


DUO = "5B0E6C51-2D3A-4F7B-9C1E-0A4B8D2F6E13"


def later(minutes=30):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def live():
    """A process that stands in for a live run: it outlives the test that ends it, however slowly the host runs it."""
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({stretched(60)})"])


def approval(**changes):
    """The owner's approval of a foreground window: given a minute ago, for the next hour."""
    return {"by": "owner", "at": later(-1), "until": later(60), **changes}


class Later(datetime):
    """Two hours from now, for a deadline or an approval that has passed."""

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(hours=2)


def scratch():
    """A test directory outside /private/tmp, which the record refuses, even when TMPDIR is there."""
    base = Path(tempfile.gettempdir())
    if reservations.restart_emptied(base):
        if sys.platform == "darwin":
            base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
        else:
            base = Path(__file__).resolve().parents[2] / ".build"
            base.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


class Devicectl:
    """devicectl as the notification shortcuts reach it: each command it is given, answered by answers in turn."""

    def __init__(self, *answers):
        self.answers, self.commands = list(answers), []

    def __call__(self, command):
        self.commands.append(command)
        return self.answers.pop(0) if self.answers else (0, "")

    def shortcuts(self):
        """The shortcut each command had Shortcuts run, with the device it named."""
        named = []
        for command in self.commands:
            named.append((command[command.index("--device") + 1], command[command.index("--payload-url") + 1],
                          command[-1]))
        return named


LOGS = Path(__file__).resolve().parents[1] / "apple/fixtures/DeviceLog"


def alive(pid):
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    return True


class Watches:
    """device_notifications.watch as a run reaches it: each watch's stop answers what it saw, in turn."""

    def __init__(self, *seen):
        self.seen, self.devices = list(seen), []

    def __call__(self, udid):
        self.devices.append(udid)
        seen = self.seen.pop(0) if self.seen else {"watched": True, "presented": 0}
        return type("Watch", (), {"stop": lambda _self: seen})()


BANNER = {"watched": True, "presented": 1, "first": "00:52:13"}


NO_TESTS = ("Test Suite 'Selected tests' passed at 2026-11-11 08:33:58.699.\n"
            "\t Executed 0 tests, with 0 failures (0 unexpected) in 0.000 (0.001) seconds\n"
            "** TEST EXECUTE SUCCEEDED **\n")


SOME_TESTS = NO_TESTS.replace("Executed 0 tests", "Executed 3 tests")


def run_printed(command):
    """What becomes of a `qk devices` command that Queuekeeper printed, run as a reader pastes it: by a shell in a
    folder that is no project, with a home whose Development/queuekeeper is this checkout, a PATH of the system's
    tools and this Python, no import path, and an empty device record of its own. A printed command runs so or not
    at all: after the plugins left the core, `python3 -m queuekeeper_apple.devices` found no such module on any
    Mac (vocaro/queuekeeper#167).

    ssh there is a stand-in for another Mac that is this one: it runs the command it is given as sshd does, by a
    shell whose PATH's first python3 is too old to start qk, as /usr/bin/python3 was on 2026-11-15, and only the
    login shell, through the home's .zprofile, finds this Python. So a command handed to ssh as it stands fails
    here as it does there."""
    with scratch() as folder:
        root = Path(folder)
        for name in ("home/Development", "new", "old", "tools", "elsewhere"): (root / name).mkdir(parents=True)
        (root / "home/Development/queuekeeper").symlink_to(Path(__file__).resolve().parents[2])
        (root / "home/.zprofile").write_text(f"export PATH={root / 'new'}:$PATH\n")
        (root / "new/python3").symlink_to(sys.executable)
        host_isolation.executable(root / "old/python3", "#!/bin/sh\necho 'python3: older than qk needs' >&2\nexit 2\n")
        host_isolation.executable(root / "tools/ssh", "#!/bin/sh\nfor last; do :; done\n"
                                  f'PATH={root / "old"}:/usr/bin:/bin SHELL=/bin/zsh exec /bin/sh -c "$last"\n')
        environment = host_isolation.reduced({reservations.OVERRIDE: str(root / "device-handoff.json")}, HOME=str(root / "home"),
                                             PATH=f"{root / 'new'}:{root / 'tools'}:/usr/bin:/bin")
        return subprocess.run(["/bin/sh", "-c", command], cwd=root / "elsewhere", env=environment,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=stretched(120))
