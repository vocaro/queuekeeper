"""Live creator-observer checks; run only through `qk remote admit --foreground`.

Keeps pre-existing Finder windows as controls. Creates temporary test folders and windows,
never prints titles, and closes only this script's own creation results.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/python"))
from queuekeeper import checkout
checkout.activate()
from queuekeeper_mac_desktop import finder_windows, reservations

owner = os.environ.get(reservations.OWNER)
record = reservations.Record()
reservations.require_foreground(owner, record)


def script(body, *args):
    program = 'on run argv\n tell application "Finder"\n' + body + '\n end tell\nend run'
    return subprocess.check_output(["osascript", "-e", program, *map(str, args)], text=True, timeout=20).strip()


def ids():
    value = script("return id of every Finder window")
    return set(map(int, value.split(", "))) if value else set()


def close(number):
    reservations.require_foreground(owner, record)
    script("close Finder window id (item 1 of argv as integer)", number)


@contextlib.contextmanager
def control_window(directory):
    """An unrelated window owned by a different resident observer, not by the session under test."""
    control = finder_windows.Session(owner, record)
    try:
        created = control.open(directory)
        number = control.windows[created["token"]]["number"]
        yield number
        assert number in ids(), "the unrelated control window was closed"
    finally:
        try:
            results = control.settle()
            assert all(item["result"] == "closed and verified" for item in results), results
        finally: control.stop()


before = ids()
print(json.dumps({"host": os.uname().nodename, "baselineWindows": len(before)}), flush=True)
with tempfile.TemporaryDirectory(prefix="qk-finder-smoke-") as directory, control_window(directory) as control:
    baseline = before | {control}
    print("Created one unrelated control window under a separate observer", flush=True)
    session = finder_windows.Session(owner, record)
    own = set()
    try:
        original = session.open(directory)
        old = session.windows[original["token"]]
        own.add(old["number"])
        close(old["number"])
        own.remove(old["number"])
        session.backend.pump(.5)
        replacement = int(script('set w to make new Finder window to (POSIX file (item 1 of argv))\n'
                                 'return id of w', directory))
        own.add(replacement)
        session.backend.pump(.5)
        retired = session.close(original["token"])
        assert retired == "already closed" or retired.startswith("retired;"), retired
        assert replacement in ids(), "old token closed a replacement"
        assert baseline <= ids(), "a baseline window disappeared"
        print("PASS destroyed token leaves replacement and baseline windows", flush=True)

        created = session.open(directory)
        item = session.windows[created["token"]]
        own.add(item["number"])
        assert session.close(created["token"]) == "closed and verified"
        own.remove(item["number"])
        assert replacement in ids() and baseline <= ids()
        print("PASS created window closed with destruction verified; controls remain", flush=True)

        lost = session.open(directory)
        item = session.windows[lost["token"]]
        own.add(item["number"])
        session.backend.invalidate_source(session.backend.source)
        results = session.settle()
        result = next(w for w in results if w["token"] == lost["token"])
        assert "event source was lost" in result["result"], result
        assert item["number"] in ids() and replacement in ids() and baseline <= ids()
        print("PASS observer loss leaves live windows and reports why", flush=True)
    finally:
        # These are creation results not yet closed by this script. Never replay an already closed ID.
        for number in own:
            if number in ids(): close(number)
        session.stop()

    driver_before = ids()
    try:
        with finder_windows.guarded(owner, record=record, said=lambda line: print(line, flush=True)):
            root = Path(__file__).resolve().parents[1]
            window = json.loads(subprocess.check_output(
                [sys.executable, "scripts/qk", "devices", "finder-window", directory], cwd=root,
                env={**os.environ, "QUEUEKEEPER_ROOT": str(root)}, text=True, timeout=60))
            assert window["token"].startswith("finder:")
            assert len(ids() - driver_before) == 1
            raise ValueError("test driver failed")
    except ValueError as error:
        assert str(error) == "test driver failed"
    assert ids() == driver_before, "driver exception left its created window"
    results = record.entry(reservations.FOREGROUND).get("finderWindows", [])
    assert any(row["token"] == window["token"] and row["result"] == "closed and verified"
               for row in results), results
    print("PASS cleanup result persisted on the held foreground lease", flush=True)
    print("PASS resident socket service cleans up after driver failure", flush=True)
assert ids() == before, "test did not restore the baseline Finder window set"
print("Finder creator-observer smoke passed", flush=True)
