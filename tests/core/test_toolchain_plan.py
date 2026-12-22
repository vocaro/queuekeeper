import host_isolation  # noqa: F401

import contextlib
import io
import json
from pathlib import Path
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

    def test_invalid_declarations(self):
        for tool, update in [
            ("quarto", {"after": ["tinytex"]}),
            ("quarto", {"needs": ["root"]}),
            ("quarto", {"package": "--help"}),
            ("tinytex", {"after": ["missing"]}),
            ("tinytex", {"install": "quarto install tinytex"}),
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

    def test_plan_pins_source_and_only_requests_read_only_inventory(self):
        source = declaration()
        commit = "a" * 40
        with patch.object(remote.git_state, "git", side_effect=[
                "", commit, json.dumps(source), f"100755 blob {'b' * 40}\ttools/setup.sh"]) as git, \
                patch.object(toolchain_plan, "script_digest", return_value="c" * 64), \
                patch.object(remote, "ask", return_value={"requirements": [], "uncertainties": [], "conflicts": []}) as ask, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(remote.plan_declared_toolchains(Path("/project"), "second", ["book"], json_output=True), 0)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs["program"], remote.toolchain_safety.__file__)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["revision"], commit)
        self.assertEqual(plan["steps"][0]["tool"], "quarto")
        self.assertEqual(plan["steps"][0]["argv"], ["brew", "install", "--cask", "quarto"])
        self.assertEqual(plan["steps"][-1]["tool"], "tinytex")
        self.assertIn("origin", git.call_args_list[0].args)
        self.assertIn(f"{commit}:queuekeeper.json", git.call_args_list[2].args)
        self.assertIn(f"--rev {commit}", "\n".join(toolchain_plan.lines(plan)))
        self.assertIn("administrator", "\n".join(toolchain_plan.lines(plan)))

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
