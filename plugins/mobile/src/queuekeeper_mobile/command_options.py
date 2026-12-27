"""The options the mobile plugin adds to the core's commands (queuekeeper.plugins.add_options): a series of a platform's
tests, and the physical devices a run on another Mac uses, whose reservations go with it (leases.py)."""
import re
import subprocess

from queuekeeper import plugins, remote
from . import devices

# Seconds Git has to say what an object is.
GIT_SECONDS = 10


def commit_arguments(declarations):
    """Verify --git-commit REPOSITORY=SHA locally, before dispatch. Only commits qualify; no repository
    path or exemption needs to reach another Mac, whose admitted command keeps the original argv."""
    commits = set()
    for declaration in declarations:
        repository, separator, commit = declaration.rpartition("=")
        if not separator or not repository or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise ValueError("--git-commit needs REPOSITORY=SHA with a full 40-digit commit hash")
        try:
            result = subprocess.run(["git", "--no-replace-objects", "-C", repository, "cat-file", "-t", commit],
                                    env=remote.environment(),
                                    capture_output=True, text=True, timeout=GIT_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(f"--git-commit could not verify {commit} in {repository}: {error}") from error
        if result.returncode or result.stdout.strip() != "commit":
            raise ValueError(f"--git-commit {commit} is not a commit in {repository}")
        commits.add(commit.upper())
    return commits


class Series(plugins.Options):
    """`qk run LANE --repeat N`: a series of a lane whose command is a platform's test runner, which takes the same words."""
    command = ("run",)

    def add(self, parser):
        parser.add_argument("--repeat", type=int, metavar="N", help="run a lane of a platform's test runner, such as qk "
            "apple simulator-tests, N times on one build, each run on a simulator or emulator taken afresh, and report each run's "
            "outcome, test counts and one-minute load. Its receipt is not a pass of the whole lane")

    def lane_arguments(self, args):
        if args.repeat is None: return []
        if args.repeat < 1: raise ValueError("--repeat needs at least 1 run: a series of none shows nothing")
        return ["--repeat", str(args.repeat)]


class RemoteRun(plugins.Options):
    """`qk remote run --device`: the reservations here that the run carries to the other Mac."""
    command = ("remote", "run")

    def add(self, parser):
        parser.add_argument("--device", action="append", metavar="KEY", help="a physical device the run uses, "
            "reserved in this Mac's device record and held, with no run active, by the session (repeatable); the "
            "dispatch records the run in its entry and stops it before the reservation ends")
        parser.add_argument("--device-owner", metavar="SESSION", help="the session holding --device (default: "
            f"{devices.OWNER}, else the agent session)")

    def work(self, args, work):
        work.devices, work.device_owner = tuple(args.device or ()), args.device_owner


class RemoteAdmit(RemoteRun):
    """`qk remote admit --device`, whose command's words can also name a commit that looks like a device."""
    command = ("remote", "admit")

    def add(self, parser):
        super().add(parser)
        parser.add_argument("--git-commit", action="append", metavar="REPOSITORY=SHA", help="verify a full "
            "foreign commit hash in a local repository, so its exact positional argument names no hardware device "
            "(repeatable); device options and known device identifiers still require reservations")

    def work(self, args, work):
        super().work(args, work)
        work.commits = frozenset(commit_arguments(args.git_commit or ()))


def register():
    plugins.add_options(Series())
    plugins.add_options(RemoteRun())
    plugins.add_options(RemoteAdmit())
