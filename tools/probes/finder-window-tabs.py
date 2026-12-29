"""Admitted second-Mac check that tab groups are left alone, without changing tab preferences.

Run with `qk remote admit --foreground -- python3 tools/probes/finder-window-tabs.py`.
Requires an empty Finder baseline, so every experimental window and tab belongs to this check.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import checkout
checkout.activate()
from queuekeeper_mac_desktop import finder_accessibility, finder_windows, reservations

owner, record = os.environ[reservations.OWNER], reservations.Record()


def check(): reservations.require_foreground(owner, record)


def script(body):
    check()
    return subprocess.check_output(["osascript", "-e", 'tell application "Finder"\n' + body + '\nend tell'],
                                   text=True, timeout=20).strip()


def ids():
    value = script("return id of every Finder window")
    return set(map(int, value.split(", "))) if value else set()


assert not ids(), "tab check requires an empty Finder baseline; nothing was changed"
session = finder_windows.Session(owner, record)
with tempfile.TemporaryDirectory(prefix="qk-tab-check-") as directory:
    try:
        window = session.open(directory)
        backend = session.backend
        script("activate")
        code, menu = backend.attr(backend.root, "AXMenuBar")
        backend.checked(code, "read Finder's menu bar")
        held = [menu]

        def text(element, name):
            code, value = backend.attr(element, name)
            if code or not value: return ""
            try: return backend.text(value)
            finally: backend.release(value)

        def find(element, title, depth=0):
            if text(element, "AXTitle") == title: return element
            if depth >= 4: return None
            code, children = backend.attr(element, "AXChildren")
            if code or not children: return None
            try:
                size = backend.count(children)
                assert size <= 128, "unexpected Finder menu size"
                for index in range(size):
                    child = backend.retain(backend.at(children, index))
                    held.append(child)
                    found = find(child, title, depth + 1)
                    if found: return found
            finally: backend.release(children)

        try:
            file_menu = find(menu, "File")
            assert file_menu, "the English Finder File menu was not found"
            new_tab = find(file_menu, "New Tab")
            assert new_tab, "Finder's New Tab menu was not found"
            check()
            key = backend.key("AXPress")
            try: backend.checked(backend.action(new_tab, key), "create the owned test tab")
            finally: backend.release(key)
        finally:
            for ref in held: backend.release(ref)
        backend.pump(1)
        before_close = ids()
        code, focused = backend.attr(backend.root, "AXFocusedWindow")
        backend.checked(code, "read the owned tabbed window")
        try:
            try: backend.standalone(focused)
            except finder_accessibility.Unavailable as error:
                assert "tab bar" in str(error), error
            else: raise AssertionError("tabbed window was accepted as standalone")
        finally: backend.release(focused)
        try:
            result = session.close(window["token"])
            assert result == "already closed" or result.startswith("retired;"), result
        except finder_accessibility.Unavailable as error:
            assert "tab bar" in str(error) or "no longer listed" in str(error), error
        assert ids() == before_close, "cleanup changed a tab group"
        print("PASS tab group detected; creator cleanup leaves every test tab alone", flush=True)
    finally:
        # Empty baseline and a held foreground lease: these are only the experiment's windows.
        for number in ids(): script("close Finder window id " + str(number))
        session.stop()
assert not ids()
print("PASS tab check restored the empty Finder baseline without changing preferences", flush=True)
