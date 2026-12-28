"""A build that reports the Metal Toolchain missing is the Mac's fault, not the commits'.

Xcode ships the Metal Toolchain as a separate download, and a Mac can be without it after an Xcode update. Every
.metal file then fails with "error: error: cannot execute tool 'metal' due to missing Metal Toolchain; use: xcodebuild
-downloadComponent MetalToolchain". On 2026-12-25 that sent back an apple-engineering entry with no Swift in it, from a
gate on a Mac without the component (vocaro/queuekeeper#682).

The build wrappers (stale_modules.main) read the message in a failed build's output and record it in the lane's results
as FAULT; the lane then ends unmeasured, not failed (host_fault, queuekeeper.plugins.HOST_FAULTS). Nothing is installed
and the build is not run again. The message does not prove that the component is missing: `xcrun metal` once gave it on
a Mac that had the component, where `xcrun --no-cache metal` worked (vocaro/apple-engineering#56).

Only a line that is the tool's own error counts, and none in a run that started a test: one command builds before it
tests, so a build that got as far as a test had its compiler, and the words are a test's.

Standard library only: it starts with every build a lane runs.
"""
import re

from . import stale_toolchain

# The words of the error, which the wrappers watch the build's output for.
WORDS = "due to missing Metal Toolchain"
MISSING = re.compile(r"^(?:error: )+(cannot execute tool '[^']+' due to missing Metal Toolchain)\b", re.M)
# A line that shows a test started: XCTest's, xcodebuild's and Swift Testing's.
STARTED = re.compile(rb"^Test (?:Suite|[Cc]ase) '|^Testing started|^\S+ Test run started")
NOTICE = "queuekeeper: MISSING TOOLCHAIN"
FAULT = "missing-toolchain-fault.txt"
ISSUE = "vocaro/queuekeeper#682"


def error(text):
    """The first error in text, a failed build's output, that says the Metal Toolchain is missing, or None."""
    found = MISSING.search(text)
    return found.group(1) if found else None


def fault(tool, said):
    """Why a build of tool that failed with the error said is its Mac's fault, and what to do."""
    return (f"{tool} failed with \"{said}\", which is its Mac's fault, not the commits'. Run `xcrun --no-cache metal "
            "--version` on that Mac. If it fails, install the component with `xcodebuild -downloadComponent "
            "MetalToolchain`, which Queuekeeper does not do. If it works, the component is there, and xcrun's lookup "
            f"cache may be stale ({ISSUE})")


def record_fault(words, results=None):
    """Keep words in the lane's results, where host_fault finds them once the lane has failed."""
    stale_toolchain.record_fault(words, results, FAULT)


def host_fault(results):
    """Why the lane whose results folder is results failed for want of its Mac's Metal Toolchain, or None
    (queuekeeper.plugins.HOST_FAULTS): the last fault a build wrapper recorded there in this run."""
    words = stale_toolchain.recorded(results, FAULT)
    if words is None: return None
    from queuekeeper.plugins import HOST_MISSING_TOOL, HostFault
    return HostFault(words, HOST_MISSING_TOOL)
