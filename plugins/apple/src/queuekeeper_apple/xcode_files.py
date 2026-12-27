"""What the core asks about a path or a program of Xcode's or a project's, which it knows nothing of."""
import re

# An Xcode where every Mac of the farm has one.
SHARED = re.compile(r"/Applications/Xcode[^/]*\.app(/|$)")
# A program inside an Xcode, by where its command line starts, other than xcodebuild itself: the
# DTServiceHub that xcodebuild starts for a test run, or the ibtoold a build starts. DTServiceHub can outlive
# xcodebuild by minutes, ignoring SIGTERM.
PROGRAM = re.compile(r"[^\s'\"]*/Xcode[^/\s'\"]*\.app/Contents/(?!Developer/usr/bin/xcodebuild(?:\s|$))\S")
# The files whose change can alter everything a release lane checks, by name: a pinned dependency's resolved version, an
# app's Info.plist and its entitlements.
DUE_AT_ONCE = re.compile(r"(?:.*/)?(?:Package\.resolved|Info\.plist|[^/]*\.entitlements)")


def shared(path):
    """Whether path is in an Xcode that the other Macs have too (plugins.SHARED_PATHS)."""
    return bool(SHARED.match(path))


def helper(command):
    """"Xcode" when command is one of its own programs, else None (plugins.ADOPTED_HELPERS)."""
    return "Xcode" if PROGRAM.match(command) else None


def release_due(path):
    """Whether a change to path makes every release lane due at once (plugins.RELEASE_DUE_AT_ONCE)."""
    return bool(DUE_AT_ONCE.fullmatch(path))


def register(plugins):
    """Tell the core what the project's other Macs share, need and leave behind."""
    from . import stale_packages
    for hooks, hook in ((plugins.SHARED_PATHS, shared), (plugins.ADOPTED_HELPERS, helper),
                        (plugins.SETUP_FORMULAE, "xcodegen"), (plugins.CHECKOUT_MOVED, stale_packages.forget),
                        (plugins.RELEASE_DUE_AT_ONCE, release_due)):
        if hook not in hooks: hooks.append(hook)
