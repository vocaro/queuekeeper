"""The options and the operation the Mac desktop plugin adds to the core's commands (queuekeeper.plugins.add_options)."""
from queuekeeper import plugins, remote
from . import foreground_report


class Admit(plugins.Options):
    """`qk admit --foreground`: a command that takes a Mac's screen, which the plugin holds for it (lane.Foreground)."""
    command = ("admit",)

    def add(self, parser):
        parser.add_argument("--foreground", action="store_true", help="the command takes the screen, keyboard, "
            "pointer, focus or speech, as Mac VoiceOver and Mac UI tests do: on another Mac queuekeeper holds its "
            "foreground for the command, waiting while another run holds it; on this Mac the session must hold "
            "mac-foreground within the owner's window")
        parser.add_argument("--app", action="append", metavar="NAME", help="with --foreground, the app under test, "
            "as a crash-report alert names its process; repeat for each. A failed run during which queuekeeper cleared "
            "such an alert for another process, one that stood longer than one look, is unmeasured; one for NAME stays "
            "failed")
        parser.add_argument("--hold-reason", metavar="TEXT", help="with --foreground, why the command may hold "
            "the foreground for over an hour, which admission warns of otherwise; its --time-limit is also the "
            "expected release other runs judge the holder by")

    def work(self, args, work):
        if args.app and not args.foreground:
            raise ValueError("--app names the app under test of foreground work, whose crash-report alerts queuekeeper "
                             "clears: add --foreground")
        work.foreground, work.apps, work.hold_reason = args.foreground, tuple(args.app or ()), args.hold_reason

    def forwarded(self, args):
        return [*(["--foreground"] if args.foreground else []), *(word for app in args.app or () for word in ("--app", app)),
                *(["--hold-reason", args.hold_reason] if args.hold_reason else [])]


class RemoteAdmit(Admit):
    """`qk remote admit --foreground`, whose `qk admit` on the other Mac takes the same options."""
    command = ("remote", "admit")

    def add(self, parser):
        parser.add_argument("--foreground", action="store_true", help="hold another Mac's foreground for the "
            "command, as Mac VoiceOver and Mac UI tests need, waiting while another run holds it")
        parser.add_argument("--app", action="append", metavar="NAME", help="with --foreground, the app under test, as "
            "qk admit's")
        parser.add_argument("--hold-reason", metavar="TEXT", help="with --foreground, why the command may hold the "
            "foreground for over an hour, as qk admit's")


def register():
    plugins.add_options(Admit())
    plugins.add_options(RemoteAdmit())
    plugins.add_operation("remote", "foreground", "say what another Mac lacks for foreground work, Mac VoiceOver and Mac "
        "UI tests, started over SSH, each with the owner's fix, and which run holds its foreground; exit 0 when the host "
        f"is configured, {remote.MISCONFIGURED} when its settings need attention, or 2 when the lease needs attended "
        "recovery or cannot be verified", foreground_report.add_arguments, foreground_report.execute)
