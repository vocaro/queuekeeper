"""The setup script (tools/install-checkout.py), run as a process with a home, a user site, a PATH and an admission
namespace of the test's: the script writes its Mac's CPU limit, and the host's limits file is never a test's."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper.checkout import source_paths
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import resources

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/install-checkout.py"


class Setup(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.local = self.home / ".local/bin"
        self.local.mkdir(parents=True)
        self.path = [self.local]
        # The namespace whose limits file the script writes: without it the script would write the host's, which is
        # found by the account and not by HOME.
        self.slots = self.home / "slots"
        self.limits = self.slots / resources.LIMITS

    def python(self, *arguments, **overrides):
        environment = {"HOME": str(self.home), "PYTHONUSERBASE": str(self.home / "userbase"),
                       "PATH": os.pathsep.join([*map(str, self.path), "/usr/bin", "/bin"]),
                       "HEAVY_SLOT_DIR": str(self.slots), **overrides}
        return subprocess.run([sys.executable, *arguments], cwd=self.home, capture_output=True, text=True, env=environment,
                              timeout=host_isolation.stretched(60))

    def run_script(self, *arguments, **overrides):
        return self.python(str(SCRIPT), *arguments, **overrides)

    def package(self):
        found = list((self.home / "userbase").rglob("queuekeeper.pth"))
        return found[0].read_text() if found else None

    def test_it_puts_qk_on_the_path_and_the_package_on_the_import_path(self):
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.package(), "".join(f"{path}\n" for path in source_paths(ROOT)))
        command = self.local / "qk"
        self.assertTrue(os.access(command, os.X_OK))
        # The first line says it worked; each change is said in words, with its path; the last names the next step
        # (vocaro/queuekeeper#359).
        self.assertTrue(done.stdout.startswith(f"Queuekeeper is installed from {ROOT}.\n"), done.stdout)
        self.assertIn(f"`qk` command: {command} now runs this checkout with {sys.executable}.", done.stdout)
        self.assertIn(f"Python package: {sys.executable} now imports the queuekeeper package from this checkout",
                      done.stdout)
        self.assertIn(f"{next((self.home / 'userbase').rglob('queuekeeper.pth'))} names the folders", done.stdout)
        self.assertTrue(done.stdout.rstrip().splitlines()[-1].startswith("Next: run `qk --help`"), done.stdout)
        self.assertIn(str(ROOT / "doc/user_guide.md"), done.stdout)
        self.assertNotIn("is not on the PATH", done.stdout)
        self.assertEqual(done.stderr, "")
        self.assertEqual(self.run_script("--check").returncode, 0)

    def test_another_python_can_install_check_and_remove_its_imports_without_replacing_qk(self):
        # A Python upgrade can give project scripts a different user site from the one that installed qk (#351).
        self.assertEqual(self.run_script().returncode, 0)
        command = self.local / "qk"
        before = command.stat().st_ino, command.read_bytes(), self.package()
        other = {"PYTHONUSERBASE": str(self.home / "other"), "HEAVY_SLOT_DIR": str(self.home / "unused")}
        missing = self.run_script("--check", "--imports-only", **other)
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn(sys.executable, missing.stdout)
        self.assertIn("missing", missing.stdout)
        self.assertIn("--imports-only", missing.stdout)
        installed = self.run_script("--imports-only", **other)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(self.run_script("--imports-only", "--check", **other).returncode, 0)
        # A fresh process outside the checkout, without the installer's sys.path or a PYTHONPATH.
        imported = self.python("-c", "import queuekeeper, queuekeeper_apple; "
                               "print(queuekeeper.__file__); print(queuekeeper_apple.__file__)", **other)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(imported.stdout.splitlines(), [str(ROOT / "src/python/queuekeeper/__init__.py"),
                                                        str(ROOT / "plugins/apple/src/queuekeeper_apple/__init__.py")])
        self.assertEqual(self.run_script("--imports-only", "--remove", **other).returncode, 0)
        self.assertEqual(self.run_script("--imports-only", "--check", **other).returncode, 1)
        self.assertFalse(list((self.home / "other").rglob("queuekeeper.pth")))
        self.assertFalse((self.home / "unused" / resources.LIMITS).exists())
        self.assertEqual((command.stat().st_ino, command.read_bytes(), self.package()), before)

    def test_imports_only_needs_no_command_and_checks_the_user_site(self):
        self.path = []
        self.assertEqual(self.run_script("--imports-only").returncode, 0)
        self.assertFalse((self.local / "qk").exists())
        self.assertFalse(self.limits.exists())
        self.assertEqual(self.run_script("--check", "--imports-only").returncode, 0)
        self.assertEqual(self.run_script("--check").returncode, 1)
        package = next((self.home / "userbase").rglob("queuekeeper.pth"))
        package.write_text("/another/checkout/src/python\n")
        self.assertEqual(self.run_script("--check", "--imports-only").returncode, 1)

    def test_a_disabled_user_site_cannot_supply_imports_but_qk_still_installs(self):
        disabled = {"PYTHONNOUSERSITE": "1"}
        refused = self.run_script("--imports-only", **disabled)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("disabled", refused.stderr)
        self.assertIsNone(self.package())
        self.assertFalse((self.local / "qk").exists())
        done = self.run_script(**disabled)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("disabled", done.stdout)
        self.assertTrue((self.local / "qk").exists())
        self.assertIsNone(self.package())
        self.assertEqual(self.run_script("--imports-only").returncode, 0)
        for arguments in (["--check"], ["--check", "--imports-only"]):
            checked = self.run_script(*arguments, **disabled)
            self.assertEqual(checked.returncode, 1)
            self.assertIn("disabled", checked.stdout)
        self.assertEqual(self.run_script("--imports-only", "--remove", **disabled).returncode, 1)
        self.assertEqual(self.run_script("--remove", **disabled).returncode, 0)
        self.assertFalse((self.local / "qk").exists())
        self.assertIsNotNone(self.package())

    def test_the_command_runs_this_checkout_with_the_python_that_installed_it_from_any_folder(self):
        self.run_script()
        # A PATH with no python3 at all: the command names its interpreter itself.
        ran = subprocess.run([str(self.local / "qk"), "--version"], capture_output=True, text=True, cwd=self.home,
                             env=host_isolation.reduced(HOME=str(self.home), PATH="/usr/bin:/bin"),
                             timeout=host_isolation.stretched(60))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertRegex(ran.stdout, r"\d+\.\d+")
        text = (self.local / "qk").read_text()
        self.assertIn(sys.executable, text)
        self.assertIn(f"home={ROOT}\n", text)

    def test_a_shell_finds_the_installed_qk_on_the_path_and_runs_its_help(self):
        # As a reader of the Install section types it: by name, found on the PATH (vocaro/queuekeeper#39).
        self.run_script()
        ran = subprocess.run(["/bin/zsh", "-fc", "qk --help"], capture_output=True, text=True, cwd=self.home,
                             env=host_isolation.reduced(HOME=str(self.home), PATH=f"{self.local}:/usr/bin:/bin"),
                             timeout=host_isolation.stretched(60))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        for command in ("land", "queue", "docs", "visibility"):
            self.assertIn(command, ran.stdout)

    def test_the_first_writable_folder_on_the_path_is_used_and_one_that_is_not_on_it_is_said(self):
        other = self.home / "bin"
        other.mkdir()
        self.path = [other]
        done = self.run_script()
        self.assertTrue((other / "qk").is_file(), done.stdout)
        self.assertFalse((self.local / "qk").exists())
        shutil.rmtree(other)
        self.path = []
        done = self.run_script()
        self.assertEqual(done.returncode, 0)
        self.assertTrue((self.local / "qk").is_file())
        self.assertTrue(done.stdout.startswith("Queuekeeper is installed from "), done.stdout)
        self.assertIn(f"{self.local} is not on the PATH yet", done.stdout)
        self.assertIn(f'Next: add {self.local} to the PATH by adding this line to ~/.zshrc, then open a new shell:\n'
                      f'    export PATH="{self.local}:$PATH"\nThen run `qk --help`', done.stdout)
        self.assertEqual(self.run_script("--check").returncode, 1)

    def test_a_folder_can_be_named(self):
        named = self.home / "tools"
        self.path.append(named)
        done = self.run_script("--bin", str(named))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((named / "qk").is_file())
        self.assertEqual(self.run_script("--check", "--bin", str(named)).returncode, 0)
        self.assertEqual(self.run_script("--check").returncode, 1)
        self.assertEqual(self.run_script("--remove", "--bin", str(named)).returncode, 0)
        self.assertFalse((named / "qk").exists())

    def test_a_qk_it_did_not_write_is_left_alone_and_reported(self):
        theirs = self.local / "qk"
        theirs.write_text("#!/bin/sh\necho another qk\n")
        done = self.run_script()
        self.assertEqual(done.returncode, 1)
        self.assertTrue(done.stderr.startswith(f"queuekeeper: installing failed: {theirs} is a command this script did "
                                               f"not write, so it is left as it is"), done.stderr)
        self.assertIn("Remove it, or name another folder for `qk` with --bin DIR, then run this script again.",
                      done.stderr)
        self.assertNotIn("is installed", done.stdout + done.stderr)
        self.assertEqual(theirs.read_text(), "#!/bin/sh\necho another qk\n")
        self.assertIsNotNone(self.package())  # the package is still made importable
        done = self.run_script("--remove")
        self.assertIn(f"left {theirs}, which this script did not write", done.stdout)
        self.assertTrue(theirs.exists())
        theirs.unlink()
        os.symlink("/bin/echo", theirs)
        self.assertEqual(self.run_script().returncode, 1)
        self.assertTrue(theirs.is_symlink())

    def test_its_own_command_is_replaced_checked_and_removed(self):
        self.run_script()
        command = self.local / "qk"
        command.write_text(command.read_text().replace(str(ROOT), "/another/checkout"))
        done = self.run_script("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("runs something else", done.stdout)
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.run_script("--check").returncode, 0)
        done = self.run_script("--remove")
        self.assertEqual(done.returncode, 0)
        self.assertFalse(command.exists())
        self.assertIsNone(self.package())
        done = self.run_script("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("missing", done.stdout)

    def test_it_gives_the_mac_it_runs_on_a_cpu_limit_below_the_default(self):
        # The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): 70% for the Mac setup runs on, and a default of
        # 90% for a Mac that is added, which no file has to say.
        self.assertFalse(self.limits.exists())
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.limits.read_text()), {"busyLimit": 70})
        self.assertIn("CPU limit: Queuekeeper now runs one build or test at a time on this Mac once its CPU is 70% "
                      "busy, leaving room for your own work. A Mac you add later with `qk farm add` uses 90%. To "
                      f"change it, set busyLimit in {self.limits}.", done.stdout)
        checked = self.run_script("--check")
        self.assertEqual(checked.returncode, 0, checked.stdout)
        self.assertIn(f"{self.limits}: this Mac's CPU limit is 70% (set in {self.limits})", checked.stdout)
        # Removing the install leaves the Mac's setting.
        self.assertEqual(self.run_script("--remove").returncode, 0)
        self.assertEqual(json.loads(self.limits.read_text()), {"busyLimit": 70})

    def test_a_limits_file_that_sets_the_cpu_limit_is_never_changed(self):
        self.slots.mkdir()
        for text in ('{"busyLimit": 90}', '{"busyLimit":   55.5,\n "slots": 4}', '{"busyLimit": {"perCore": 4}}'):
            self.limits.write_text(text)
            done = self.run_script()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.limits.read_text(), text)
            self.assertIn("CPU limit: left at ", done.stdout)
            self.assertIn(f"which busyLimit in {self.limits} sets already", done.stdout)
        self.assertEqual([path.name for path in self.slots.iterdir()], [resources.LIMITS])

    def test_a_limits_file_without_a_cpu_limit_gains_it_and_keeps_its_other_limits(self):
        self.slots.mkdir()
        self.limits.write_text('{"slots": 4, "slotsMax": {"perCore": 0.5}}')
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.limits.read_text()), {"slots": 4, "slotsMax": {"perCore": 0.5}, "busyLimit": 70})
        # No key but busyLimit is ever added: an older copy of the toolkit refuses a file with a key it does not know.
        self.assertEqual(set(json.loads(self.limits.read_text())) - {"slots", "slotsMax"}, {"busyLimit"})
        self.assertEqual([path.name for path in self.slots.iterdir()], [resources.LIMITS])

    def test_a_limits_file_admission_cannot_read_is_left_and_reported(self):
        self.slots.mkdir()
        for text, said in (("{not json", "is not JSON"), ('{"loadLimit": 7.5}', "names loadLimit"), ("[70]", "holds no JSON object")):
            self.limits.write_text(text)
            done = self.run_script()
            self.assertEqual(done.returncode, 1, text)
            self.assertTrue(done.stderr.startswith(f"queuekeeper: installed from {ROOT}, but this Mac's CPU limit is "
                                                   "not set: Invalid resource limits:"), done.stderr)
            self.assertIn(f"CPU limit: not set, since {self.limits} cannot be read or written. Queuekeeper runs "
                          "nothing on this Mac until that file is fixed", done.stderr)
            self.assertIn(said, done.stderr)
            self.assertEqual(self.limits.read_text(), text)
            # The command and the package are installed all the same.
            self.assertTrue((self.local / "qk").is_file())
            self.assertIn("Invalid resource limits", self.run_script("--check").stdout)

    def test_its_update_advice_follows_the_release_the_checkout_is_at(self):
        """The install steps check out a release's tag, which a `git pull` cannot update (vocaro/queuekeeper#351)."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("install_checkout", SCRIPT)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        checkout = self.home / "queuekeeper"
        environment = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
                       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        def git(*arguments):
            subprocess.run(["git", "-C", str(checkout), *arguments], check=True, capture_output=True, env=environment)
        checkout.mkdir()
        git("init", "-q", "-b", "main")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty", "-m", "One")
        git("tag", "v1.1.0")
        self.assertIn("`git pull --ff-only` in it updates it", script.update_advice(checkout))
        git("checkout", "-q", "--detach", "v1.1.0")
        advice = script.update_advice(checkout)
        self.assertIn("It is the release v1.1.0", advice)
        self.assertIn("`git fetch --tags`", advice)
        self.assertNotIn("git pull", advice)

    def test_a_mistaken_command_line_prints_the_usage(self):
        for arguments in (["--nope"], ["--check", "--remove"], ["--bin"], ["--imports-only", "--bin", "dir"],
                          ["--imports-only", "--check", "--remove"], ["--imports-only", "--imports-only"]):
            done = self.run_script(*arguments)
            self.assertEqual(done.returncode, 2, arguments)
            self.assertIn("python3 tools/install-checkout.py --check", done.stderr)


if __name__ == "__main__":
    unittest.main()
