"""A release that a package manager installed, with no Git checkout (queuekeeper.packaged, vocaro/queuekeeper#679): the
commit it is kept as, the copy its command runs from, and what an upgrade changes."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from host_isolation import stretched
from queuekeeper import config, copies, git_state, installed, offload_host, packaged

UPDATE = "brew upgrade queuekeeper"
FORMULA = ROOT / "packaging/homebrew/queuekeeper.rb"


def git(where, *words):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", *words],
                          capture_output=True, text=True, check=True).stdout.strip()


class Fixture(unittest.TestCase):
    """A package manager's prefix that is itself a Git repository, as /opt/homebrew is, and an account's own home."""

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.base)])
        self.home = self.base / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "HEAVY_SLOT_DIR": str(self.base / "slots"),
                                                  offload_host.PINS_DIRECTORY: str(self.base / "pins")}))
        for name in (copies.ROOT, copies.COPY, copies.INSTALLED): os.environ.pop(name, None)
        # A copy's own pruning is started apart, where no test could wait for it.
        self.enterContext(patch.object(copies, "prune_later"))
        self.prefix, self.said = self.base / "prefix", []
        self.prefix.mkdir()
        git(self.prefix, "init", "-q", "-b", "main")
        git(self.prefix, "commit", "-q", "--allow-empty", "-m", "The package manager itself")
        self.root = self.prefix / "opt/queuekeeper"
        self.root.parent.mkdir()
        self.store = offload_host.installed_store()

    def install(self, version, **files):
        """Put version's files in a folder of its own, point the moving path at it and delete the one before, as an
        upgrade does."""
        folder = self.prefix / "Cellar" / version
        (folder / "bin").mkdir(parents=True)
        shutil.copy(ROOT / "bin/qk", folder / "bin/qk")
        shutil.copytree(ROOT / "src/python", folder / "src/python", ignore=shutil.ignore_patterns("__pycache__"))
        with (folder / "src/python/queuekeeper/copies.py").open("a") as source:
            source.write("\ndef prune_later(copy, checkout):\n    pass\n")
        # Any command prints the release and the folder it runs from.
        (folder / "src/python/queuekeeper/cli.py").write_text(
            f"from pathlib import Path\ndef main(words=None):\n    print({version!r}, Path(__file__).resolve().parents[3])\n"
            "    return 0\n")
        (folder / "src/python/queuekeeper/merge_queue.py").write_text("")
        (folder / "pyproject.toml").write_text(f'[project]\nname = "queuekeeper"\nversion = "{version}"\n')
        (folder / ".gitignore").write_text("__pycache__/\n")
        for name, text in files.items(): (folder / name.replace("__", "/")).write_text(text)
        (folder / packaged.MARKER).write_text(json.dumps({"path": str(self.root), "update": UPDATE}))
        before = self.root.resolve() if self.root.is_symlink() else None
        self.root.unlink(missing_ok=True)
        self.root.symlink_to(folder)
        if before: shutil.rmtree(before)
        return folder

    def update(self):
        return packaged.update(self.root, self.said.append)

    def commit(self):
        return git(self.store, "rev-parse", "HEAD")

    def copy(self, commit):
        return self.base / "pins/queuekeeper" / commit / "queuekeeper"

    def qk(self, **variables):
        return subprocess.run([sys.executable, str(self.root / "bin/qk"), "--version"], capture_output=True, text=True,
                              cwd=self.base, env={**os.environ, **variables}, timeout=stretched(120))


class Kept(Fixture):
    def test_the_release_is_kept_as_a_commit_at_its_tag_and_the_prefixs_repository_is_left_alone(self):
        self.install("1.2.0")
        before = git(self.prefix, "rev-parse", "HEAD")
        self.assertEqual(self.update(), self.store)
        self.assertEqual(git_state.release(self.store), "v1.2.0")
        self.assertEqual(git(self.store, "config", "remote.origin.url"), packaged.ORIGIN)
        self.assertEqual(packaged.record(self.store)["commit"], self.commit())
        self.assertEqual(git(self.prefix, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.prefix, "worktree", "list").count("\n"), 0)
        # The CPU limit is said once, as the install from a checkout says it, and nothing is made again.
        self.assertEqual(len(self.said), 1)
        self.assertIn("this Mac's CPU limit is now 70%", self.said[0])
        with patch.object(packaged, "keep") as keep: self.update()
        keep.assert_not_called()
        self.assertEqual(len(self.said), 1)

    def test_the_commit_depends_on_the_releases_files_alone(self):
        folder = self.install("1.2.0")
        self.update()
        first, held = self.commit(), git(self.store, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        self.assertIn(".gitignore", held)
        self.assertNotIn(packaged.MARKER, held)
        # Another account, whose Git would change line endings, with bytecode beside the files.
        (folder / "src/python/queuekeeper/__pycache__").mkdir()
        (folder / "src/python/queuekeeper/__pycache__/cli.pyc").write_bytes(b"\0")
        with (folder / "pyproject.toml").open("a", newline="") as text: text.write("# one line\r\n")
        shutil.rmtree(self.store)
        self.update()
        changed = self.commit()
        self.assertNotEqual(changed, first)
        shutil.rmtree(self.store)
        (self.home / ".gitconfig").write_text("[core]\n\tautocrlf = input\n[user]\n\tname = Someone\n")
        self.update()
        self.assertEqual(self.commit(), changed)
        self.assertNotIn("pycache", git(self.store, "ls-tree", "-r", "--name-only", "HEAD"))

    def test_a_folder_replaced_while_it_is_read_keeps_the_release_before(self):
        self.install("1.2.0")
        self.update()
        before = self.commit()
        self.install("1.3.0")
        stamps = iter([["new"], ["new"], ["new"], ["newer"]])
        with patch.object(packaged, "stamp", lambda root: next(stamps)):
            packaged.refresh(self.store, self.said.append)
        self.assertIn("staying on the installed release v1.2.0", self.said[-1])
        self.assertIn("changed while it was read", self.said[-1])
        self.assertEqual((self.commit(), packaged.record(self.store)["version"]), (before, "1.2.0"))
        packaged.refresh(self.store, self.said.append)
        self.assertEqual(git_state.release(self.store), "v1.3.0")

    def test_with_nothing_installed_any_more_the_release_stays_without_a_word(self):
        self.install("1.2.0")
        self.update()
        said = len(self.said)
        self.root.unlink()
        packaged.refresh(self.store, self.said.append)
        self.assertEqual((git_state.release(self.store), len(self.said)), ("v1.2.0", said))


class Commands(Fixture):
    def test_the_command_runs_from_a_copy_and_an_upgrade_moves_only_the_next_one(self):
        self.install("1.2.0")
        first = self.qk()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = self.copy(self.commit())
        self.assertEqual(first.stdout.split(), ["1.2.0", str(before)])
        self.assertEqual(git(before, "status", "--porcelain"), "")
        self.assertEqual((before.parents[1] / "installed").resolve(), before)
        self.assertFalse((before.parents[1] / "current").exists())
        self.install("1.3.0")
        # What a command of the release before started keeps to its copy, whose files the upgrade did not touch.
        kept = self.qk(QUEUEKEEPER_ROOT=str(before), QUEUEKEEPER_COPY=str(before))
        self.assertEqual(kept.stdout.split(), ["1.2.0", str(before)], kept.stderr)
        after = self.qk()
        self.assertEqual(after.stdout.split(), ["1.3.0", str(self.copy(self.commit()))], after.stderr)
        self.assertEqual(after.stderr, "")

    def test_the_installed_folder_itself_is_never_run(self):
        folder = self.install("1.2.0")
        for named in (self.root, folder, self.base / "gone"):
            with self.subTest(named=named):
                result = self.qk(QUEUEKEEPER_ROOT=str(named))
                self.assertEqual(result.stdout.split(), ["1.2.0", str(self.copy(self.commit()))], result.stderr)

    def test_a_first_release_that_cannot_start_exits_70_and_a_later_one_leaves_the_one_before(self):
        broken = {"src__python__queuekeeper__merge_queue.py": "raise ImportError('no such thing')\n"}
        self.install("1.2.0", **broken)
        result = self.qk()
        self.assertEqual((result.returncode, result.stdout), (70, ""), result.stderr)
        self.assertIn("could not start, so nothing ran", result.stderr)
        self.install("1.3.0")
        works = self.qk()
        self.assertEqual(works.stdout.split()[:1], ["1.3.0"], works.stderr)
        self.install("1.4.0", **broken)
        stays = self.qk()
        self.assertEqual(stays.stdout.split()[:1], ["1.3.0"], stays.stderr)
        self.assertIn("no such thing", stays.stderr)

    def test_a_projects_launcher_finds_the_command_on_the_path_once(self):
        project = self.base / "project"
        (project / "scripts").mkdir(parents=True)
        shutil.copy(ROOT / "scripts/qk", project / "scripts/qk")
        (self.base / "bin").mkdir()
        binary = host_isolation.executable(self.base / "bin/qk", '#!/bin/sh\necho "$@"\n')
        def launch(folder, **variables):
            return subprocess.run([sys.executable, str(project / "scripts/qk"), "--version"], capture_output=True,
                                  text=True, cwd=self.base, env={**os.environ, "PATH": str(folder), **variables},
                                  timeout=stretched(60))
        found = launch(binary.parent)
        self.assertEqual((found.returncode, found.stdout.strip()), (0, f"--project {project} --version"), found.stderr)
        # A `qk` that is this launcher again, or that this launcher started, is not started by it.
        self.assertEqual(launch(binary.parent, QUEUEKEEPER_LAUNCHER_QK=str(binary)).returncode, 2)
        binary.unlink()
        binary.symlink_to(project / "scripts/qk")
        again = launch(binary.parent)
        self.assertEqual(again.returncode, 2, again.stderr)
        self.assertIn("no Queuekeeper at", again.stderr)


class Told(Fixture):
    """What the rest of Queuekeeper says and does on an installed release."""

    def setUp(self):
        super().setUp()
        self.install("1.2.0")
        self.kit = copies.newest(self.update())

    def test_a_project_that_asks_for_a_newer_release_is_told_the_package_managers_command(self):
        told = config.release_shortfall({"name": "toy", "queuekeeper": {"minimum": "1.3.0"}}, "1.2.0", self.kit)
        self.assertIn(f"`{UPDATE}`", told)
        self.assertNotIn("git -C", told)

    def test_a_newer_release_is_told_with_the_package_managers_command(self):
        for tags, words in ((["v1.2.0"], None), (["v1.2.0", "v1.10.0"], "v1.10.0 is out"), (None, None)):
            with self.subTest(tags=tags), patch.object(git_state, "remote_releases", return_value=tags):
                told = packaged.newer_release(self.kit)
                if words is None: self.assertIsNone(told)
                else: self.assertIn(words, told); self.assertIn(f"`{UPDATE}`", told)
        self.assertIsNone(packaged.newer_release(ROOT))

    def test_a_lasting_path_goes_through_the_link_an_upgrade_moves(self):
        link = self.kit.parents[1] / "installed"
        with patch.dict(os.environ, {copies.ROOT: str(self.kit), copies.COPY: str(self.kit)}):
            self.assertEqual(installed.lasting("plugins/x"), link / "plugins/x")
        with patch.object(installed.checkout, "ROOT", self.kit):
            self.assertEqual(installed.lasting("plugins/x", prepare=True), link / "plugins/x")

    def test_the_newest_installed_copy_is_never_pruned_and_an_older_one_is(self):
        old = self.kit
        self.install("1.3.0")
        self.kit = copies.newest(self.update())
        for copy in (old, self.kit): os.utime(copy.parent.with_name(f"{copy.parent.name}.ready"), (0, 0))
        copies.prune(self.store, processes=[])
        self.assertEqual((old.exists(), self.kit.exists()), (False, True))

    def test_a_farm_restart_leaves_an_installed_release_to_its_package_manager(self):
        request = {"path": offload_host.TOOLKIT_CHECKOUT}
        self.assertEqual(offload_host.update_toolkit(request, home=self.home)["state"], "release")
        checkout = self.home / offload_host.TOOLKIT_CHECKOUT
        checkout.parent.mkdir(parents=True)
        checkout.symlink_to(self.root)
        self.assertEqual(offload_host.update_toolkit(request, home=self.home)["state"], "release")
        # Negative control: a folder that no package manager marked is a checkout that is missing.
        checkout.unlink()
        checkout.mkdir()
        self.assertEqual(offload_host.update_toolkit(request, home=self.home)["state"], "missing")


class Formula(unittest.TestCase):
    """What the Homebrew formula and the code must agree on."""

    def test_it_writes_the_marker_and_installs_what_a_release_runs(self):
        text = FORMULA.read_text()
        self.assertEqual(packaged.MARKER, offload_host.INSTALLED_MARKER)
        self.assertIn(f'libexec/"{packaged.MARKER}"', text)
        left = re.search(r"%w\[([^\]]*)\]", text).group(1).split()
        for name in left: self.assertTrue((ROOT / name).exists(), f"{name}, which the formula leaves out, is gone")
        for needed in ("bin", "src", "plugins", "scripts", "schemas", "doc", "pyproject.toml", "queuekeeper-workspace.json"):
            self.assertTrue((ROOT / needed).exists(), needed)
            self.assertNotIn(needed, left)
        # Dir["*"] matches no name that starts with a dot, and without this one a copy's bytecode is a change to it.
        self.assertIn('libexec.install ".gitignore"', text)

    def test_no_file_it_installs_reads_one_it_leaves_out(self):
        named = re.compile(r"""TOOLKIT_ROOT\s*/\s*["'](?:tools|tests|assets|packaging)\b""")
        found = [path.relative_to(ROOT).as_posix() for base in ("src/python", "plugins")
                 for path in (ROOT / base).rglob("*.py") if named.search(path.read_text())]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
