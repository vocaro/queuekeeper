import host_isolation

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from queuekeeper import cli, config, detached, remote, toolchain_install, toolchain_plan, toolchain_safety as safety

COMMIT = "a" * 40


class TwoMacs(unittest.TestCase):
    """`qk remote setup --upgrade` with this Mac and `second` played by a folder each, with a stand-in Homebrew and
    admission, so that each part runs as it does on a Mac (vocaro/queuekeeper#728)."""

    # `available` holds the version Homebrew installs, and `brewed` the one it has installed.
    BREW = """\
        #!/bin/sh
        cd {root}
        new=$(cat available); old=$(cat brewed 2>/dev/null)
        case "$*" in
        "--prefix") echo {root}/brew ;;
        "install --dry-run verapdf")
            if [ "$(printf '%s\\n' "$old" "$new" | sort -V | tail -1)" = "$old" ]; then echo "Warning: verapdf $new is already installed and up-to-date."
            elif [ "$old" ]; then echo "==> Would upgrade 1 formula:"; echo "verapdf $old -> $new (9MB)"
                echo "==> Would upgrade 1 dependency for verapdf:"; echo "libshared 1.0 -> 1.1"
            else echo "==> Would install 1 formula:"; echo "verapdf $new (9MB)"; fi ;;
        "info --json=v2 --formula verapdf")
            [ "$old" ] && keg="\\"$old\\"" || keg=null
            echo "{{\\"formulae\\": [{{\\"versions\\": {{\\"stable\\": \\"$new\\"}}, \\"linked_keg\\": $keg, \\"installed\\": []}}]}}" ;;
        "uses --installed"*) echo othertool ;;
        "--cache --formula"*) shift 2; for name; do echo "{root}/cache/$name--$new"; done ;;
        "fetch --formula"*) echo "brew $*" >> log; shift 2; for name; do touch "cache/$name--$new"; done ;;
        "install verapdf") echo "brew $*" >> log; [ ! -e breaks ] || rm -f bin/other
            mkdir -p brew/bin brew/opt "brew/Cellar/verapdf/$new/bin"
            printf '#!/bin/sh\\necho veraPDF %s\\n' "$new" > "brew/Cellar/verapdf/$new/bin/verapdf"
            chmod +x "brew/Cellar/verapdf/$new/bin/verapdf"
            ln -sfn "../Cellar/verapdf/$new" brew/opt/verapdf
            ln -sfn "../Cellar/verapdf/$new/bin/verapdf" brew/bin/verapdf; echo "$new" > brewed ;;
        "list --formula --versions") [ -z "$old" ] || echo "verapdf $old" ;;
        "linkage --test"*) ;;
        *) echo "unexpected: $*" >&2; exit 9 ;;
        esac
        """
    QK = """\
        import os, sys
        command = sys.argv[sys.argv.index('--') + 1:]
        assert sys.argv[3:6] == ['admit', '--here', '--exclusive']
        with open(os.environ['LOG'], 'a') as log: print('admitted', *command, file=log)
        os.execv(command[0], command)
        """

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.tools = {
            "verapdf": {"provider": "brew", "package": "verapdf",
                        "verify": {"command": ["verapdf", "--version"], "atLeast": "1.20"}},
            "other": {"verify": {"command": ["other"]}}}
        self.macs = {host: self.mac(host) for host in ("here", "second")}

    def mac(self, name, available="1.30.4", brewed="1.28.0"):
        folder = self.root / name
        for each in ("bin", "cache", "local", "queuekeeper/bin"): (folder / each).mkdir(parents=True)
        (folder / "log").touch()
        (folder / "queuekeeper/bin/qk").write_text(textwrap.dedent(self.QK))
        (folder / "queuekeeper/queuekeeper.json").write_text("{}")
        host_isolation.executable(folder / "bin/brew", textwrap.dedent(self.BREW).format(root=folder))
        host_isolation.executable(folder / "bin/other", "#!/bin/sh\n")
        env = {"PATH": f"{folder}/local:{folder}/brew/bin:{folder}/bin:{Path(sys.executable).parent}:/usr/bin:/bin",
               "HOME": str(folder), "LOG": str(folder / "log"), "QUEUEKEEPER_CHECKOUTS_DIR": str(folder),
               "HEAVY_SLOT_DIR": str(folder / "slots")}
        self.macs = {**getattr(self, "macs", {}), name: env}
        self.brewed(name, available, brewed)
        return env

    def brewed(self, name, available, brewed):
        """Have Homebrew on the Mac hold brewed, and install available from now on."""
        folder = self.root / name
        if brewed:
            (folder / "available").write_text(brewed)
            subprocess.run([folder / "bin/brew", "install", "verapdf"], env=self.macs[name], check=True)
        (folder / "available").write_text(available)
        (folder / "log").write_text("")

    def log(self, name):
        return (self.root / name / "log").read_text().splitlines()

    def upgrade(self, *words):
        """(status, output, errors) of `qk remote setup --upgrade` words."""
        declared = {"book": {"tools": self.tools}}
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Demo", "toolchains": declared}))

        def ask(host, request, program, **_):
            done = subprocess.run([sys.executable, program, json.dumps(request)], env=self.macs[host], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout.splitlines()[-1])

        def run(host, command, *, data, show, **_):
            done = subprocess.run(command, env=self.macs[host], input=data, capture_output=True)
            for line in done.stderr.decode().splitlines(): show(line)
            return done.returncode, done.stdout

        with contextlib.ExitStack() as stack:
            for target, name, options in (
                    (toolchain_plan, "committed", {"return_value": ("Demo", COMMIT, declared)}),
                    (toolchain_plan.git_state, "git", {"return_value": COMMIT}),
                    (config, "TOOLKIT_ROOT", {"new": self.root / "here/queuekeeper"}),
                    (remote, "settings_here", {"return_value": {"labels": [], "takes": {}, "excludes": {}}}),
                    (remote, "capacity_there", {"return_value": {"labels": [], "takes": {}, "excludes": {}}}),
                    (remote.farm, "destinations", {"return_value": ("second",)}),
                    (remote.farm, "named", {"side_effect": lambda host: host}),
                    (remote, "ask", {"side_effect": ask}), (detached, "run", {"side_effect": run})):
                stack.enter_context(patch.object(target, name, **options))
            stack.enter_context(patch.dict(os.environ, self.macs["here"]))
            said = stack.enter_context((self.root / "said").open("w+"))
            stack.enter_context(contextlib.redirect_stderr(said))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            status = cli.main(["--project", str(self.root), "remote", "setup", "--upgrade", *words])
            said.seek(0)
            return status, output.getvalue(), said.read()

    def test_the_plan_shows_each_macs_changes_and_changes_nothing(self):
        self.brewed("second", "1.30.4", "1.30.4")
        status, output, said = self.upgrade()
        self.assertEqual(status, 0, (output, said))
        for line in ("  book: compared on this Mac, second", "    not compared, as the check asks for no version: other",
                     "book/verapdf differs: this Mac 1.28.0, second 1.30.4",
                     "  this Mac: upgrade verapdf 1.28.0 -> 1.30.4, libshared 1.0 -> 1.1; "
                     "installed packages that use what is upgraded: othertool",
                     "  second: nothing to change",
                     "  then every Mac has 1.30.4. Homebrew installs only its current version, so no other can be chosen"):
            self.assertIn(line, output.splitlines())
        self.assertTrue(output.splitlines()[-1].endswith(
            f"qk remote setup --upgrade --toolchain book --rev {COMMIT} --allow-shared-changes"), output)
        self.assertEqual((self.log("here"), self.log("second")), ([], []))

    def test_an_approved_upgrade_brings_every_mac_that_is_behind_to_one_version(self):
        self.brewed("second", "1.30.4", "1.29.0")
        status, output, said = self.upgrade("--toolchain", "book", "--allow-shared-changes")
        self.assertEqual(status, 0, (output, said))
        self.assertIn("book/verapdf: 1.30.4 on every Mac", output)
        self.assertIn("book: verapdf: ok (upgraded)", output)
        for name in ("here", "second"):
            self.assertEqual(self.log(name), ["brew fetch --formula verapdf libshared",
                                              "admitted ./install-toolchain Demo/book: verapdf", "brew install verapdf"])
        status, output, _ = self.upgrade()
        self.assertEqual(status, 0)
        self.assertIn("No tool compared differs between the Macs.", output)

    def test_a_copy_that_hides_homebrews_is_named_before_and_after(self):
        # As veraPDF was: installed by hand in a folder ahead of Homebrew's.
        self.brewed("second", "1.30.4", "1.30.4")
        ran = self.root / "here/local/verapdf"
        host_isolation.executable(ran, "#!/bin/sh\necho veraPDF 1.28.0\n")
        status, output, _ = self.upgrade("--toolchain", "book", "--allow-shared-changes")
        self.assertEqual(status, 1)
        copy = self.root / "here/brew/opt/verapdf/bin"
        self.assertIn(f"this Mac: {ran} runs in place of Homebrew's {copy / 'verapdf'}. Remove or rename it, or list {copy} "
                      "in the toolchain's `paths`", output)
        self.assertEqual(self.log("here"), [])
        # An upgrade that finds one only afterwards fails, though the hidden copy passes the check.
        plan = {"project": "Demo", "revision": COMMIT, "toolchains": {"book": {"tools": self.tools}}, "steps": [
            {"label": "book", "tool": name, **tool, "argv": ["brew", "install", name], "upgrade": name == "verapdf"}
            for name, tool in self.tools.items()]}
        with contextlib.redirect_stderr((self.root / "said").open("w")) as errors, contextlib.closing(errors):
            result = toolchain_install.execute(plan, {}, self.macs["here"], toolchains=remote.toolchains, safety=safety,
                                               approved=True)
        verapdf = result["toolchains"]["book"]["verapdf"]
        self.assertEqual((result["passed"], verapdf["action"]), (False, "failed"))
        self.assertIn(f"{ran} runs in place of", verapdf["detail"])

    def test_a_hand_installed_copy_is_named_before_homebrew_has_the_package(self):
        env = self.mac("third", brewed=None)
        step = {"provider": "brew", "package": "verapdf", **self.tools["verapdf"]}
        folder = self.root / "third"
        self.assertEqual(safety.hidden(step, str(folder / "local/verapdf"), env),
                         {"ran": str(folder / "local/verapdf"), "copy": str(folder / "brew/bin/verapdf")})
        self.assertIsNone(safety.hidden(step, "/usr/bin/verapdf", env))

    def test_versions_that_cannot_be_made_equal_say_why_and_nothing_is_upgraded(self):
        approved = ("--toolchain", "book", "--allow-shared-changes")
        self.brewed("second", "1.30.4", "1.31.0")
        status, output, _ = self.upgrade(*approved)
        self.assertEqual(status, 1)
        self.assertIn("second keeps Homebrew's 1.31.0: Homebrew installs only its current version, 1.30.4", output)
        self.brewed("second", "1.31.0", "1.31.0")
        status, output, _ = self.upgrade(*approved)
        self.assertEqual(status, 1)
        self.assertIn("Homebrew's current version differs: this Mac 1.30.4, second 1.31.0. Run `brew update`", output)
        self.tools["verapdf"].update(provider="command", install=["install-verapdf"])
        del self.tools["verapdf"]["package"]
        status, output, _ = self.upgrade(*approved)
        self.assertEqual(status, 1)
        self.assertIn("its provider is `command`, and setup upgrades only what Homebrew installs", output)
        self.tools["verapdf"] = {**self.tools["verapdf"], "provider": "brew", "package": "verapdf", "needs": ["administrator"]}
        del self.tools["verapdf"]["install"]
        self.assertIn("its owner has to run `brew install verapdf` on the Mac (administrator)", self.upgrade(*approved)[1])
        self.assertEqual((self.log("here"), self.log("second")), ([], []))

    def test_a_break_on_one_mac_leaves_the_next_alone(self):
        self.brewed("second", "1.30.4", "1.29.0")
        (self.root / "here/breaks").touch()
        status, output, said = self.upgrade("--toolchain", "book", "--allow-shared-changes")
        self.assertEqual(status, 1)
        self.assertIn("Installing book/verapdf broke Demo/book/other", said)
        self.assertIn("Nothing was changed on second.", output)
        self.assertEqual(self.log("second"), [])

    def test_an_upgrade_installs_no_other_missing_tool(self):
        self.tools["gone"] = {"provider": "command", "verify": {"command": ["gone"]}}
        plan = {"project": "Demo", "revision": COMMIT, "toolchains": {"book": {"tools": self.tools}}, "steps": [
            {"label": "book", "tool": name, **tool, "argv": ["touch", str(self.root / "ran")], "upgrade": name == "verapdf"}
            for name, tool in self.tools.items()]}
        plan["steps"][0]["argv"] = ["brew", "install", "verapdf"]
        with (self.root / "said").open("w") as said, contextlib.redirect_stderr(said):
            fetched = toolchain_install.fetch(plan, self.macs["here"], toolchains=remote.toolchains, safety=safety, approved=True)
            result = toolchain_install.execute(plan, {}, self.macs["here"], toolchains=remote.toolchains, safety=safety,
                                               approved=True, fetched=fetched["fetched"])
        self.assertEqual(fetched["installs"], ["book/verapdf"])
        self.assertEqual({name: tool["action"] for name, tool in result["toolchains"]["book"].items()},
                         {"verapdf": "upgraded", "other": "already verified", "gone": "left"})
        self.assertFalse((self.root / "ran").exists())

    def test_approval_names_the_toolchains_and_other_modes_are_refused(self):
        for words, why in ((["--allow-shared-changes"], "name them with --toolchain"), (["--check"], "omit --check"),
                           (["--host", "here"], "omit --check, --plan, --json, --host")):
            with self.subTest(words=words):
                status, _, said = self.upgrade(*words)
                self.assertNotEqual(status, 0)
                self.assertIn(why, said)
        self.assertEqual((self.log("here"), self.log("second")), ([], []))


if __name__ == "__main__":
    unittest.main()
