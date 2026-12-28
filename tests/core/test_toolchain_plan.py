import host_isolation  # noqa: F401

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from queuekeeper import config, remote, toolchain_plan


def declaration():
    return {"schemaVersion": 1, "name": "Demo", "toolchains": {
        "book": {"paths": ["~/bin"], "tools": {
            "tinytex": {"provider": "command", "install": ["quarto", "install", "tinytex"],
                        "after": ["quarto"], "verify": {"command": ["lualatex", "--version"]}},
            "quarto": {"provider": "brew-cask", "package": "quarto", "needs": ["administrator"],
                       "verify": {"command": ["quarto", "--version"], "atLeast": "1.11.9"}},
            "ffmpeg": {"provider": "brew", "package": "ffmpeg", "verify": {"command": ["ffmpeg", "-version"]}},
            "archive": {"provider": "download", "url": "https://example.invalid/archive.zip",
                        "sha256": "a" * 64, "version": "2.1", "directory": "~/tools/archive",
                        "verify": {"path": "~/tools/archive"}},
            "helper": {"provider": "script", "script": "tools/setup.sh", "verify": {"path": "~/bin/helper"}},
            "external": {"verify": {"path": "/Applications/Preview.app"}},
        }}}}


class ToolchainPlans(unittest.TestCase):
    def test_direct_privilege_requests_are_always_owner_steps(self):
        tool = {"provider": "command", "install": ["/usr/bin/sudo", "example"],
                "verify": {"path": "~/bin/example"}}
        declarations = {"book": {"tools": {"example": tool}}}
        with patch.object(toolchain_plan, "committed", return_value=("Demo", "a" * 40, declarations)):
            plan = toolchain_plan.build(Path("/project"), "second", ["book"])
        self.assertEqual(plan["steps"][0]["needs"], ["administrator"])
        tool.update(install=["example"], fetch=["sudo", "example", "--download"])
        with patch.object(toolchain_plan, "committed", return_value=("Demo", "a" * 40, declarations)):
            plan = toolchain_plan.build(Path("/project"), "second", ["book"])
        self.assertEqual(plan["steps"][0]["needs"], ["administrator"])
        self.assertIn("    fetch first: sudo example --download", toolchain_plan.lines(plan))

    def test_invalid_declarations(self):
        for tool, update in [
            ("quarto", {"after": ["tinytex"]}),
            ("quarto", {"needs": ["root"]}),
            ("quarto", {"package": "--help"}),
            ("tinytex", {"after": ["missing"]}),
            ("tinytex", {"install": "quarto install tinytex"}),
            ("tinytex", {"fetch": "quarto fetch tinytex"}),
            ("tinytex", {"fetch": ["bin/fetch"]}),
            ("helper", {"fetch": ["curl"]}),
            ("ffmpeg", {"fetch": ["curl"]}),
            ("archive", {"sha256": "abc"}),
            ("archive", {"url": "file:///private/tmp/file"}),
            ("helper", {"script": "../script"}),
            ("helper", {"provider": "unknown"}),
        ]:
            source = declaration()
            source["toolchains"]["book"]["tools"][tool].update(update)
            with self.subTest(tool=tool, update=update), self.assertRaises(ValueError):
                config.parse(json.dumps(source))
        self.assertEqual(config.parse(json.dumps(declaration()))["toolchains"], declaration()["toolchains"])
        source = declaration()
        source["toolchains"]["book"]["tools"]["tinytex"]["fetch"] = ["~/bin/fetch", "tinytex"]
        self.assertEqual(config.parse(json.dumps(source))["toolchains"], source["toolchains"])

    def test_plan_pins_source_and_only_requests_read_only_inventory(self):
        source = declaration()
        commit = "a" * 40
        with patch.object(remote.git_state, "git", side_effect=[
                "", commit, json.dumps(source), f"100755 blob {'b' * 40}\ttools/setup.sh"]) as git, \
                patch.object(toolchain_plan, "script_digest", return_value="c" * 64), \
                patch.object(toolchain_plan, "known", return_value=[{"project": "Other"}]), \
                patch.object(remote, "ask", return_value={"requirements": [], "uncertainties": [], "conflicts": [], "approvals": []}) as ask, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(remote.plan_declared_toolchains(Path("/project"), "second", ["book"], json_output=True), 0)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs["program"], remote.toolchain_safety.__file__)
        self.assertEqual(ask.call_args.args[1]["plan"]["known"], [{"project": "Other"}])
        plan = json.loads(output.getvalue())
        self.assertNotIn("known", plan)
        self.assertEqual(plan["knownProjects"], ["Other"])
        self.assertIn("  projects whose landed toolchains this Mac sent: Other", toolchain_plan.lines(plan))
        self.assertEqual(plan["revision"], commit)
        self.assertEqual(plan["steps"][0]["tool"], "quarto")
        self.assertEqual(plan["steps"][0]["argv"], ["brew", "install", "--cask", "quarto"])
        self.assertEqual(plan["steps"][-1]["tool"], "tinytex")
        self.assertIn("origin", git.call_args_list[0].args)
        self.assertIn(f"{commit}:queuekeeper.json", git.call_args_list[2].args)
        self.assertIn(f"--rev {commit}", "\n".join(toolchain_plan.lines(plan)))
        self.assertIn("administrator", "\n".join(toolchain_plan.lines(plan)))

    def test_plan_says_what_the_last_check_found_and_names_each_requirement_once(self):
        with patch.object(toolchain_plan, "committed", return_value=("Demo", "a" * 40, {"book": {"tools": {
                "ffmpeg": {"provider": "brew", "package": "ffmpeg", "verify": {"command": ["ffmpeg"]}},
                "uv": {"provider": "brew", "package": "uv", "verify": {"command": ["uv"]}}}}})):
            plan = toolchain_plan.build(Path("/project"), "second", ["book"])
        self.assertNotIn("--allow-shared-changes", list(toolchain_plan.lines(plan))[-1])
        plan["safety"] = {"conflicts": [], "uncertainties": [], "approvals": [{
                              "tool": "book/uv", "reasons": ["it upgrades installed packages"], "dependents": ["node"],
                              "upgrades": [{"name": "llhttp", "from": "9.4", "to": "9.5"}]}],
                          "lastChecks": {"book": {"checkedAt": "2026-12-27 10:25", "tools": {"ffmpeg": "ok"}}},
                          "requirements": [{"project": "other", "label": "metal", "tools": {"metal": "runs"},
                                            "revision": "b" * 40}]}
        lines = list(toolchain_plan.lines(plan))
        self.assertEqual([line for line in lines if "last check" in line],
                         ["    last check: ok (2026-12-27 10:25); setup installs nothing while it passes"])
        self.assertIn(f"  checked before and after each install: other/metal (metal: runs) at {'b' * 40}", lines)
        self.assertIn("  needs --allow-shared-changes: book/uv: it upgrades installed packages: llhttp 9.4 -> 9.5. "
                      "Installed packages that use them: node", lines)
        self.assertTrue(lines[-1].endswith("--allow-shared-changes"))

    def test_known_reads_landed_declarations_of_this_macs_main_checkouts(self):
        tools = declaration()["toolchains"]
        landed = {"one": json.dumps(declaration()), "two": json.dumps({"name": "Two"}), "broken": "{", "none": None}
        def git(root, *words):
            return "a" * 40 if words[0] == "rev-parse" else landed[root.name]
        with tempfile.TemporaryDirectory() as folder, patch.object(toolchain_plan.git_state, "git", side_effect=git), \
                patch.dict(os.environ, {"QUEUEKEEPER_CHECKOUTS_DIR": folder}):
            for name in landed: (Path(folder) / name / ".git").mkdir(parents=True)
            (Path(folder) / "worktree").mkdir()
            (Path(folder) / "worktree/.git").write_text("gitdir: elsewhere")
            self.assertEqual({item["project"]: item["toolchains"] for item in toolchain_plan.known()},
                             {"Demo": tools, "Two": {}})
            os.environ["QUEUEKEEPER_CHECKOUTS_DIR"] = folder + "/absent"
            self.assertEqual(toolchain_plan.known(), [])

    def test_explicit_revision_and_untracked_script(self):
        commit = "a" * 40
        for listing in ("", "120000 blob deadbeef\ttools/setup.sh", "100755 blob deadbeef\ttools/setup.sh"):
            with patch.object(remote.git_state, "git", side_effect=[
                    commit, json.dumps(declaration()), "b" * 40, listing]), \
                    patch.object(toolchain_plan, "script_digest", return_value="c" * 64):
                if listing.startswith("100755"):
                    plan = toolchain_plan.build(Path("/project"), "second", ["book"], commit)
                    self.assertIn("non-main", plan["source"])
                else:
                    with self.assertRaisesRegex(ValueError, "tracked executable"):
                        toolchain_plan.build(Path("/project"), "second", ["book"], commit)
