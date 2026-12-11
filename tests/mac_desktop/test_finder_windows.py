"""Creator records and observer lifetime, without touching the Mac's Finder."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401
from queuekeeper_mac_desktop import finder_accessibility, finder_windows, reservations


def scratch():
    """Keep the device record outside temporary folders emptied by a restart."""
    base = Path(tempfile.gettempdir())
    if reservations.restart_emptied(base) and sys.platform == "darwin":
        base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
    return tempfile.TemporaryDirectory(dir=base)


class FinderProcessTests(unittest.TestCase):
    def test_only_the_current_users_finder_is_considered(self):
        with patch.object(finder_accessibility.subprocess, "check_output", return_value="3762\n") as output:
            self.assertEqual(finder_accessibility.finder_pid(), 3762)
        output.assert_called_once_with(["pgrep", "-u", str(os.getuid()), "-x", "Finder"],
                                       text=True, timeout=10)

    def test_ambiguous_finder_processes_are_refused(self):
        with patch.object(finder_accessibility.subprocess, "check_output", return_value="414\n3762\n"):
            with self.assertRaisesRegex(finder_accessibility.Unavailable, "ambiguous"):
                finder_accessibility.finder_pid()


class Backend:
    pid = 42

    def __init__(self):
        self.refs, self.dead, self.closed = [], set(), []
        self.problem = None
        self.stopped = False

    def create(self, path, check):
        check()
        ref = object()
        self.refs.append(ref)
        return ref, 7  # Every fake window has the same reused numeric ID.

    def pump(self, seconds=.1):
        if self.problem: raise finder_windows.Unavailable(self.problem)

    def close(self, ref, check):
        self.pump()
        check()
        if ref in self.dead: return "already closed"
        self.closed.append(ref)
        self.dead.add(ref)
        return "closed and verified"

    def stop(self): self.stopped = True


class WindowChromeTests(unittest.TestCase):
    def observer(self, nodes):
        observer = finder_accessibility.Observer.__new__(finder_accessibility.Observer)
        observer.attr = lambda ref, name: (0, nodes[ref][name])
        observer.text = lambda value: value
        observer.boolean = lambda value: value == "true"
        observer.release = lambda value: None
        observer.count = len
        observer.at = lambda values, index: values[index]
        observer.listed = lambda ref: None
        return observer

    def test_an_inactive_tab_reference_must_still_be_listed_before_use(self):
        observer = self.observer({"application": {"AXChildren": ["active tab"]}})
        observer.root = "application"
        observer.equal = lambda left, right: left == right
        observer.listed = finder_accessibility.Observer.listed.__get__(observer)
        observer.listed("active tab")
        with self.assertRaisesRegex(finder_accessibility.Unavailable, "no longer listed"):
            observer.listed("inactive tab")

    def test_a_standalone_window_does_not_read_folder_contents(self):
        observer = self.observer({
            "window": {"AXFullScreen": "false", "AXRole": "AXWindow", "AXChildren": ["files"]},
            "files": {"AXRole": "AXOutline"},
        })
        observer.standalone("window")

    def test_a_tab_bar_is_refused_without_reading_its_titles(self):
        observer = self.observer({
            "window": {"AXFullScreen": "false", "AXRole": "AXWindow", "AXChildren": ["group"]},
            "group": {"AXRole": "AXGroup", "AXChildren": ["tabs"]},
            "tabs": {"AXRole": "AXTabGroup"},
        })
        with self.assertRaisesRegex(finder_accessibility.Unavailable, "other tabs"):
            observer.standalone("window")

    def test_full_screen_chrome_is_not_assumed_to_be_in_the_window(self):
        observer = self.observer({"window": {"AXFullScreen": "true"}})
        with self.assertRaisesRegex(finder_accessibility.Unavailable, "full-screen"):
            observer.standalone("window")

    def test_an_incomplete_tree_is_not_assumed_to_be_standalone(self):
        observer = self.observer({
            "window": {"AXFullScreen": "false", "AXRole": "AXWindow", "AXChildren": None},
        })
        with self.assertRaisesRegex(finder_accessibility.Unavailable, "unreadable"):
            observer.standalone("window")


class SessionTests(unittest.TestCase):
    def setUp(self):
        temporary = scratch()
        self.addCleanup(temporary.cleanup)
        self.record = reservations.Record(Path(temporary.name) / "device-handoff.json")
        self.folder = Path(temporary.name)
        until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.entry = self.record.reserve(reservations.FOREGROUND, owner="creator", revision=0,
                                         purpose="Finder test", release_by=until)
        self.backend = Backend()
        start = patch.object(reservations, "process_start", return_value="Finder start")
        start.start()
        self.addCleanup(start.stop)
        self.session = finder_windows.Session("creator", self.record, backend=lambda: self.backend)

    def test_creation_records_an_opaque_token_on_the_exact_lease(self):
        window = self.session.open(self.folder)
        self.assertEqual(self.record.entry(reservations.FOREGROUND)["openedWindows"], [window])
        self.assertEqual(window["pid"], 42)
        self.assertEqual(window["start"], "Finder start")
        self.assertTrue(window["token"].startswith("finder:"))
        self.assertNotEqual(window["token"], "finder:7")
        self.assertNotIn(str(self.folder), str(window))

    def test_reused_numeric_id_does_not_retarget_a_retired_token(self):
        original = self.session.open(self.folder)
        old_ref = self.backend.refs[-1]
        self.backend.dead.add(old_ref)
        replacement = self.session.open(self.folder)
        new_ref = self.backend.refs[-1]
        self.assertNotEqual(original["token"], replacement["token"])
        self.assertEqual(self.session.close(original["token"]), "already closed")
        self.assertEqual(self.backend.closed, [])

        self.assertEqual(self.session.close(replacement["token"]), "closed and verified")
        self.assertEqual(self.backend.closed, [new_ref])

    def test_new_lease_with_the_same_owner_cannot_close_old_windows(self):
        window = self.session.open(self.folder)
        entry = self.record.entry(reservations.FOREGROUND)
        released = self.record.release(reservations.FOREGROUND, owner="creator", revision=entry["revision"],
                                       outcome="ended", restoration="verified", frontmost="restored")
        self.record.reserve(reservations.FOREGROUND, owner="creator", revision=released["revision"],
                            purpose="another run", release_by=self.entry["expectedReleaseBy"])
        with self.assertRaisesRegex(finder_windows.Unavailable, "lease has been replaced"):
            self.session.close(window["token"])
        self.assertEqual(self.backend.closed, [])
        with self.assertRaisesRegex(finder_windows.Unavailable, "lease has been replaced"):
            self.session.record_results([{**window, "result": "left"}])
        self.assertNotIn("finderWindows", self.record.entry(reservations.FOREGROUND))

    def test_restarted_finder_is_left_alone(self):
        window = self.session.open(self.folder)
        with patch.object(reservations, "process_start", return_value="replacement start"):
            with self.assertRaisesRegex(finder_windows.Unavailable, "Finder process has ended"):
                self.session.close(window["token"])
        self.assertEqual(self.backend.closed, [])

    def test_observer_loss_leaves_windows_and_reports_the_reason(self):
        self.session.open(self.folder)
        self.backend.problem = "observer lost"
        results = self.session.settle()
        self.assertEqual(results[0]["result"], "left: observer lost")
        self.assertEqual(self.backend.closed, [])

    def test_tokens_from_another_observer_are_never_replayed(self):
        self.session.open(self.folder)
        other = finder_windows.Session("creator", self.record, backend=lambda: self.backend)
        with self.assertRaisesRegex(finder_windows.Unavailable, "not created by this observer"):
            other.close(next(iter(self.session.windows)))
        self.assertEqual(self.backend.closed, [])

    def test_closing_is_idempotent(self):
        window = self.session.open(self.folder)
        self.session.close(window["token"])
        self.session.settle()
        self.assertEqual(len(self.backend.closed), 1)

    def test_socket_service_closes_on_exception_and_restores_the_endpoint(self):
        messages = []
        with patch.dict(os.environ, {finder_windows.SWITCH: "on", finder_windows.ENDPOINT: "previous"}), \
                patch.object(finder_windows, "Session", return_value=self.session):
            with self.assertRaisesRegex(ValueError, "driver failed"):
                with finder_windows.guarded("creator", record=self.record, said=messages.append):
                    window = finder_windows.create(Path.home())
                    self.assertEqual(window["pid"], 42)
                    raise ValueError("driver failed")
            self.assertEqual(os.environ[finder_windows.ENDPOINT], "previous")
        self.assertEqual(len(self.backend.closed), 1)
        self.assertTrue(self.backend.stopped)
        self.assertEqual(self.record.entry(reservations.FOREGROUND)["finderWindows"][0]["result"],
                         "closed and verified")
        self.assertIn("closed and verified", messages[0])

    def test_creation_without_a_service_is_refused(self):
        with patch.dict(os.environ):
            os.environ.pop(finder_windows.ENDPOINT, None)
            with self.assertRaisesRegex(finder_windows.Unavailable, "no resident Finder observer"):
                finder_windows.create(Path.home())

    def test_an_unverified_close_keeps_the_foreground_uncertain(self):
        with patch.dict(os.environ, {finder_windows.SWITCH: "on"}), \
                patch.object(finder_windows, "Session", return_value=self.session), \
                patch.object(self.backend, "close", side_effect=finder_accessibility.UnverifiedClose("no destruction")):
            with self.assertRaises(finder_windows.CleanupIncomplete):
                with finder_windows.guarded("creator", record=self.record, said=lambda line: None):
                    finder_windows.create(self.folder)
        entry = self.record.entry(reservations.FOREGROUND)
        self.assertTrue(entry["uncertain"])
        self.assertIn("Finder close", entry["uncertainReason"])
        self.assertIn("no destruction", entry["finderWindows"][0]["result"])
        with self.assertRaisesRegex(reservations.Refused, "unresolved uncertainty"):
            self.record.release(reservations.FOREGROUND, owner="creator", revision=entry["revision"],
                                outcome="ended", restoration="unverified", frontmost="restored")

    def test_only_the_foreground_guard_can_request_cleanup_over_the_socket(self):
        with patch.dict(os.environ, {finder_windows.SWITCH: "on"}), \
                patch.object(finder_windows, "Session", return_value=self.session):
            with finder_windows.guarded("creator", record=self.record, said=lambda line: None):
                window = finder_windows.create(self.folder)
                with self.assertRaisesRegex(finder_windows.Unavailable, "unknown Finder observer request"):
                    finder_windows.exchange(os.environ[finder_windows.ENDPOINT],
                                            {"action": "close", "token": window["token"]})
                self.assertEqual(self.backend.closed, [])
        self.assertEqual(len(self.backend.closed), 1)


class CloseTests(unittest.TestCase):
    def observer(self):
        observer = finder_accessibility.Observer.__new__(finder_accessibility.Observer)
        observer.attr = lambda ref, name: (0, "close button")
        observer.release = lambda ref: None
        observer.key = lambda name: name
        observer.events = []
        observer.action = lambda ref, name: observer.events.append((ref, name)) or 0
        observer.pump = lambda *args: None
        observer.gone = lambda ref, check: True
        observer.standalone = lambda ref: None
        return observer

    def test_a_tab_group_is_left_without_pressing_its_close_button(self):
        observer = self.observer()
        observer.destroyed = lambda ref: False
        def refuse(ref): raise finder_accessibility.Unavailable("tab bar")
        observer.standalone = refuse
        with self.assertRaisesRegex(finder_accessibility.Unavailable, "tab bar"):
            observer.close("window", lambda: None)
        self.assertEqual(observer.events, [])

    def test_destruction_delivered_with_the_button_read_prevents_the_action(self):
        observer = self.observer()
        destroyed = iter([False, True])
        observer.destroyed = lambda ref: next(destroyed)
        self.assertEqual(observer.close("window", lambda: None), "already closed")
        self.assertEqual(observer.events, [])

    def test_the_close_requires_a_destruction_event_before_reporting_success(self):
        observer = self.observer()
        destroyed = iter([False, False, False, True])
        observer.destroyed = lambda ref: next(destroyed)
        self.assertEqual(observer.close("window", lambda: None), "closed and verified")
        self.assertEqual(observer.events, [("close button", "AXPress")])

    def test_a_dispatched_close_is_uncertain_when_the_numeric_id_is_still_present(self):
        observer = self.observer()
        destroyed = iter([False, False, False, True])
        observer.destroyed = lambda ref: next(destroyed)
        observer.gone = lambda ref, check: False
        with self.assertRaises(finder_accessibility.UnverifiedClose) as caught:
            observer.close("window", lambda: None)
        self.assertFalse(caught.exception.restored)
        self.assertEqual(observer.events, [("close button", "AXPress")])

    def test_a_changed_lease_after_the_button_read_prevents_the_action(self):
        observer = self.observer()
        observer.destroyed = lambda ref: False
        checks = iter([None, finder_windows.Unavailable("lease changed")])
        def check():
            error = next(checks)
            if error: raise error
        with self.assertRaisesRegex(finder_windows.Unavailable, "lease changed"):
            observer.close("window", check)
        self.assertEqual(observer.events, [])

    def test_a_retired_reference_never_closes_a_window_reusing_its_number(self):
        observer = self.observer()
        observer.gone = lambda ref, check: False
        observer.destroyed = lambda ref: True
        self.assertIn("was left alone", observer.close("window", lambda: None))
        self.assertEqual(observer.events, [])

    def test_a_late_creation_event_can_be_retired_without_losing_the_observer(self):
        observer = self.observer()
        observer.observer = "observer"
        observer.add = lambda *args: -25202
        self.assertFalse(observer.subscribe("ended window", "AXUIElementDestroyed", allow_destroyed=True))
        with self.assertRaises(finder_accessibility.Unavailable):
            observer.subscribe("application", "AXUIElementDestroyed")
