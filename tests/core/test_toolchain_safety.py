import host_isolation  # noqa: F401

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from queuekeeper import toolchain_safety as safety, toolchains


def requirement(project, label, directory, tool="node"):
    return {"project": project, "revision": "commit", "label": label,
            "declaration": {"paths": [str(directory)], "tools": {
                tool: {"verify": {"command": [tool, "--version"], "atLeast": "20"}}}}}


def plan(item, step):
    return {"project": item["project"], "revision": item["revision"],
            "toolchains": {item["label"]: item["declaration"]}, "steps": [step]}


class ToolchainSafety(unittest.TestCase):
    def test_shared_provider_refuses_other_project_before_mutation(self):
        first = requirement("one", "rust", "/opt/one", "rust")
        second = requirement("two", "node", "/opt/two")
        change = {"label": "rust", "tool": "rust", "provider": "brew", "package": "rust"}
        findings = safety.conflicts(plan(first, change), {"requirements": [first, second], "uncertainties": []})
        self.assertEqual(len(findings), 1)
        self.assertIn("two/node", findings[0])
        self.assertIn("shared dependencies", findings[0])

    def test_selecting_both_labels_cannot_bypass_shared_protection(self):
        first = requirement("one", "rust", "/opt/one", "rust")
        second = requirement("one", "node", "/opt/two")
        change = {"label": "rust", "tool": "rust", "provider": "brew"}
        planned = plan(first, change)
        planned["toolchains"]["node"] = second["declaration"]
        snapshot = {"requirements": [first, second], "uncertainties": []}
        self.assertIn("one/node", safety.conflicts(planned, snapshot)[0])

    def test_disjoint_versions_can_coexist_but_overlapping_paths_cannot(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder) / "old" / "bin"
            new = Path(folder) / "new"
            first = requirement("one", "new", new / "bin")
            second = requirement("two", "old", old)
            change = {"label": "new", "tool": "node", "provider": "download", "directory": str(new)}
            snapshot = {"requirements": [first, second], "uncertainties": []}
            self.assertEqual(safety.conflicts(plan(first, change), snapshot, env={"PATH": "/usr/bin"}), [])
            change["directory"] = str(old.parent)
            self.assertTrue(safety.conflicts(plan(first, change), snapshot, env={"PATH": "/usr/bin"}))

    def test_python_import_search_cannot_be_established_by_a_read_only_plan(self):
        first = requirement("one", "rust", "/opt/one", "rust")
        second = requirement("two", "python", "/opt/two", "python")
        second["declaration"]["tools"]["python"]["verify"] = {"python": "python3", "imports": ["module"]}
        change = {"label": "rust", "tool": "rust", "provider": "download", "directory": "/example/rust/2"}
        snapshot = {"requirements": [first, second], "uncertainties": []}
        self.assertIn("Python imports", safety.conflicts(plan(first, change), snapshot, env={"PATH": "/usr/bin"})[0])

    def test_stale_retained_success_is_never_compatibility_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            records = root / "records"
            records.mkdir()
            (records / "stale.json").write_text(json.dumps({"project": "absent", "label": "node", "passed": True}))
            first = requirement("one", "rust", root / "rust", "rust")
            change = {"label": "rust", "tool": "rust", "provider": "brew"}
            planned = plan(first, change)
            snapshot = safety.discover(planned, {"QUEUEKEEPER_CHECKOUTS_DIR": folder}, home=root, records=records)
            self.assertIn("absent/node", snapshot["uncertainties"][0])
            self.assertTrue(safety.conflicts(planned, snapshot))

    def test_fresh_recheck_catches_simulated_shared_library_breakage(self):
        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder)
            library = bin_dir / "libllhttp.9.4"
            library.touch()
            host_isolation.executable(bin_dir / "node", f'#!/bin/sh\ntest -e "{library}" || exit 1\necho "node 26.0"\n')
            second = requirement("two", "node", bin_dir)
            snapshot = {"requirements": [{**second, "trusted": True}], "uncertainties": []}
            before = safety.recheck(snapshot, {"PATH": "/usr/bin"}, toolchains.verify_each)
            self.assertEqual(before[0]["tools"]["node"]["verdict"], "ok")
            library.unlink()
            after = safety.recheck(snapshot, {"PATH": "/usr/bin"}, toolchains.verify_each)
            self.assertEqual(after[0]["tools"]["node"]["verdict"], "unverified")
            self.assertEqual(after[0]["tools"]["node"]["exitStatus"], 1)

    def test_committed_inventory_reads_other_projects_without_running_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            other = root / "another"
            (other / ".git").mkdir(parents=True)
            item = requirement("other", "compiler", root / "compiler")
            target = requirement("one", "rust", root / "rust", "rust")
            declarations = [(item["project"], item["revision"], {item["label"]: item["declaration"]}, False)]
            with patch.object(safety, "committed_declarations", return_value=declarations):
                snapshot = safety.discover(plan(target, {}), {"QUEUEKEEPER_CHECKOUTS_DIR": folder}, home=root)
            self.assertEqual(snapshot["requirements"], [{**target, "trusted": True, "landed": False},
                                                        {**item, "trusted": False, "landed": False}])
            with patch.object(toolchains, "verify_each", return_value={"rust": {}}) as verify:
                safety.recheck(snapshot, {}, toolchains.verify_each)
            self.assertEqual(verify.call_count, 1)
            self.assertEqual(snapshot["uncertainties"], [])
