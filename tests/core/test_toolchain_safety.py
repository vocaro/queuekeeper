import host_isolation

import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from queuekeeper import toolchain_install, toolchain_safety as safety, toolchains


UPGRADE = """\
rust 1.95 is not installed
==> Would install 1 formula:
rust 1.100.1 (90MB)
==> Downloading https://example.invalid/manifest
Already downloaded: /cache/manifest.json
==> Would install 1 dependency for rust:
libpsl 0.23.3
==> Would upgrade 2 dependencies for rust:
llhttp      9.4.0   -> 9.5.0
libnghttp2  1.70.0  -> 1.72.0 (1.2MB)
"""


def tool(name, **settings):
    return {"verify": {"command": [name, "--version"]}, **settings}


def snapshot(*requirements, uncertainties=(), common=()):
    return {"requirements": [{"project": project, "revision": "commit", "label": label, "selected": selected,
                              "declaration": {"tools": tools}} for project, label, tools, selected in requirements],
            "uncertainties": list(uncertainties), "common": list(common)}


class Previews(unittest.TestCase):
    """What Homebrew says it would do, without Homebrew: brew is a stand-in throughout."""

    def brew(self, answer, status=0, uses="node rust\n"):
        def run(args, env):
            self.asked.append(args)
            if args[0] == "uses": return subprocess.CompletedProcess(args, 0, uses, "")
            return subprocess.CompletedProcess(args, status, answer, "")
        self.asked = []
        return run

    def test_only_upgraded_packages_count_and_an_unknown_answer_is_never_read_as_none(self):
        self.assertEqual(safety.upgrades_in(UPGRADE), [{"name": "llhttp", "from": "9.4.0", "to": "9.5.0"},
                                                       {"name": "libnghttp2", "from": "1.70.0", "to": "1.72.0"}])
        self.assertEqual(safety.upgrades_in("==> Would install 1 formula:\ngradle 9.9 (141MB)\n"), [])
        self.assertEqual(safety.upgrades_in("Warning: uv 1.2 is already installed and up-to-date.\n"), [])
        self.assertEqual(safety.upgrades_in("==> Would upgrade 1 cask:\nquarto\n"), [{"name": "quarto", "from": None, "to": None}])
        self.assertEqual([each["name"] for each in safety.upgrades_in(
            "==> Would upgrade 1 formula:\nx 1 -> 2\n==> Reinstalling 2 dependents with broken linkage from source:\na, b\n")],
            ["x", "a", "b"])
        for answer in ("", "Something else\n", "==> Would replace 1 formula:\nnode\n",
                       "==> Would upgrade 1 formula:\n  odd -> \n"):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                safety.upgrades_in(answer)

    def test_common_tools_review_homebrew_changes_before_installing_anything(self):
        inventory = subprocess.CompletedProcess([], 0, '{"formulae":[{"installed":[]}]}', "")
        # Homebrew's preview from a Mac that lacks all three.
        fresh = "==> Would install 3 formulae:\nuv shellcheck xcodegen\n"
        for preview, approved, runs in ((fresh, False, True), (UPGRADE, False, False), (UPGRADE, True, True),
                                        ("", False, False)):
            with self.subTest(preview=preview, approved=approved), \
                    patch.object(safety, "brew", side_effect=[inventory] * 3 + [subprocess.CompletedProcess([], 0, preview, "")]), \
                    patch.object(subprocess, "call", return_value=0) as install:
                names = ["uv", "shellcheck", "xcodegen"]
                if runs:
                    self.assertEqual(safety.common_tools(names, approved), 0)
                    self.assertEqual(install.call_args.args[0], ["brew", "install", *names])
                else:
                    with self.assertRaises(SystemExit): safety.common_tools(names, approved)
                    install.assert_not_called()

    def test_what_an_install_would_download_is_named_by_kind(self):
        step = {"label": "rust", "tool": "rustc", "provider": "brew", "argv": ["brew", "install", "rust"]}
        self.assertEqual(safety.downloads(step, {}, run=self.brew(UPGRADE)),
                         [["--formula", "rust", "libpsl", "llhttp", "libnghttp2"]])
        self.assertEqual(safety.downloads(step, {}, run=self.brew("Warning: rust 1 is already installed\n")), [])
        cask = {**step, "provider": "brew-cask", "argv": ["brew", "install", "--cask", "quarto"]}
        self.assertEqual(safety.downloads(cask, {}, run=self.brew(
            "==> Would install 1 cask:\nquarto\n==> Would install 2 dependencies for quarto:\na b\n")),
            [["--cask", "quarto"], ["a", "b"]])
        for answer in ("", "Something else\n"):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                safety.downloads(step, {}, run=self.brew(answer))
        run = lambda args, env: subprocess.CompletedProcess(args, 0, "/cache/a--1\n", "Warning: b has no bottle")
        self.assertEqual(safety.cached([["--formula", "a"]], {}, run=run), ["/cache/a--1"])
        with self.assertRaisesRegex(ValueError, "b has no bottle"): safety.cached([["--formula", "a", "b"]], {}, run=run)

    def test_an_upgrade_needs_approval_and_names_who_uses_it_and_a_plain_install_does_not(self):
        step = {"label": "rust", "tool": "rustc", "provider": "brew", "argv": ["brew", "install", "rust"]}
        asked = safety.approval(snapshot(), step, {}, run=self.brew(UPGRADE))
        self.assertEqual(self.asked[0], ["install", "--dry-run", "rust"])
        self.assertEqual(asked["dependents"], ["node", "rust"])
        said = safety.explain(asked)
        for part in ("llhttp 9.4.0 -> 9.5.0", "libnghttp2 1.70.0 -> 1.72.0", "node, rust"): self.assertIn(part, said)
        self.assertIsNone(safety.approval(snapshot(), step, {}, run=self.brew("==> Would install 1 formula:\nrust 1\n")))
        asked = safety.approval(snapshot(), step, {}, run=self.brew("Error: no formula", status=1))
        self.assertIn("did not say what it would change: Error: no formula", safety.explain(asked))

    def test_a_command_a_script_and_an_unreadable_project_need_approval_and_a_download_does_not(self):
        plain = self.brew("==> Would install 1 formula:\nrust 1\n")
        steps = {provider: {"label": "a", "tool": "b", "provider": provider, "argv": ["brew", "install", "b"]}
                 for provider in ("brew", "command", "script", "download")}
        needs = lambda unread: {provider for provider, step in steps.items()
                                if safety.approval(snapshot(uncertainties=unread), step, {}, run=plain)}
        self.assertEqual(needs([]), {"command", "script"})
        self.assertEqual(needs(["/repo: broken"]), {"brew", "command", "script"})

    def test_linkage_runs_without_turning_homebrews_developer_mode_on(self):
        with patch.object(safety.subprocess, "run") as run:
            safety.brew(["linkage", "--test", "node"], {})
            self.assertEqual(run.call_args.kwargs["env"]["HOMEBREW_DEVELOPER"], "1")
            safety.brew(["uses", "node"], {})
            self.assertNotIn("HOMEBREW_DEVELOPER", run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["HOMEBREW_NO_INSTALL_CLEANUP"], "1")


    def test_a_break_shows_in_a_package_whose_linkage_already_fails(self):
        said = ("==> Checking node linkage\nMissing libraries:\n  liba.dylib (a)\nUndeclared dependencies with linkage:\n"
                "  icu4c@78\n==> Checking git linkage\n")
        run = lambda args, env, timeout: subprocess.CompletedProcess(args, 1, said, "")
        self.assertEqual(safety.linked(["node", "git"], {}, run), {"node": ["liba.dylib (a)"], "git": []})
        # Without the headings, each is asked about alone.
        run = lambda args, env, timeout: subprocess.CompletedProcess(args, 1, "Missing libraries:\n  " + args[-1], "")
        self.assertEqual(safety.linked(["node", "git"], {}, run), {"node": ["node"], "git": ["git"]})
        state = lambda **found: {"tools": {}, "versions": {"node": ["26"]}, "linked": found}
        self.assertEqual(safety.broken(state(node=["a"]), state(node=["a"])), [])
        self.assertEqual(safety.broken(state(node=["a"]), state(node=["a", "b"]))[0]["verdict"], "cannot find b")


class Conflicts(unittest.TestCase):
    def test_only_another_download_in_the_same_place_is_refused(self):
        mine = tool("cmake", provider="download", sha256="a" * 64, directory="/opt/cmake-4")
        step = {"label": "build", "tool": "cmake", **mine}
        for directory, digest, refused in (("/opt/cmake-4", "a" * 64, False), ("/opt/cmake-4", "b" * 64, True),
                                           ("/opt/cmake-4/inner", "a" * 64, True), ("/opt/cmake-3", "b" * 64, False)):
            other = {"cmake": tool("cmake", provider="download", sha256=digest, directory=directory)}
            with self.subTest(directory=directory, digest=digest):
                found = safety.conflicts(snapshot(("one", "build", {"cmake": mine}, True), ("two", "make", other, False)), step)
                self.assertEqual(bool(found), refused)
                if refused: self.assertIn("two/make/cmake", found[0])
        self.assertEqual(safety.conflicts(snapshot(("two", "make", {"cmake": tool("cmake")}, False)),
                                          {**step, "provider": "script"}), [])


    def test_two_versions_of_one_command_in_one_place_are_refused_and_apart_they_are_not(self):
        verify = lambda **rule: {"verify": {"command": ["cmake", "--version"], **rule}}
        def found(mine, theirs, paths=()):
            step = {"label": "build", "tool": "cmake", "provider": "brew", **mine}
            held = snapshot(("one", "build", {"cmake": mine}, True), ("two", "make", {"cmake": theirs}, False))
            held["requirements"][1]["declaration"]["paths"] = list(paths)
            return safety.conflicts(held, step)
        self.assertIn("two/make/cmake needs version 4.3.2 of cmake in the same place, and this one version 4.5",
                      found(verify(version="4.5"), verify(version="4.3.2"))[0])
        self.assertTrue(found(verify(atLeast="4.4"), verify(version="4.3.2")))
        self.assertEqual(found(verify(version="4.5"), verify(version="4.3.2"), ["/opt/cmake-4.3.2/bin"]), [])
        for mine, theirs in ((verify(version="4"), verify(version="4.3.2")), (verify(atLeast="4.3"), verify(version="4")),
                             (verify(atLeast="3"), verify(atLeast="4")), (verify(), verify(version="4.3.2"))):
            with self.subTest(mine=mine, theirs=theirs): self.assertEqual(found(mine, theirs), [])


class Inventory(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.env = {"QUEUEKEEPER_CHECKOUTS_DIR": str(self.root), "HEAVY_SLOT_DIR": str(self.root / "records"),
                    "PATH": f"{self.root / 'bin'}:/usr/bin:/bin"}
        self.plan = {"project": "one", "revision": "reviewed", "toolchains": {"rust": {"tools": {"rust": tool("rust")}}},
                     "steps": [], "known": []}

    def checkout(self, name, source, landed=True):
        folder = self.root / name
        git = lambda *args: subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                            *args], check=True, capture_output=True)
        folder.mkdir()
        git("init", "-q")
        (folder / "queuekeeper.json").write_text(source)
        git("add", "queuekeeper.json")
        git("commit", "-qm", "configuration")
        if landed: git("update-ref", "refs/remotes/origin/main", "HEAD")
        return folder

    def test_landed_declarations_count_once_and_a_branch_never(self):
        node = {"node": {"tools": {"node": tool("node")}}}
        self.checkout("two", json.dumps({"name": "two", "toolchains": node}))
        self.checkout("three", json.dumps({"name": "three", "toolchains": node}))
        self.checkout("branch-only", json.dumps({"name": "four", "toolchains": node}), landed=False)
        self.checkout("other-tool", json.dumps({"name": "five"}))
        fresher = {"node": {"tools": {"node": tool("node", after=[])}}}
        self.plan["known"] = [{"project": "two", "revision": "sent", "toolchains": fresher},
                              {"project": "one", "revision": "landed", "toolchains": {
                                  "rust": {"tools": {"old": tool("old")}}, "docs": {"tools": {"doc": tool("doc")}}}}]
        found = safety.discover(self.plan, self.env)
        self.assertEqual(found["uncertainties"], [])
        self.assertEqual({(item["project"], item["label"], item["selected"]) for item in found["requirements"]},
                         {("one", "rust", True), ("one", "docs", False), ("two", "node", False), ("three", "node", False)})
        by_project = {item["project"]: item for item in found["requirements"]}
        self.assertEqual(by_project["two"]["revision"], "sent")
        self.assertIn("rust", found["requirements"][0]["declaration"]["tools"])

    def test_an_unreadable_landed_configuration_is_named(self):
        self.checkout("broken", "{")
        found = safety.discover(self.plan, self.env)
        self.assertIn(str(self.root / "broken"), found["uncertainties"][0])
        self.env["QUEUEKEEPER_CHECKOUTS_DIR"] = str(self.root / "absent")
        self.assertIn("unavailable", safety.discover(self.plan, self.env)["uncertainties"][0])

    def test_the_report_asks_only_about_steps_that_may_run(self):
        (self.root / "download").mkdir()
        steps = {"rust": {"provider": "brew", "argv": ["brew", "install", "rust"]},
                 "held": {"provider": "script", "argv": ["./x"]},
                 "owner": {"provider": "script", "argv": ["./x"], "needs": ["administrator"]},
                 "kept": {"provider": "download", "directory": str(self.root / "download"), "sha256": "a"},
                 "stale": {"provider": "download", "directory": str(self.root / "download"), "sha256": "a"}}
        entry = {"tools": {name: tool(name) for name in steps}}
        self.plan.update(toolchains={"rust": entry}, steps=[{"label": "rust", "tool": name, "verify": {}, **step}
                                                            for name, step in steps.items()])
        verdicts = {"rust": "ok", "held": "ok", "owner": "missing", "kept": "ok", "stale": "missing"}
        toolchains.keep("one", "reviewed", {"rust": {name: {"verdict": verdict} for name, verdict in verdicts.items()}},
                        self.root / "records/toolchains", declarations={"rust": entry})
        def refuse(*_): raise AssertionError("Homebrew was asked about a tool that passes")
        found = safety.report(self.plan, self.env, run=refuse)
        self.assertEqual(found["approvals"], [])
        self.assertEqual(len(found["conflicts"]), 1)
        self.assertIn("rust/stale: ", found["conflicts"][0])
        # With no reading, whatever could change something shared is asked about.
        (next((self.root / "records/toolchains").iterdir())).unlink()
        found = safety.report(self.plan, self.env, run=lambda args, env: subprocess.CompletedProcess(
            args, 0, UPGRADE if args[0] == "install" else "", ""))
        self.assertEqual([asked["tool"] for asked in found["approvals"]], ["rust/rust", "rust/held"])
        self.assertEqual(found["conflicts"], [])


class SharedLibrary(unittest.TestCase):
    """`brew install rust` once upgraded llhttp and left node, which no project declared, unable to start
    (vocaro/queuekeeper#528). A stand-in brew on PATH plays that Mac, so that setup runs as it does there."""

    BREW = """\
        #!/bin/sh
        cd {root}
        lib=$(cat llhttp)
        case "$1 $2" in
        "install --dry-run") echo "==> Would install 1 formula:"; echo "rust 1.100.1"
            [ $lib = 9.5 ] || {{ echo "==> Would upgrade 1 dependency for rust:"; echo "llhttp 9.4 -> 9.5"; }} ;;
        "install rust") echo 9.5 > llhttp; ln -sf /usr/bin/true bin/rustc ;;
        "uses --installed") echo node ;;
        "list --formula") echo "llhttp $lib"; echo "node 26.13.1_4" ;;
        "linkage --test") shift 2
            for name; do
                [ $# = 1 ] || echo "==> Checking $name linkage"
                [ $name = llhttp ] || [ $lib = 9.4 ] || printf 'Missing libraries:\\n  libllhttp.9.4.dylib (llhttp)\\n'
                printf 'Undeclared dependencies with linkage:\\n  icu4c@78\\n'
            done; exit 1 ;;
        *) echo "unexpected: $*" >&2; exit 9 ;;
        esac
        """

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "bin").mkdir()
        (self.root / "llhttp").write_text("9.4")
        host_isolation.executable(self.root / "bin/brew", textwrap.dedent(self.BREW).format(root=self.root))
        self.env = {"PATH": f"{self.root / 'bin'}:/usr/bin:/bin", "QUEUEKEEPER_CHECKOUTS_DIR": str(self.root),
                    "HOME": str(self.root)}
        rust = {"rust": tool("rustc", provider="brew", package="rust")}
        self.plan = {"project": "one", "revision": "abc", "toolchains": {"rust": {"tools": rust}}, "known": [], "steps": [
            {"label": "rust", "tool": "rust", **rust["rust"], "argv": ["brew", "install", "rust"]}]}

    def execute(self, **options):
        return toolchain_install.execute(self.plan, {}, self.env, toolchains=toolchains, safety=safety, **options)

    def test_the_upgrade_is_refused_until_approved_and_then_found_to_break_node(self):
        result = self.execute()
        self.assertEqual(result["toolchains"]["rust"]["rust"]["action"], "refused")
        self.assertIn("llhttp 9.4 -> 9.5. Installed packages that use them: node", result["toolchains"]["rust"]["rust"]["detail"])
        self.assertEqual((self.root / "llhttp").read_text(), "9.4")
        result = self.execute(approved=True)
        self.assertFalse(result["passed"])
        self.assertIn("broke Homebrew's node", result["error"])
        self.assertEqual(result["upgraded"], [{"name": "llhttp", "from": "9.4", "to": "9.5"}])
        self.assertEqual(result["broken"][0]["verdict"], "cannot find libllhttp.9.4.dylib (llhttp)")

    def test_setup_on_this_mac_never_replaces_the_python_that_runs_it(self):
        python = self.root / "Cellar/llhttp/9.4/bin/python3"
        with patch.object(safety.sys, "executable", str(python)):
            for host, action in (("here", "refused"), ("second", "installed")):
                with self.subTest(host=host):
                    self.plan["host"] = host
                    refused = safety.report(self.plan, self.env)["conflicts"]
                    fetched = toolchain_install.fetch(self.plan, self.env, toolchains=toolchains, safety=safety, approved=True) \
                        if host == "here" else None
                    result = self.execute(approved=True)["toolchains"]["rust"]["rust"]
                    self.assertEqual(result["action"], action)
                    self.assertEqual(bool(refused), host == "here")
                    if host == "here":
                        self.assertEqual(fetched, {"fetched": {}, "installs": []})
                        self.assertIn("it would replace Homebrew's llhttp, which runs this setup", result["detail"])
                        self.assertEqual((self.root / "llhttp").read_text(), "9.4")

    def test_an_install_that_upgrades_nothing_needs_no_approval(self):
        (self.root / "llhttp").write_text("9.5")
        result = self.execute()
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["toolchains"]["rust"]["rust"]["action"], "installed")


if __name__ == "__main__":
    unittest.main()
