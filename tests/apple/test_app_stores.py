"""The stores of kept app builds that no project names any more, and what `qk disk` does with them (app_stores.py)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # (first: keeps every test out of the host's admission)
from queuekeeper import disk, worktree_links
from queuekeeper_apple import app_builds, app_stores
from queuekeeper_apple import disk as apple_disk

DAY = 86400


def git(directory, *arguments):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.email=t@example.com", "-c", "user.name=T", *arguments],
                          check=True, capture_output=True, text=True).stdout.strip()


class Renamed(unittest.TestCase):
    """A project that was called Old, whose app store has builds, and is called New now."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / "home"
        self.development = self.home / "Development"
        self.main = self.project("project", "Old")
        self.old = git(self.main, "rev-parse", "HEAD")
        self.store = app_builds.Store("Old", self.home / apple_disk.APP_STORE)
        app_builds.ensure_source(self.main, self.store)
        for folder in ("kept/mac/abc/Demo.app", "derived/mac/Build", "logs"): (self.store.path / folder).mkdir(parents=True)
        self.store.write({"mac": []})
        (self.store.path / "lock").touch()
        (self.temp / "linked").mkdir()
        (self.temp / "linked/file").touch()
        (self.store.path / "linked").symlink_to(self.temp / "linked")
        self.commit(self.main, "New")

    def project(self, folder, name):
        main = self.development / folder
        main.mkdir(parents=True)
        git(main, "init", "-q", "-b", "main")
        self.commit(main, name)
        return main

    def commit(self, checkout, name):
        (checkout / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": name}))
        git(checkout, "add", "-A")
        git(checkout, "commit", "-q", "-m", name)

    def item(self, processes=(), days=8, development=None, critical=False):
        """The item `qk disk` lists of the store itself: the first."""
        host = disk.Host(home=self.home, development=development or self.development, now=time.time() + days * DAY,
                         min_idle=DAY, processes=list(processes), critical=critical, cutoff=0 if critical else None)
        return apple_disk.app_builds(host, disk.Usage(host.processes), disk.Sizes(measure=False))[0]

    def assert_kept(self, words, **options):
        found = self.item(**options)
        self.assertEqual(found.status, disk.KEPT, found.reason)
        self.assertIsNone(found.command)
        self.assertIn(words, found.reason)

    def assert_candidate(self):
        found = self.item()
        self.assertEqual((found.path, found.status), (str(self.store.path), disk.CANDIDATE), found.reason)
        return found

    def test_disk_delete_removes_the_store_and_its_source_worktree_through_git(self):
        found = self.assert_candidate()
        self.assertIn("no project names Old", found.reason)
        fresh = lambda category: [self.item()]
        def run(command, **options):
            self.assertEqual(command, found.command)
            # The command's own run, a week on, with no census of this Mac.
            host = disk.Host(home=self.home, development=self.development, now=time.time() + 8 * DAY, min_idle=0, processes=[])
            app_stores.remove(host, disk.Usage([]), Path(command[-1]))
            return subprocess.CompletedProcess(command, 0, "", "")
        removed = disk.delete([found], fresh, self.temp / "ledger", out=lambda line: None, run=run, free=lambda: None)
        self.assertEqual(removed, 1)
        self.assertFalse(self.store.path.exists())
        self.assertNotIn("source", git(self.main, "worktree", "list"))
        self.assertTrue((self.temp / "linked/file").exists(), "removed through a link")

    def test_the_command_disk_runs_refuses_by_itself_a_store_changed_too_lately(self):
        done = subprocess.run(self.assert_candidate().command, capture_output=True, text=True, timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(f"kept {self.store.path}: ", done.stderr)
        self.assertTrue((self.store.path / "kept/mac/abc/Demo.app").is_dir())

    def test_only_critical_space_waives_the_wait_for_an_unused_store_during_recheck(self):
        self.assertEqual(self.item(days=1).status, disk.KEPT)
        found = self.item(days=1, critical=True)
        self.assertEqual(found.status, disk.CANDIDATE, found.reason)
        self.assertIn("--critical", found.command)

    def test_a_source_that_git_will_not_remove_stays_locked(self):
        host = disk.Host(home=self.home, development=self.development, now=time.time() + 8 * DAY, min_idle=0, processes=[])
        real = app_builds.git
        def fails(directory, *arguments, **options):
            if arguments[:2] == ("worktree", "remove"): raise app_builds.Failed("no")
            return real(directory, *arguments, **options)
        with patch.object(app_builds, "git", fails), self.assertRaises(app_builds.Failed):
            app_stores.remove(host, disk.Usage([]), self.store.path)
        self.assertIn(f"locked {app_builds.SOURCE_REASON}", git(self.main, "worktree", "list", "--porcelain"))

    def test_a_name_a_project_gives_anywhere_keeps_the_store(self):
        words = "gives this name"
        with self.subTest("another project"):
            other = self.project("other", "old")  # the same folder on a volume that ignores case
            self.assert_kept(f"{other} {words}")
            shutil.rmtree(other)
        with self.subTest("an uncommitted change"):
            (self.main / "queuekeeper.json").write_text('{"name": "Old"}')
            self.assert_kept(f"{self.main} {words}")
            git(self.main, "checkout", "-q", "queuekeeper.json")
        with self.subTest("a worktree outside the development folder"):
            worktree = self.temp / "sessions/one"
            git(self.main, "worktree", "add", "-q", "--detach", str(worktree), self.old)
            self.assert_kept(f"{worktree} {words}")
        with self.subTest("a worktree whose folder is missing"):
            shutil.rmtree(worktree)
            self.assert_kept(f"the commit {worktree} is at {words}")
            git(self.main, "worktree", "prune")
        with self.subTest("a branch that is not checked out"):
            git(self.main, "branch", "earlier", self.old)
            self.assert_kept(f"earlier of {self.main} {words}")
            git(self.main, "branch", "-D", "earlier")
        with self.subTest("a remote branch"):
            git(self.main, "update-ref", "refs/remotes/origin/main", self.old)
            self.assert_kept(f"origin/main of {self.main} {words}")
            git(self.main, "update-ref", "-d", "refs/remotes/origin/main")
        self.assert_candidate()

    def test_a_project_that_cannot_be_read_keeps_the_store(self):
        words = "so a project may name it"
        with self.subTest("no development folder"):
            self.assert_kept(words, development=self.temp / "none")
        with self.subTest("a configuration that does not parse"):
            other = self.project("other", "Other")
            (other / "queuekeeper.json").write_text("{")
            self.assert_kept(words)
        with self.subTest("a configuration that may not be read"):
            (other / "queuekeeper.json").write_text('{"name": "Other"}')
            (other / "queuekeeper.json").chmod(0)
            self.assert_kept(words)
            (other / "queuekeeper.json").chmod(0o644)
        with self.subTest("a repository Git cannot read"):
            (other / ".git/HEAD").rename(other / ".git/gone")
            self.assert_kept(words)
            shutil.rmtree(other)
        with self.subTest("a link to a folder that is not there"):
            (self.development / "away").symlink_to("/Volumes/None/away")
            self.assert_kept(words)
            (self.development / "away").unlink()
        with self.subTest("a worktree on a volume that is not mounted"):
            worktree = self.temp / "away"
            git(self.main, "worktree", "add", "-q", "--detach", str(worktree))
            with patch.object(worktree_links, "unmounted", lambda path: Path("/Volumes/X") if path == worktree else None):
                self.assert_kept(words)
        self.assert_candidate()

    def test_a_store_whose_project_is_not_known_stays(self):
        with self.subTest("its repository is outside the development folder"):
            elsewhere = self.temp / "Elsewhere"
            elsewhere.mkdir()
            self.assert_kept("is not in", development=elsewhere)
        with self.subTest("its repository is gone"):
            self.main.rename(self.temp / "moved")
            self.assert_kept("is not there or no longer lists it")
            (self.temp / "moved").rename(self.main)
        with self.subTest("a source with another lock"):
            git(self.main, "worktree", "unlock", str(self.store.source))
            self.assert_kept("not registered with the lock")
        with self.subTest("no source"):
            shutil.rmtree(self.store.source)
            self.assert_kept("no source worktree")

    def test_a_store_that_something_uses_or_that_holds_more_stays(self):
        self.assert_kept("ago", days=6)
        process = disk.Process(5, "Demo", paths=(str(self.store.path / "kept/mac/abc/Demo.app/Demo"),))
        self.assert_kept("in use: PID 5", processes=[process])
        with self.store.locked(): self.assert_kept("a keep is building in it now")
        (self.store.path / "notes").mkdir()
        self.assert_kept("it holds notes")
        (self.store.path / "notes").rmdir()
        (self.store.path / "probes/one-0123456789").mkdir(parents=True)
        self.assert_kept("probe builds")
        shutil.rmtree(self.store.path / "probes")
        self.assert_candidate()

    def test_a_source_with_work_stays(self):
        source = self.store.source
        (source / "new").write_text("work")
        self.assert_kept("its source has changes")
        git(source, "add", "new")
        git(source, "commit", "-q", "-m", "work")
        work = git(source, "rev-parse", "HEAD")
        self.assert_kept(f"has been at {work[:12]}, which no branch")
        # A commit it has left, which only its reflog names.
        git(source, "checkout", "-q", "--detach", self.old)
        self.assert_kept(f"has been at {work[:12]}, which no branch")
        git(self.main, "update-ref", "refs/queuekeeper/landed/one", work)
        self.assert_candidate()
        git(source, "checkout", "-q", "-b", "mine", "main")
        self.assert_kept("its source is on a branch")


if __name__ == "__main__":
    unittest.main()
