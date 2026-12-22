"""Whether a Mac is ready for foreground work started over SSH: the one place that judges it, with what its owner
has to change.

It imports nothing but the standard library and Python 3.9, a Mac's system Python, runs it, because
`qk remote foreground` sends it whole to another Mac (core remote.ask's program), where no toolkit need be checked
out. The toolkit chooses it (core providers.readiness_program), never a project's plugins or configuration.

The core host program observes what any Mac can say of itself (offload_host.foreground_observations); this file
reads the desktop's own settings beside them and judges both. Run with `{"observations": ...}` as its one argument,
it prints `{"problems": [[problem, fix], ...]}` as one line of JSON. It reads and changes nothing else: nothing here
prompts, activates or sends a key."""
import json
import subprocess
import sys


def output(command):
    """What command printed, stripped, or None when it could not run or failed."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def settings():
    """The desktop settings the rules read, each None when it cannot be read."""
    return {"automationMode": output(["automationmodetool"]),
            "voiceOverSkipsWelcome": output(["defaults", "read", "com.apple.VoiceOverTraining",
                                             "doNotShowSplashScreen"]),
            "dictationOffer": output(["defaults", "read", "com.apple.HIToolbox", "AppleDictationAutoEnable"])}


def judge(observed):
    """What the observed Mac, offload_host.foreground_observations with settings, lacks for foreground work, a Mac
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


def problems(observations):
    """judge what core observed of this Mac (observations) with its desktop settings, read now."""
    return judge({**observations, **settings()})


if __name__ == "__main__":
    print(json.dumps({"problems": problems(json.loads(sys.argv[1])["observations"])}))
