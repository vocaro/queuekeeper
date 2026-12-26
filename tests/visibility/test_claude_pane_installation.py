"""Ownership and recovery of the user-level Claude pane, with isolated CLI inventories."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401
import queuekeeper_claude_pane
from queuekeeper import installed
from queuekeeper_claude_pane import installation

USES = ("queuekeeper_claude_pane",)


class Pane(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.wanted = self.root / "pins/current/pane"
        (self.wanted / ".claude-plugin").mkdir(parents=True)
        (self.wanted / ".claude-plugin/marketplace.json").write_text("{}")
        self.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "claude")}))
        self.enterContext(patch.object(installation.shutil, "which", return_value="/bin/claude"))
        self.enterContext(patch.object(installation, "source", return_value=self.wanted))
        self.calls, self.plugins, self.market = [], [], None
        self.enterContext(patch.object(installation, "command", side_effect=self.command))

    def command(self, *words):
        self.calls.append(words)
        if words == ("list", "--json"): return json.dumps(self.plugins)
        if words == ("marketplace", "list", "--json"): return json.dumps([self.market] if self.market else [])
        if words[:2] == ("marketplace", "add"):
            self.market = {"name": "queuekeeper", "source": "directory", "path": words[2]}
            for one in self.plugins:
                if one["id"] == installation.PLUGIN: one["readFromFolder"] = words[2]
        elif words[:2] == ("marketplace", "remove"): self.market = None
        elif words[0] == "install":
            self.plugins.append({"id": installation.PLUGIN, "scope": "user", "enabled": True,
                                 "readFromFolder": self.market["path"]})
        elif words[0] == "uninstall":
            self.plugins = [one for one in self.plugins if one["id"] != installation.PLUGIN]
        elif words[0] in ("enable", "disable"):
            self.plugins[0]["enabled"] = words[0] == "enable"
        else: self.fail(words)
        return ""

    def qk(self, operation):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = queuekeeper_claude_pane.main([operation], self.root)
        return status, output.getvalue()

    def mutations(self):
        return [one for one in self.calls if "--json" not in one]

    def existing(self, enabled=True):
        self.market = {"name": "queuekeeper", "source": "directory", "path": str(self.root / "legacy")}
        self.plugins = [{"id": installation.PLUGIN, "scope": "user", "enabled": enabled,
                         "readFromFolder": self.market["path"]}]

    def test_fresh_install_repeat_check_and_remove_use_only_user_scope(self):
        self.assertEqual(self.qk("check")[0], 1)
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertIn(str(self.wanted), self.qk("check")[1])
        self.assertEqual(len(self.mutations()), 2)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual(self.plugins, [])
        self.assertIsNone(self.market)
        self.assertTrue(all("--scope" in one and "user" in one for one in self.mutations()))
        self.assertIn("--keep-data", self.mutations()[2])

    def test_legacy_marketplace_moves_and_removal_restores_preexisting_plugin(self):
        self.existing()
        before = copy.deepcopy((self.plugins, self.market))
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(self.market["path"], str(self.wanted))
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual((self.plugins, self.market), before)
        self.assertNotIn("uninstall", [one[0] for one in self.mutations()])

    def test_preexisting_disabled_plugin_is_reenabled_then_restored(self):
        self.existing(enabled=False)
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertTrue(self.plugins[0]["enabled"])
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(self.plugins[0]["enabled"])

    def test_no_receipt_and_absent_claude_change_nothing(self):
        self.existing()
        before = copy.deepcopy((self.plugins, self.market))
        self.assertEqual(self.qk("remove")[0], 0)
        with patch.object(installation.shutil, "which", return_value=None):
            for action in ("setup", "check", "remove"):
                self.assertEqual(self.qk(action), (0, "Claude pane: claude is absent; nothing changed\n"))
        self.assertEqual((self.plugins, self.market), before)
        self.assertEqual(self.calls, [])

    def test_partial_install_failure_can_be_retried_and_undone(self):
        real = self.command
        def fail_install(*words):
            if words[0] == "install": raise subprocess.TimeoutExpired("claude", 30)
            return real(*words)
        with patch.object(installation, "command", side_effect=fail_install):
            self.assertEqual(self.qk("setup")[0], 1)
        self.assertTrue((installation.directory() / "queuekeeper-pane.json").exists())
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertIsNone(self.market)

    def test_failure_before_marketplace_migration_can_be_retried(self):
        self.existing()
        real = self.command
        def fail_add(*words):
            if words[:2] == ("marketplace", "add"): raise OSError("not writable")
            return real(*words)
        with patch.object(installation, "command", side_effect=fail_add):
            self.assertEqual(self.qk("setup")[0], 1)
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual(self.market["path"], str(self.root / "legacy"))

    def test_failed_migration_never_owns_a_later_independent_plugin_install(self):
        self.existing()
        self.plugins = []
        real = self.command
        def fail_add(*words):
            if words[:2] == ("marketplace", "add"): raise OSError("not writable")
            return real(*words)
        with patch.object(installation, "command", side_effect=fail_add):
            self.assertEqual(self.qk("setup")[0], 1)
        self.command("install", installation.PLUGIN, "--scope", "user")  # independent addition
        before = copy.deepcopy((self.plugins, self.market))
        self.assertIn("unconfirmed ownership", self.qk("remove")[1])
        self.assertEqual((self.plugins, self.market), before)
        # Retrying the unchanged marketplace operation can migrate it, but never owns that plugin.
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual((self.plugins, self.market), before)
        self.assertNotIn("uninstall", [one[0] for one in self.mutations()])

    def test_ambiguous_install_or_removal_failure_retains_the_receipt_and_data(self):
        real = self.command
        def install_then_lose_reply(*words):
            result = real(*words)
            if words[0] == "install": raise subprocess.TimeoutExpired("claude", 30)
            return result
        with patch.object(installation, "command", side_effect=install_then_lose_reply):
            self.assertEqual(self.qk("setup")[0], 1)
        before = copy.deepcopy((self.plugins, self.market))
        self.assertIn("unconfirmed ownership", self.qk("setup")[1])
        self.assertIn("unconfirmed ownership", self.qk("remove")[1])
        self.assertEqual((self.plugins, self.market), before)
        self.assertTrue((installation.directory() / "queuekeeper-pane.json").exists())

    def test_external_changes_and_other_marketplace_plugins_are_preserved(self):
        self.assertEqual(self.qk("setup")[0], 0)
        self.market["path"] = str(self.root / "someone-else")
        self.assertIn("changed since", self.qk("remove")[1])
        self.market["path"] = str(self.wanted)
        self.plugins.append({"id": "someone@queuekeeper", "scope": "user"})
        self.assertIn("other plugins", self.qk("remove")[1])
        self.assertEqual(len(self.plugins), 2)

    def test_unreadable_inventory_and_remote_marketplace_are_not_overwritten(self):
        with patch.object(installation, "command", return_value="{"):
            self.assertEqual(self.qk("setup")[0], 1)
        self.market = {"name": "queuekeeper", "source": "github", "repo": "someone/other"}
        self.assertIn("not a local directory", self.qk("setup")[1])
        self.assertEqual(self.mutations(), [])


class Source(unittest.TestCase):
    def test_chosen_copy_uses_the_current_link_without_resolving_it(self):
        with patch.object(installed.copies, "chosen", return_value="/pins/queuekeeper/abc/queuekeeper"):
            self.assertEqual(installation.source(), Path("/pins/queuekeeper/current") / installation.RELATIVE)

    def test_release_checkout_is_used_without_asking_for_a_new_copy(self):
        with patch.object(installed.copies, "chosen", return_value=None), \
                patch.object(installed.git_state, "main_checkout", return_value=Path("/release")), \
                patch.object(installed.copies, "follows", return_value=False), \
                patch.object(installed.copies, "newest") as newest:
            self.assertEqual(installation.source(), Path("/release") / installation.RELATIVE)
            newest.assert_not_called()
