"""What the Mac desktop plugin does around a lane's run and an admitted command's: another Mac's foreground it
holds, and the crash-report alerts and notifications it clears. The core's lane runner calls these through
queuekeeper.plugins.FOREGROUND."""
import contextlib
import os
import subprocess
import sys

from queuekeeper import plugins, lane_results, resources
from queuekeeper.resources import BUSY
from . import capture_approvals, crash_alerts, finder_windows, foreground, keychain, notification_center, reservations


def this_mac():
    from queuekeeper import cli  # cli loads the plugin
    return cli.this_mac()


class Foreground(plugins.Foreground):
    @contextlib.contextmanager
    def waiting_display_awake(self):
        # Do not request user activity or wake the display; manual locking still works.
        # -w also releases the assertion if this process ends without cleanup.
        try:
            assertion = subprocess.Popen(["caffeinate", "-d", "-w", str(os.getpid())],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
        except OSError:
            yield
            return
        try:
            yield
        finally:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                if assertion.poll() is None: assertion.terminate()
                try: assertion.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    assertion.kill()
                    assertion.wait(timeout=5)

    def foreground_mac(self):
        return foreground.farm_mac()

    def require_foreground(self):
        reservations.require_foreground(os.environ.get(reservations.OWNER))

    def window_wait(self, name, label, *, fallback=None):
        """The wait the session's mac-foreground window bounds, as a device lane's is (vocaro/queuekeeper#362): its
        measured time, else fallback, and the cleanup a run keeps must fit before the reservation's expected release."""
        window = reservations.foreground_window(os.environ.get(reservations.OWNER))
        if window is None: return None
        measured = resources.measured_seconds(label) if label is not None else None
        return reservations.window_wait(name, window, measured, budget=fallback if measured is None else None)

    def foreground_held(self, stack, name, label, timeout, expected=None, again=None, why=None, acquire=None):
        """None once another Mac's foreground is held for the work label names, entered in stack; or BUSY, after
        saying so, when the wait for it ran out, as admission's does. Nothing ran, and the
        TimeoutError raised, an OSError, would be queuekeeper's own error, exit 2, which the merge queue counts as a
        failure. Only entering is caught: a release that fails once the work has run does not make the work not run.
        A wait that gives up on a holder whose expected release falls after its deadline names again, the command
        to run after that release (vocaro/queuekeeper#95). A hold expected over foreground.MAX_HOLD seconds, with no
        why, warns first (vocaro/queuekeeper#498)."""
        warning = foreground.long_hold(expected, why)
        if warning: print(warning, file=sys.stderr, flush=True)
        options = {"expected": foreground.EXPECTED if expected is None else expected, "again": again,
                   "acquire": acquire}
        try:
            stack.enter_context(foreground.slot(label, timeout=timeout, **options))
        except TimeoutError as error:
            print(f"queuekeeper: {name} not run on {this_mac()}: {error}", file=sys.stderr)
            return BUSY
        return None

    def foreground_admitted(self, expected=None):
        foreground.admitted(foreground.EXPECTED if expected is None else expected)

    def overrun_sentence(self, due):
        """What a holder past its expected release, due, has run over, or None."""
        late = foreground.overrun(due)
        return None if late is None else f"it has run {foreground.duration(late)} past its expected release"

    def guarded_alerts(self, stack, purpose, receipt, apps=()):
        """Foreground work's crash_alerts.Run, with crash-report dialogs off and the screen's crash-report alerts
        cleared until the stack closes; or UNMEASURED, with nothing run, when an alert queuekeeper cannot clear is
        over the screen (crash_alerts.py). apps names the app under test, as a crash-report alert names its process."""
        try:
            # A workstation's attended run has no foreground.slot, so install its creator service here.
            if not os.environ.get(finder_windows.ENDPOINT) and os.environ.get(finder_windows.SWITCH) != "off":
                stack.enter_context(finder_windows.guarded(os.environ.get(reservations.OWNER),
                                    record=reservations.Record(),
                                    said=lambda line: print(line, file=sys.stderr, flush=True)))
            return stack.enter_context(crash_alerts.guarded(purpose, receipt=receipt, apps=apps))
        except crash_alerts.Blocked as error:
            print(f"queuekeeper: unmeasured: {error}; nothing ran", file=sys.stderr)
            receipt["outcome"] = "unmeasured"
            return lane_results.UNMEASURED

    def cleared_notifications(self, receipt):
        """None once no Notification Center window is over another Mac's screen, queuekeeper having closed the
        notifications of any that was, under the foreground the run holds; or UNMEASURED, with nothing run, naming
        a window it could not clear (notification_center.py). The receipt says what was found and closed, never
        what a notification said."""
        try:
            receipt["notificationCenter"] = notification_center.dismiss()
            return None
        except (notification_center.Blocked, reservations.Refused) as error:
            print(f"queuekeeper: unmeasured: {error}; nothing ran",
                  file=sys.stderr)
            receipt["notificationCenter"] = {"left": str(error)}
            receipt["outcome"] = "unmeasured"
            return lane_results.UNMEASURED

    def capture_lines(self, found):
        return capture_approvals.report(found)

    def capture_runner_problem(self, found, runner):
        return capture_approvals.runner_problem(found, runner)


def notifications_arguments(parser):
    parser.add_argument("--dismiss", action="store_true", help="close the windows' notifications; needs that "
                        "Mac's mac-foreground lease, named by QUEUEKEEPER_DEVICE_OWNER")


def register():
    """Put the plugin's lane hooks and commands in the core."""
    plugins.provide("FOREGROUND", Foreground())
    if finder_windows.guarded not in foreground.GUARDS: foreground.GUARDS.append(finder_windows.guarded)
    # A foreground run whose command died left crash-report dialogs off; the next command puts them back.
    if crash_alerts.recover not in plugins.RECOVER: plugins.RECOVER.append(crash_alerts.recover)
    # A run sent to another Mac unlocks its login keychain there, for its own session, before its command.
    if keychain.unlock_run not in plugins.PREPARE_LANE: plugins.PREPARE_LANE.append(keychain.unlock_run)
    # The device record's command line, for its foreground; the mobile plugin, loaded after this one, replaces
    # it with one that adds its devices' actions.
    plugins.COMMANDS["devices"] = (
        "read or change this Mac's device record, which reserves its foreground: qk devices "
        "status|show|reserve|update|release|check|recover; -h for the rest",
        lambda arguments, project: reservations.main(arguments))
    plugins.PARSED_COMMANDS.update({
        "keychain": ("before the owner unlocks a keychain, say which Mac's keychain the work needs and print commands "
                     "that run only there (recover); keep another Mac's login keychain unlocked for every qk "
                     "remote run (keep-unlocked); where the automation runs, check the keychain, the signing identity "
                     "and signing with it, without a prompt (check)",
                     keychain.add_arguments, lambda root, args, config: keychain.execute(args), False),
    })
    plugins.HOST_READS["notifications"] = (
        "list the Notification Center windows over this Mac's screen, exiting 0 when none is and 3 when one is; with "
        "--dismiss, on another Mac under the foreground lease the caller holds, close their notifications and "
        "confirm each window gone, as a foreground run does before it starts (exit 0, 3 naming a window left, 1 "
        "without a lease)", notifications_arguments,
        lambda args: notification_center.main(["check" if args.dismiss else "list"]))
