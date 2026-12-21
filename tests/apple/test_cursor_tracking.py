"""Offline contracts for the journal. No helper or foreground action runs on the test host."""
from datetime import datetime, timedelta, timezone
import os
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation

from queuekeeper_apple.voiceover import tracking, state
from queuekeeper_mac_desktop import reservations


class TrackingJournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.record = reservations.Record(root / "record.json")
        self.owner = "offline cursor tracking"
        self.record.reserve(reservations.FOREGROUND, owner=self.owner, revision=0, purpose="offline",
            release_by=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        entry = self.record.update(reservations.FOREGROUND, owner=self.owner, revision=self.entry()["revision"],
                                   activeRun=True, hostProcessIdentifier=os.getpid())
        self.record.update(reservations.FOREGROUND, owner=self.owner, revision=entry["revision"], voiceOverOriginal={
            "enabled": True, **{name: entry[name] for name in ("reservedAt", "hostProcessIdentifier", "hostProcessStart")}})
        self.helper = host_isolation.executable(root / "helper", "#!/bin/sh\nexit 0\n")
        self.enterContext(patch.dict(os.environ, {reservations.OWNER: self.owner}))
        self.state = "on"
        self.calls = []
        self.fail = False

    def entry(self):
        return self.record.entry(reservations.FOREGROUND)

    def fake(self, command, **options):
        item = self.entry()[tracking.FIELD]
        self.assertEqual(options["env"][tracking.TOKEN], item["token"])
        self.assertEqual(options["env"]["QUEUEKEEPER_CURSOR_TRACKING_QK"],
                         str(tracking.config.TOOLKIT_ROOT.resolve() / "bin/qk"))
        self.assertEqual(options["env"]["QUEUEKEEPER_CURSOR_TRACKING_PYTHON"],
                         os.path.realpath(tracking.sys.executable))
        self.assertEqual(options["env"]["QUEUEKEEPER_ROOT"], str(tracking.config.TOOLKIT_ROOT.resolve()))
        self.assertEqual(Path(command[0]), tracking._path(self.record, item["token"]))
        self.calls.append(command[1:])
        if command[1] == "set":
            self.assertEqual(item["phase"], "pending")
            self.assertEqual(item["original"], "on")
            self.state = command[2]
            if self.fail:
                return subprocess.CompletedProcess(command, 1, "", "unknown after change")
        return subprocess.CompletedProcess(command, 0, f"CURSOR TRACKING {self.state}\n", "")

    def set(self, desired):
        return tracking.set_tracking(self.helper, desired, record=self.record, runner=self.fake)

    def test_pending_intent_precedes_mutation_and_recovery_is_idempotent(self):
        self.set("off")
        self.assertEqual(self.state, "off")
        self.assertEqual(self.entry()[tracking.FIELD]["original"], "on")
        with patch.object(state, "_set"):
            tracking.restore(self.entry(), record=self.record, check=self.entry,
                             said=lambda _: None, runner=self.fake)
            tracking.restore(self.entry(), record=self.record, check=self.entry,
                             said=lambda _: None, runner=self.fake)
        self.assertEqual(self.state, "on")
        self.assertEqual([call for call in self.calls if call[0] == "set"], [["set", "off"], ["set", "on"]])

    def test_read_only_registers_original_without_any_set(self):
        self.assertEqual(tracking.read_tracking(self.helper, record=self.record, runner=self.fake), "on")
        self.assertEqual(self.calls, [["read"]])
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "ready")
        self.assertEqual(self.entry()[tracking.FIELD]["original"], "on")
        self.set("off")
        self.assertEqual(self.entry()[tracking.FIELD]["original"], "on")

    def test_recovery_uses_matching_claim_and_recorded_helper(self):
        self.set("off")
        with patch.object(state, "_set"), patch.object(reservations, "recovering", return_value=os.getpid()), \
                patch.dict(os.environ, {tracking.TOKEN: self.entry()[tracking.FIELD]["token"],
                                        tracking.RECOVERY: str(os.getpid())}):
            with patch.object(reservations, "require_foreground", side_effect=reservations.Refused("orphan")):
                self.assertEqual(tracking.check(self.record)["ownerChatID"], self.owner)
                tracking.restore(self.entry(), record=self.record, check=self.entry,
                                 said=lambda _: None, runner=self.fake, recovery=True)
        self.assertEqual(self.state, "on")

    def test_successful_read_retains_helper_observations_on_stderr(self):
        def observed(command, **options):
            return subprocess.CompletedProcess(command, 0, "CURSOR TRACKING on\n", "fixture observation\n")
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            self.assertEqual(tracking.read_tracking(self.helper, record=self.record, runner=observed), "on")
        self.assertEqual(captured.getvalue(), "fixture observation\n")

    def test_unknown_initial_state_does_not_send_set(self):
        def unknown(command, **options):
            self.calls.append(command[1:])
            return subprocess.CompletedProcess(command, 0, "unknown", "")
        with self.assertRaises(state.UnknownState):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=unknown)
        self.assertEqual(self.calls, [["read"]])
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "reading")

    def test_failure_after_mutation_keeps_pending_original(self):
        self.fail = True
        with self.assertRaises(state.UnknownState):
            self.set("off")
        self.assertEqual(self.state, "off")
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "pending")
        self.fail = False
        with patch.object(state, "_set"):
            tracking.restore(self.entry(), record=self.record, check=self.entry,
                             said=lambda _: None, runner=self.fake)
        self.assertEqual(self.state, "on")

    def test_tampered_helper_refuses_before_any_recovery_action(self):
        self.set("off")
        _, path = tracking._journal(self.entry(), self.record)
        path.write_bytes(b"tampered")
        with patch.object(state, "_set") as enabled, self.assertRaises(reservations.Refused):
            tracking.restore(self.entry(), record=self.record, check=self.entry,
                             said=lambda _: None, runner=self.fake)
        enabled.assert_not_called()

    def test_a_token_alone_cannot_use_an_automatic_recovery_claim(self):
        self.set("off")
        with patch.object(reservations, "recovering", return_value=os.getpid()), \
                patch.dict(os.environ, {tracking.TOKEN: self.entry()[tracking.FIELD]["token"]}), \
                self.assertRaises(reservations.Refused):
            tracking.check(self.record)

    def test_wrong_helper_token_refuses(self):
        self.set("off")
        with patch.dict(os.environ, {tracking.TOKEN: "wrong"}), self.assertRaises(reservations.Refused):
            tracking.check(self.record)
        with patch.dict(os.environ, {tracking.TOKEN: self.entry()[tracking.FIELD]["token"]}):
            self.assertEqual(tracking.check(self.record)["ownerChatID"], self.owner)

    def test_a_failed_outer_restoration_must_retain_the_lease(self):
        self.set("off")
        with patch.object(tracking, "restore", side_effect=state.UnknownState("unmeasured")):
            with self.assertRaises(tracking.RestorationFailed) as error:
                with tracking.preserved(self.owner, record=self.record, said=lambda _: None):
                    pass
        self.assertFalse(error.exception.restored)
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "pending")
