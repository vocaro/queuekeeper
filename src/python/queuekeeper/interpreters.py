"""Which Python a lane's work ran under, for its receipt, its summary and the merge queue's flaky verdict.

Two supported versions can be installed beside each other, and which one a lane gets depends on who started it: a test
that failed under one and passed alone under the other was recorded as flaky (vocaro/queuekeeper#700). Only what is
known is said: `qk unittest` knows what it runs its tests on, its own or its --python's, and a lane whose command Queuekeeper starts with its own Python
(config.launched) runs under that one. A lane whose command finds an interpreter of its own is left out.
"""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

# Within a lane's results/, the file each `qk unittest` run of the lane writes, one for each process, as a lane's script
# can run several.
FOLDER, NAMES = "unittest", "python-*.json"
# What begins the line qk unittest prints right before its summary, by which a log alone names the Python, wherever it
# ran: not `queuekeeper unittest: `, which only its summary and its refusals begin (run_progress.PREFIX).
SAID = "python: "
LOGGED = re.compile("^" + re.escape(SAID) + r"(\S+)[^\n]*\n(?=queuekeeper unittest: \d+ tests \()", re.M)


# The oldest Python that --python takes: every option of qk unittest works on it. --record-map needs sys.monitoring, which
# came with it, and the merge queue reads the test ids as unittest prints them since 3.11.
OLDEST = (3, 12)
# Prints an interpreter's version, in words that any Python can run.
ASK = "import sys; sys.stdout.write(sys.version.split()[0])"
# Seconds an interpreter may take to say its version: chosen, not measured, for a loaded Mac.
ASK_LIMIT = 120


def said(version):
    """version, as OLDEST is, as people write it."""
    return ".".join(map(str, version))


def own():
    """The Python that runs this process: {"path", "version"}."""
    return {"path": sys.executable or None, "version": sys.version.split()[0]}


def chosen(name):
    """The Python that name, qk unittest's --python, means, as own gives it: the path name, from the working directory,
    or a command on the PATH. The path is not resolved, as a virtual environment's python is a link by which it finds its
    packages. ValueError says why there is none, or why the tests cannot run on it."""
    path = os.path.abspath(os.path.expanduser(name)) if os.sep in name else shutil.which(name)
    if path is None: raise ValueError("no such command on the PATH")
    if not os.path.exists(path): raise ValueError(f"no interpreter at {path}")
    try: asked = subprocess.run([path, "-c", ASK], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                errors="replace", timeout=ASK_LIMIT)
    except (OSError, subprocess.SubprocessError) as error: raise ValueError(f"it did not say its version: {error}") from error
    version = re.fullmatch(r"(\d+)\.(\d+)\S*", asked.stdout)
    if asked.returncode or version is None:
        raise ValueError(f"it did not say its version (exit {asked.returncode}), so it is no working Python")
    if (int(version[1]), int(version[2])) < OLDEST:
        raise ValueError(f"it is Python {asked.stdout}, and qk unittest needs {said(OLDEST)} or later")
    return {"path": path, "version": asked.stdout}


def words(python):
    """python, as own gives it, for a person to read: `3.15.2 (PATH)`, a home folder in PATH as ~, as a log's lines
    can be quoted where others read them."""
    path = python.get("path")
    return python["version"] + (f" ({re.sub(r'^/Users/(?!Shared/)[^/]+(?=/)', '~', path)})" if path else "")


def keep(results, python):
    """Leave python, the one a qk unittest run's tests run on, in results, a lane's results folder. Nothing here fails the
    run."""
    folder = Path(results) / FOLDER
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"python-{os.getpid()}.json").write_text(json.dumps(python) + "\n")


def valid(found):
    """The entries of found, a receipt's `pythons`, that name a version; none for an older receipt without it."""
    return [python for python in found if isinstance(python, dict) and isinstance(python.get("version"), str)
            and isinstance(python.get("path"), (str, type(None)))] if isinstance(found, list) else []


def of_lane(results, command):
    """Each Python known to have run the work of a lane, once: those its `qk unittest` runs left in results, else this
    one when command, as it was started, runs a qk with it. Empty when neither says."""
    found = []
    for path in sorted((Path(results) / FOLDER).glob(NAMES)) if results is not None else ():
        with contextlib.suppress(OSError, ValueError): found += valid([json.loads(path.read_text())])
    if not found and any(word == sys.executable and Path(after).name == "qk"
                         for word, after in zip(command, command[1:])): found = [own()]
    return [python for number, python in enumerate(found) if python not in found[:number]]


def line(receipt):
    """The summary's line for the Pythons a lane's receipt names, or for a group's those of its lanes, each with the
    lanes that ran under it; None when it names none, as an older receipt does."""
    members = receipt.get("lanes")
    if isinstance(members, dict):
        ran = {}
        for name, member in members.items():
            for python in valid(member.get("pythons") if isinstance(member, dict) else None):
                ran.setdefault(words(python), []).append(name)
        said = [f"{python} for {', '.join(names)}" for python, names in ran.items()]
    else: said = [words(python) for python in valid(receipt.get("pythons"))]
    return f"  Python: {'; '.join(said)}" if said else None


def logged(log):
    """The version of the Python that the last qk unittest summary in the file log ran under, or None when the log
    cannot be read or does not say, as one of an older Queuekeeper or another runner."""
    try: text = Path(log).read_text(errors="replace")
    except (OSError, TypeError): return None
    summaries = list(re.finditer(r"^queuekeeper unittest: \d+ tests \(", text, re.M))
    return next((said[1] for said in LOGGED.finditer(text) if summaries and said.end() == summaries[-1].start()), None)


def differing(failed, passed):
    """{"pythons": {"failed", "passed"}} for a flaky test's record, the versions its runs with the logs failed and passed
    ran under, when it passed under none that it failed under: such runs do not show that it is flaky. {} when one
    version did both, or when a log does not say its version."""
    versions = [{logged(path) for path in paths} for paths in (failed, passed)]
    if not all(versions) or None in versions[0] | versions[1] or versions[0] & versions[1]: return {}
    return {"pythons": {"failed": sorted(versions[0]), "passed": sorted(versions[1])}}


def differed(flake):
    """What a flaky test's record says of the versions, for the verdict: `it failed only under Python X and passed only
    under Y`, or None when they did not differ. It names versions only, never a path, as it is published."""
    pythons = flake.get("pythons")
    if not pythons: return None
    return (f"it failed only under Python {' and '.join(pythons['failed'])} and passed only under "
            f"{' and '.join(pythons['passed'])}")
