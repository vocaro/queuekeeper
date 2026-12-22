"""The Claude pane's manifests (plugins/visibility-dashboard/claude-pane): that each file they name is there, so that
the two commands the user guide gives install it. Its hooks module has tests of its own, which need Claude Code."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module

USES = ("queuekeeper_dashboard",)

ROOT = Path(__file__).resolve().parents[2]
PANE = ROOT / "plugins/visibility-dashboard/claude-pane"


class Manifests(unittest.TestCase):
    def read(self, name): return json.loads((PANE / name).read_text())

    def test_claude_gets_guest_progress_as_text_and_only_its_own_recovery(self):
        from queuekeeper_dashboard import command, now
        record = {"kind": "clean-user", "profile": "cli", "state": "quarantined", "next": "qk doctor --check-only"}
        tile = now.gate_tile({"role": "batch", "lane": "gate", "began": 1, "isolation": record},
                             {"low": 2, "high": 5}, "r", "repo")
        sections = [{"kind": "lists", "groups": [{"id": "testing", "gates": [tile]}]}]
        gate = command.pane_sections(sections, sections, "mine")["gates"][0]
        self.assertNotIn("bar", gate)
        self.assertIn("Clean user cli · Cleanup quarantined · No verdict", gate["facts"][1])
        self.assertNotIn("qk doctor", json.dumps(command.pane_sections(sections, [], "other")))

    def test_the_marketplace_lists_the_plugin_the_guide_installs(self):
        plugin, market = self.read(".claude-plugin/plugin.json"), self.read(".claude-plugin/marketplace.json")
        self.assertEqual([one["name"] for one in market["plugins"]], [plugin["name"]])
        self.assertEqual((plugin["name"], market["name"]), ("queuekeeper", "queuekeeper"))  # as the user guide installs it
        self.assertTrue((PANE / market["plugins"][0]["source"] / ".claude-plugin/plugin.json").is_file())

    def test_every_file_the_manifests_name_is_there(self):
        self.assertTrue((PANE / self.read(".claude-plugin/plugin.json")["types"]).is_file())
        for module in self.read("hooks/hooks.json")["modules"]:
            self.assertTrue((PANE / "hooks" / module).is_file(), module)

    def test_what_claude_writes_beside_the_plugin_leaves_the_checkout_clean(self):
        self.assertIn(f"{PANE.relative_to(ROOT)}/.claude-plugin/types/", (ROOT / ".gitignore").read_text().splitlines())
        self.assertTrue((PANE / "tsconfig.json").is_file())


if __name__ == "__main__": unittest.main()
