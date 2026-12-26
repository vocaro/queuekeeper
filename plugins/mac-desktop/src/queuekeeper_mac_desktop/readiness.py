"""Whether a Mac is ready for foreground work started over SSH: the one place that judges it, with what its owner
has to change.

It imports nothing but the standard library and Python 3.9, a Mac's system Python, runs it, because
`qk remote foreground` sends it whole to another Mac (core remote.ask's program), where no toolkit need be checked
out. The toolkit chooses it (core providers.readiness_program), never a project's plugins or configuration.

It observes the Mac (observations, settings), judges what it saw (judge), and words what stands over the screen
(alert_lines). Run with `{"foreground": {"held": BOOL}}` as its one argument, whether a run holds that Mac's
foreground, it prints report's answer as one line of JSON. It reads and changes nothing else: nothing here prompts,
activates or sends a key."""
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import subprocess
import sys
from urllib.parse import unquote, urlparse

# The setting that shows an app's "quit unexpectedly" alert, and where a foreground run that has it off
# keeps its value from before the run, relative to the home (crash_alerts.py).
CRASH_DIALOG = ("com.apple.CrashReporter", "DialogType")
CRASH_DIALOG_RECORD = "Library/Application Support/queuekeeper/crash-dialog.json"
# The processes whose windows are system alerts over a foreground run's windows: macOS's crash-report and
# other user notification alerts, and the password, keychain and permission prompts that stay the owner's.
ALERT_PROCESSES = ("UserNotificationCenter", "Problem Reporter", "CrashReporter", "SecurityAgent", "coreautha",
                   "universalAccessAuthWarn", "CoreServicesUIAgent")


def output(command):
    """What command printed, stripped, or None when it could not run or failed."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def console_user():
    """The account logged in on the Mac's own screen, or None; root while the login window shows."""
    try: return pwd.getpwuid(os.stat("/dev/console").st_uid).pw_name
    except (OSError, KeyError): return None


def accessibility_trusted():
    """Whether this process, and with it the command that started it, is trusted for accessibility."""
    try:
        services = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        services.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(services.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return False


def system_events_accessibility(path="/Library/Application Support/com.apple.TCC/TCC.db"):
    """True when System Events may post events, False when the grant is missing, None when it cannot be read.
    Read only its Accessibility entry. In particular, do not ask System Events to do anything."""
    found = output(["/usr/bin/sqlite3", "-batch", "-init", "/dev/null", "-readonly", str(path),
                    "SELECT DISTINCT auth_value FROM access WHERE service = 'kTCCServiceAccessibility' "
                    "AND client = 'com.apple.systemevents'"])
    if found == "2":
        return True
    if found in ("", "0"):
        return False
    return None


def screen_capture_allowed():
    """Whether this process, and with it the command that started it, may capture the screen, asked without a
    prompt (CGPreflightScreenCaptureAccess)."""
    try:
        graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        graphics.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(graphics.CGPreflightScreenCaptureAccess())
    except (OSError, AttributeError):
        return False


def observations():
    """What this Mac says of itself to a command started over SSH, for judge; None where a reading fails.
    VoiceOver is not among it: it may belong to a run that holds the screen, so a run reads it once it has the
    lease, and on is a valid baseline, which the foreground's state guard keeps."""
    front = output(["lsappinfo", "front"])
    return {"user": pwd.getpwuid(os.getuid()).pw_name, "consoleUser": console_user(),
            "frontApp": output(["lsappinfo", "info", "-only", "name", front]) if front else None,
            "accessibilityTrusted": accessibility_trusted(), "systemEventsAccessibility": system_events_accessibility(),
            "screenCaptureAllowed": screen_capture_allowed()}


CAPTURE_APPROVALS = "Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist"
CAPTURE_RUNNERS = "Library/Application Support/queuekeeper/foreground-runners"
# The programs a command started over SSH runs under: Remote Login's commands' own captures prompt for them.
CAPTURE_SSH_HOSTS = ("/usr/libexec/sshd-keygen-wrapper", "/usr/libexec/sshd-session", "com.apple.sshd-session")


def capture_approval_name(key):
    """An approval's key as a path where it is a file URL, else as recorded."""
    if key.startswith("file://"):
        return unquote(urlparse(key).path).rstrip("/")
    return key


def screen_capture_approvals(home=None, path=None):
    """macOS's direct screen-capture approvals that queuekeeper's runs depend on (capture_approvals.py): the stable
    runner paths' and the SSH command host's, each as {"app", "allowed", "lapses"} with ISO 8601 UTC times,
    soonest first; None when the record cannot be read, [] when it holds none of them. It reads the record and
    nothing else, and never writes it."""
    home = Path(home if home is not None else Path.home())
    try:
        entries = plistlib.loads(Path(path or home / CAPTURE_APPROVALS).read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    runners = str(home / CAPTURE_RUNNERS) + "/"
    found = []
    for key, entry in entries.items() if isinstance(entries, dict) else ():
        name = capture_approval_name(key)
        if not isinstance(entry, dict) or not (name.startswith(runners) or name in CAPTURE_SSH_HOSTS):
            continue
        times = [entry.get(field) for field in ("kScreenCaptureApprovalLastAlerted", "kScreenCapturePrivacyHintDate")]
        if not all(isinstance(value, datetime) for value in times):
            continue
        allowed, lapse = (value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
                          .isoformat(timespec="seconds") for value in times)
        found.append({"app": name, "allowed": allowed, "lapses": lapse})
    return sorted(found, key=lambda item: item["lapses"])


def crash_dialog(run=output):
    """com.apple.CrashReporter's DialogType, or None when it is unset, macOS's default, which shows an app's
    "quit unexpectedly" alert."""
    return run(["defaults", "read", *CRASH_DIALOG])


def crash_dialog_record():
    """The file a foreground run keeps DialogType's value from before it in while the run has it off, as
    crash_alerts.py writes it, which QUEUEKEEPER_CRASH_DIALOG_RECORD overrides for a test's."""
    return Path(os.environ.get("QUEUEKEEPER_CRASH_DIALOG_RECORD")
                or Path(pwd.getpwuid(os.getuid()).pw_dir) / CRASH_DIALOG_RECORD)


# Both the alert listing and the crash-report press read a window's text in the same order.
ALERT_TEXT_SCRIPT = """on joined(found)
    set out to ""
    repeat with item_ in found
        try
            set value_ to item_ as text
            if value_ is not "" and value_ is not "missing value" then
                set out to out & value_ & (ASCII character 31)
            end if
        end try
    end repeat
    return out
end joined

on alertText(window_)
    set texts to ""
    tell application "System Events"
        try
            set texts to my joined(value of static texts of window_)
        end try
        try
            set texts to texts & my joined({name of window_})
        end try
    end tell
    return texts
end alertText
"""

# Lists each window of the processes that raise system alerts as one line: the process, the window's
# x, y, width and height, its texts and its buttons, the last two separated by the unit separator.
ALERTS_SCRIPT = ALERT_TEXT_SCRIPT + """\
set out to ""
tell application "System Events"
    repeat with name_ in {%s}
        if exists process (name_ as text) then
            tell process (name_ as text)
                repeat with window_ in windows
                    set place to position of window_
                    set extent to size of window_
                    set texts to my alertText(window_)
                    set labels to ""
                    try
                        set labels to my joined(name of buttons of window_)
                    end try
                    set out to out & (name_ as text) & tab & (item 1 of place) & tab & (item 2 of place) & tab & (item 1 of extent) & tab & (item 2 of extent) & tab & texts & tab & labels & linefeed
                end repeat
            end tell
        end if
    end repeat
end tell
return out""" % ", ".join(f'"{name}"' for name in ALERT_PROCESSES)


def system_alerts(run=output):
    """The windows of the processes that raise system alerts, each as {"app", "frame": [x, y, width, height],
    "texts", "buttons"}, read through System Events, which needs accessibility; None when they cannot be read.
    It reads and changes nothing else: nothing here presses, activates or sends a key."""
    found = run(["osascript", "-e", ALERTS_SCRIPT])
    if found is None: return None
    alerts = []
    for line in found.splitlines():
        fields = line.split("\t")
        if len(fields) != 7: continue
        try: frame = [int(float(value)) for value in fields[1:5]]
        except ValueError: continue
        # A window with no extent covers nothing.
        if not frame[2] or not frame[3]: continue
        texts, labels = ([part for part in field.split("\x1f") if part and part != "missing value"]
                         for field in fields[5:7])
        alerts.append({"app": fields[0], "frame": frame, "texts": texts, "buttons": labels})
    return alerts


# On-screen windows front to back, by owner, layer and bounds alone, which needs no permission; read as
# windows does (#14).
ORDER_SCRIPT = """ObjC.import('CoreGraphics');
var list = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(
    $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements, $.kCGNullWindowID))) || [];
JSON.stringify(list.filter(function (w) { return !(w.kCGWindowAlpha === 0); }).map(function (w) {
  var b = w.kCGWindowBounds || {};
  return {app: w.kCGWindowOwnerName, layer: w.kCGWindowLayer, frame: [b.X, b.Y, b.Width, b.Height]};
}));"""


ORDER = ["osascript", "-l", "JavaScript", "-e", ORDER_SCRIPT]


def crash_dialogs(*, read_alerts=True):
    """DialogType, the record a run that has it off keeps, and the system alerts on the screen, for
    `qk remote foreground`."""
    path = crash_dialog_record()
    try: kept = json.loads(path.read_text())
    except FileNotFoundError: kept = None
    except (OSError, ValueError) as error: kept = {"error": f"{path} cannot be read: {error}"}
    alerts = system_alerts() if read_alerts else None
    return {"value": crash_dialog(), "record": kept, "alerts": alerts, "windows": alerts and output(ORDER)}


# Windows at this layer or above are the Dock's, the menu bar's and the like: the Dock's spans the whole screen
# and hides nothing. An app's window, floating or modal, sits below it.
COVERING_LAYER = 20


def windows(found):
    """The screen's windows front to back, each as {"app", "layer", "frame"}, from found, what
    ORDER printed; None when it cannot be read."""
    try: listed = json.loads(found)
    except (TypeError, ValueError): return None
    if not isinstance(listed, list): return None
    read = []
    for window in listed:
        try: read.append({"app": str(window["app"]), "layer": int(window["layer"]),
                          "frame": [int(float(value)) for value in window["frame"]]})
        except (KeyError, TypeError, ValueError): continue
    return read


def _overlap(frame, other):
    x, y = max(frame[0], other[0]), max(frame[1], other[1])
    right, bottom = min(frame[0] + frame[2], other[0] + other[2]), min(frame[1] + frame[3], other[1] + other[3])
    return (x, y, right, bottom) if right > x and bottom > y else None


def _covered_area(rectangles):
    """The area the union of rectangles, each (left, top, right, bottom), covers."""
    xs = sorted({edge for rectangle in rectangles for edge in (rectangle[0], rectangle[2])})
    ys = sorted({edge for rectangle in rectangles for edge in (rectangle[1], rectangle[3])})
    area = 0
    for left, right in zip(xs, xs[1:]):
        for top, bottom in zip(ys, ys[1:]):
            if any(r[0] <= left and right <= r[2] and r[1] <= top and bottom <= r[3] for r in rectangles):
                area += (right - left) * (bottom - top)
    return area


def placement(alert, windows):
    """Where alert sits among windows, the screen's windows front to back: {"state": "front", "partly" or
    "hidden", "coveredBy": the owners of the windows in front of it that overlap it, front first}, or None when
    the list does not show it."""
    if not windows: return None
    frame = alert["frame"]
    index = next((index for index, window in enumerate(windows)
                  if window["app"] == alert["app"] and window["frame"] == frame), None)
    if index is None: return None
    over = [(window["app"], _overlap(frame, window["frame"])) for window in windows[:index]
            if window["layer"] < COVERING_LAYER]
    over = [(app, rectangle) for app, rectangle in over if rectangle]
    if not over: return {"state": "front", "coveredBy": []}
    hidden = _covered_area([rectangle for _app, rectangle in over]) >= frame[2] * frame[3]
    return {"state": "hidden" if hidden else "partly", "coveredBy": [app for app, _rectangle in over]}


def placed(placing):
    """What placing, an alert's placement, says of where it sits, or an empty text when it is not known."""
    if not placing: return ""
    if placing["state"] == "front": return "; it is in front of every other window"
    count = len(placing["coveredBy"])
    named = f"{count} window{'s' if count != 1 else ''}: {', '.join(placing['coveredBy'])}"
    if placing["state"] == "hidden": return f"; it is fully hidden behind {named}, so it cannot be seen there"
    return f"; it is partly hidden behind {named}"


def place_alerts(alerts, found):
    """alerts, each with its placement among the screen's windows added when found, what ORDER
    printed, shows it."""
    listed = windows(found) if alerts else None
    placed_alerts = []
    for alert in alerts or []:
        where = placement(alert, listed)
        placed_alerts.append({**alert, "placement": where} if where else alert)
    return placed_alerts if alerts else alerts


def settings():
    """The desktop settings the rules read, each None when it cannot be read."""
    return {"automationMode": output(["automationmodetool"]),
            "voiceOverSkipsWelcome": output(["defaults", "read", "com.apple.VoiceOverTraining",
                                             "doNotShowSplashScreen"]),
            "dictationOffer": output(["defaults", "read", "com.apple.HIToolbox", "AppleDictationAutoEnable"])}


def judge(observed):
    """What the observed Mac, observations with settings, lacks for foreground work, a Mac
    VoiceOver session among it, run by a command started over SSH, as [problem, the owner's fix] pairs; none when
    it is ready. Each is a setting of the owner's Mac, which the owner changes, never a run."""
    found = []
    user, console = observed["user"], observed["consoleUser"]
    if console != user:
        found.append([f"{console or 'nobody'} is logged in on the screen, not {user}",
                      f"log in as {user} on the Mac's own screen; fast user switching to another account hides it"])
    if observed["frontApp"] is not None and '"loginwindow"' in observed["frontApp"]:
        found.append(["the screen is locked, or the login window is in front",
                      "unlock it, and keep it from locking again: in System Settings, Lock Screen, set the screen "
                      "saver and turning the display off to Never and requiring a password after either to Never"])
    if not observed["accessibilityTrusted"]:
        found.append(["a command started over SSH is not trusted for accessibility (AXIsProcessTrusted is false), so "
                      "it can neither send VoiceOver keys through System Events nor read speech's observer",
                      "in System Settings, Privacy & Security, Device Control and Data Access (macOS 27.2's name for "
                      "Accessibility), add /usr/libexec/sshd-keygen-wrapper, which runs Remote Login's commands, and "
                      "turn it on"])
    if observed["systemEventsAccessibility"] is False:
        found.append(["System Events lacks its own Accessibility grant to post keys",
                      "in System Settings, Privacy & Security, Device Control and Data Access (Accessibility), "
                      "turn on System Events; if it is not listed, add /System/Library/CoreServices/System Events.app"])
    elif observed["systemEventsAccessibility"] is None:
        found.append(["System Events' Accessibility grant could not be read from the system TCC database",
                      "check that the system TCC database is readable by Remote Login's commands on this Mac"])
    if not observed["screenCaptureAllowed"]:
        found.append(["a command started over SSH may not capture the screen (CGPreflightScreenCaptureAccess is "
                      "false), so a run's screenshots can fail or raise a permission prompt that takes the focus",
                      "in System Settings, Privacy & Security, Screen & System Audio Recording, add "
                      "/usr/libexec/sshd-keygen-wrapper and turn it on"])
    if "DOES NOT REQUIRE" not in (observed["automationMode"] or ""):
        found.append(["XCTest's automation mode asks for authentication, which nobody at the screen gives",
                      "run `sudo automationmodetool enable-automationmode-without-authentication` there"])
    if observed["voiceOverSkipsWelcome"] != "1":
        found.append(["VoiceOver opens its welcome dialog when it starts, which takes the VoiceOver cursor",
                      "run `defaults write com.apple.VoiceOverTraining doNotShowSplashScreen -bool true` there"])
    if observed["dictationOffer"] != "0":
        found.append(["after a few VoiceOver commands, each of which presses Control, macOS offers to enable "
                      "Dictation, and the prompt takes the VoiceOver cursor",
                      "run `defaults write com.apple.HIToolbox AppleDictationAutoEnable -int 0` there"])
    return found


def local_network_prompt(dialogs):
    """Whether the Local Network consent prompt is over the screen, without guessing the requester."""
    return any(alert.get("app") == "UserNotificationCenter"
               and {"allow", "don't allow"} <= {button.casefold().replace("’", "'") for button in alert["buttons"]}
               and any(re.search(r"\blocal networks?\b", words, re.IGNORECASE) for words in alert["texts"])
               for alert in dialogs.get("alerts") or ())


def alert_lines(found, held):
    """What `qk remote foreground` says of this Mac's crash-report dialogs and system alerts, found as crash_dialogs
    gives them: a DialogType left off with no run holding the foreground (held), and every alert over the screen
    (crash_alerts.py)."""
    lines = []
    kept = found.get("record")
    if kept is not None and not held:
        before = kept.get("before") if "error" not in kept else None
        lines.append(f"- a foreground run that no longer runs left crash-report dialogs off; the next queuekeeper command "
                     f"there puts back com.apple.CrashReporter DialogType {before or 'unset'}"
                     if "error" not in kept else f"- {kept['error']}")
    elif found.get("value") == "none" and not held:
        lines.append("- crash-report dialogs are off with no run going (com.apple.CrashReporter DialogType none), "
                     "and no run left a value to put back: the owner keeps them on between runs, with "
                     "`defaults delete com.apple.CrashReporter DialogType` there")
    alerts = found.get("alerts")
    if alerts is None:
        lines.append("- its system alerts cannot be read (System Events needs accessibility)")
    for alert in place_alerts(alerts, found.get("windows")) or []:
        x, y, width, height = alert["frame"]
        lines.append(f"- a system alert is over the screen: {alert['app']}'s window at x {x}, y {y}, "
                     f"{width}×{height}: {next(iter(alert['texts']), 'no text')!r}"
                     f"{placed(alert.get('placement'))}; a foreground run dismisses a "
                     "crash report itself and stops, unmeasured, on any other")
    return lines


def problems():
    """judge what this Mac shows now."""
    return judge({**observations(), **settings()})


def report(held):
    """What `qk remote foreground` says of this Mac's screen while held, whether a run holds its foreground:
    problems as judge gives them; the lines about alerts; blocked, a prompt that keeps foreground work out though
    the settings are right, or None; and the direct screen-capture approvals."""
    seen = observations()
    # System Events is asked for the alerts only once its grant is confirmed: asking without it can prompt.
    dialogs = crash_dialogs(read_alerts=seen["systemEventsAccessibility"] is True)
    return {"problems": judge({**seen, **settings()}), "alertLines": alert_lines(dialogs, held),
            "blocked": "A Local Network consent prompt blocks foreground work" if local_network_prompt(dialogs) else None,
            "captureApprovals": screen_capture_approvals()}


if __name__ == "__main__":
    print(json.dumps(report(json.loads(sys.argv[1])["foreground"]["held"])))
