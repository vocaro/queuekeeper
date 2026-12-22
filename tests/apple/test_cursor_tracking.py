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

from queuekeeper_apple import lane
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

    def prepare_configured(self):
        entry = self.entry()
        self.record.update(reservations.FOREGROUND, owner=self.owner, revision=entry["revision"],
                           voiceOverOriginal={**entry["voiceOverOriginal"], "enabled": False},
                           runApps={"before": []})
        self.configured = "on"
        self.configured_calls = []
        self.configured_helper = host_isolation.executable(self.helper.parent / "configured", "#!/bin/sh\nexit 0\n")
        self.enterContext(patch.object(state, "read", return_value=False))
        self.enterContext(patch.object(reservations, "takes_foreground", return_value=True))

    def fake_configured(self, command, **options):
        item = self.entry()[tracking.CONFIGURED]
        self.assertEqual(options["env"][tracking.TOKEN], item["token"])
        self.assertEqual(Path(command[0]), tracking._path(self.record, item["token"]))
        self.configured_calls.append(command[1:])
        if command[1] == "set":
            self.assertEqual(item["phase"], "pending")
            self.assertEqual(item["original"], "on")
            self.configured = command[2]
        return subprocess.CompletedProcess(command, 0, f"CURSOR TRACKING CONFIGURED {self.configured}\n", "")

    def set_configured(self, desired, runner=None):
        return tracking.set_tracking(self.configured_helper, desired, record=self.record,
                                     runner=runner or self.fake_configured, field=tracking.CONFIGURED)

    def test_configured_requires_original_and_current_voiceover_off(self):
        with patch.object(state, "read") as read, self.assertRaises(reservations.Refused):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=self.fake, field=tracking.CONFIGURED)
        read.assert_not_called()
        self.prepare_configured()
        with patch.object(state, "read", return_value=True), self.assertRaises(reservations.Refused):
            self.set_configured("off")
        self.assertNotIn(tracking.CONFIGURED, self.entry())
        self.assertEqual(self.configured_calls, [])

    def test_separate_field_output_and_exact_token(self):
        self.prepare_configured()
        self.set_configured("off")
        self.set("off")
        configured = self.entry()[tracking.CONFIGURED]
        effective = self.entry()[tracking.FIELD]
        self.assertNotEqual(configured["token"], effective["token"])
        with patch.dict(os.environ, {tracking.TOKEN: configured["token"]}):
            tracking.check(self.record, field=tracking.CONFIGURED)
            with self.assertRaises(reservations.Refused):
                tracking.check(self.record)
        with patch.dict(os.environ, {tracking.TOKEN: effective["token"]}):
            tracking.check(self.record)
            with self.assertRaises(reservations.Refused):
                tracking.check(self.record, field=tracking.CONFIGURED)
        def only_effective(command, **options):
            return subprocess.CompletedProcess(command, 0, "CURSOR TRACKING on\n", "")
        with self.assertRaises(state.UnknownState):
            tracking.read_tracking(self.configured_helper, record=self.record, runner=only_effective,
                                   field=tracking.CONFIGURED)

    def test_configured_restoration_after_failed_set_reads_original(self):
        self.prepare_configured()
        def interrupted(command, **options):
            result = self.fake_configured(command, **options)
            return subprocess.CompletedProcess(command, 1, "", "interrupted after AXPress") if command[1] == "set" else result
        with self.assertRaises(state.UnknownState):
            self.set_configured("off", interrupted)
        self.assertEqual(self.configured, "off")
        self.assertEqual(self.entry()[tracking.CONFIGURED]["phase"], "pending")
        with patch.object(state, "_set") as enabled:
            evidence = tracking.restore(self.entry(), record=self.record, check=self.entry, said=lambda _: None,
                                        runner=self.fake_configured, field=tracking.CONFIGURED)
        self.assertIs(enabled.call_args.args[1], False)
        self.assertEqual(self.configured, "on")
        self.assertIn("configured cursor tracking", evidence[0])

    def test_outer_guard_restores_configured_even_when_effective_tainted(self):
        self.prepare_configured()
        original_restore = tracking.restore
        def restore(*args, **kwargs):
            return original_restore(*args, **kwargs, runner=self.fake_configured)
        with patch.object(state, "_set"), patch.object(tracking, "restore", side_effect=restore):
            with self.assertRaises(tracking.RestorationFailed):
                with tracking.preserved(self.owner, record=self.record, said=lambda _: None):
                    self.set_configured("off")
                    self.set("off")
                    tracking._taint(self.entry(), self.record)
        self.assertEqual(self.configured, "on")
        self.assertEqual(self.entry()[tracking.CONFIGURED]["phase"], "restored")
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "tainted")

    def test_abandoned_configured_restoration_even_when_effective_tainted(self):
        self.prepare_configured()
        self.set_configured("off")
        self.set("off")
        tracking._taint(self.entry(), self.record)
        self.assertIsNone(lane.abandoned_voiceover_problem(self.entry()))
        original_restore = tracking.restore
        def restore(*args, **kwargs):
            return original_restore(*args, **kwargs, runner=self.fake_configured)
        with patch.object(state, "_set"), patch.object(tracking, "restore", side_effect=restore):
            with self.assertRaisesRegex(tracking.RestorationFailed, "configured cursor tracking read back as original on"):
                lane.recover_voiceover(self.entry(), record=self.record, check=self.entry, said=lambda _: None)
        self.assertEqual(self.configured, "on")
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "tainted")

    def test_utility_process_requires_absent_baseline_and_exact_current_pid(self):
        self.prepare_configured()
        self.set_configured("off")
        item = self.entry()[tracking.CONFIGURED]
        utility = {"pid": 1234, "bundle": tracking.UTILITY_BUNDLE, "path": tracking.UTILITY_PATH}
        with patch.dict(os.environ, {tracking.TOKEN: item["token"]}), \
                patch.object(tracking.opened_apps, "read", return_value=[utility]):
            self.assertEqual(tracking.check(self.record, field=tracking.CONFIGURED, utility_pid=1234)["ownerChatID"], self.owner)
            with self.assertRaises(reservations.Refused):
                tracking.check(self.record, field=tracking.CONFIGURED, utility_pid=5678)
            with patch.object(reservations, "takes_foreground", return_value=False), self.assertRaises(reservations.Refused):
                tracking.check(self.record, field=tracking.CONFIGURED, utility_pid=1234)
            entry = self.entry()
            self.record.update(reservations.FOREGROUND, owner=self.owner, revision=entry["revision"],
                               runApps={"before": [utility]})
            with self.assertRaises(reservations.Refused):
                tracking.check(self.record, field=tracking.CONFIGURED, utility_pid=1234)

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

    def test_initial_contradiction_refuses_without_a_pending_change(self):
        def contradiction(command, **options):
            self.calls.append(command[1:])
            return subprocess.CompletedProcess(command, tracking.CONTRADICTION_EXIT, "", "contradiction")
        with self.assertRaises(state.UnknownState):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=contradiction)
        self.assertEqual(self.calls, [["read"]])
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "reading")
        self.assertIsNone(tracking.abandoned_problem(self.entry()))

    def test_contradiction_after_mutation_refuses_even_false_original_readback(self):
        def contradiction(command, **options):
            result = self.fake(command, **options)
            if command[1] == "set":
                return subprocess.CompletedProcess(command, tracking.CONTRADICTION_EXIT, "", "detector disagreed")
            return result
        with self.assertRaises(state.UnknownState):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=contradiction)
        item = self.entry()[tracking.FIELD]
        self.assertEqual(item["phase"], "tainted")
        self.assertEqual(item["original"], "on")
        self.assertEqual(item["desired"], "off")
        self.assertIn("attended recovery", tracking.abandoned_problem(self.entry()))
        self.state = "on"  # Even a later claim of original state is unreliable.
        calls = self.calls[:]
        with patch.object(state, "_set") as enabled, self.assertRaises(tracking.RestorationFailed):
            tracking.restore(self.entry(), record=self.record, check=self.entry,
                             said=lambda _: None, runner=self.fake)
        enabled.assert_not_called()
        with self.assertRaises(tracking.RestorationFailed):
            self.set("on")
        with patch.dict(os.environ, {tracking.TOKEN: item["token"]}):
            with self.assertRaises(tracking.RestorationFailed):
                tracking.check(self.record)
        with self.assertRaises(tracking.RestorationFailed) as raised:
            with tracking.preserved(self.owner, record=self.record, said=lambda _: None):
                pass
        self.assertFalse(raised.exception.restored)
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.entry()[tracking.FIELD], item)

    def test_successful_set_returning_wrong_state_taints_pending_change(self):
        def wrong(command, **options):
            result = self.fake(command, **options)
            if command[1] == "set":
                return subprocess.CompletedProcess(command, 0, "CURSOR TRACKING on\n", "")
            return result
        with self.assertRaises(state.UnknownState):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=wrong)
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "tainted")

    def test_successful_read_disagreeing_after_set_taints_pending_change(self):
        def wrong(command, **options):
            result = self.fake(command, **options)
            if command[1] == "read" and self.state == "off":
                return subprocess.CompletedProcess(command, 0, "CURSOR TRACKING on\n", "")
            return result
        with self.assertRaises(state.UnknownState):
            tracking.set_tracking(self.helper, "off", record=self.record, runner=wrong)
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "tainted")

    def test_contradiction_during_claimed_recovery_records_failed_claim(self):
        self.set("off")
        entry = self.record.update(reservations.FOREGROUND, owner=self.owner,
                                   revision=self.entry()["revision"], uncertain=True)
        entry = self.record.claim_recovery(reservations.FOREGROUND, revision=entry["revision"], by="offline")
        def contradiction(command, **options):
            result = self.fake(command, **options)
            if command[1] == "set":
                return subprocess.CompletedProcess(command, tracking.CONTRADICTION_EXIT, "", "contradiction")
            return result
        with patch.object(state, "_set"), self.assertRaises(state.UnknownState):
            tracking.restore(entry, record=self.record, check=self.entry,
                             said=lambda _: None, runner=contradiction, recovery=True)
        self.assertEqual(self.entry()[tracking.FIELD]["phase"], "tainted")
        self.assertIn("attended recovery", self.entry()["automaticRecovery"]["failed"])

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
