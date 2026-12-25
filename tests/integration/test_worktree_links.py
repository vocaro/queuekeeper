"""Worktrees whose link to their repository a renamed folder broke, against throwaway repositories (worktree_links,
vocaro/queuekeeper#675)."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401
from queuekeeper import cli, merge_queue as mq, worktree_links as links, worktree_ownership as wo
from test_support.queue import Fixture as QueueFixture, run

USES = ()

shard_by = "class"

GIT = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_ALLOW_PROTOCOL": "file"}
REASON = mq.CHECKOUT_REASON


def git(directory, *arguments):
    return subprocess.run(["git", "-C", str(directory), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


def works(path):
    return subprocess.run(["git", "-C", str(path), "status"], capture_output=True).returncode == 0


class Fixture(unittest.TestCase):
    """DEV/project with a session's worktree inside it and a locked one of the queue's beside it."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        patcher = patch.dict(os.environ, GIT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dev = self.base / "dev"
        self.project = self.make(self.dev / "project")
        self.inside = self.worktree(self.project / ".claude/worktrees/session")
        self.queue = self.worktree(self.dev / "queuekeeper-workers/project/project", REASON)

    def make(self, path):
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        (path / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        git(path, "add", ".")
        git(path, "commit", "-qm", "start")
        return path

    def worktree(self, path, reason=None, *settings):
        locked = ["--lock", "--reason", reason] if reason else []
        git(self.project, *settings, "worktree", "add", "-q", "--detach", *locked, str(path))
        return path

    def files(self):
        return {str(path): path.read_bytes() for path in self.base.rglob("*") if path.is_file()}

    def doctor(self, project):
        before = self.files()
        found = links.doctor(project, ROOT)
        self.assertEqual(self.files(), before, "doctor changed something")
        return found

    def common(self):
        return self.project / ".git"


class Doctor(Fixture):
    def renamed(self):
        old, self.project = self.project, self.dev / "renamed"
        old.rename(self.project)
        return old

    def test_nothing_is_said_while_every_link_holds(self):
        self.assertEqual(self.doctor(self.project), ([], []))

    def test_a_renamed_project_names_each_worktree_the_old_path_and_a_command_that_mends_them(self):
        old = self.renamed()
        inside = self.project / ".claude/worktrees/session"
        self.assertFalse(works(inside) or works(self.queue))
        [warning], notes = self.doctor(self.project)
        self.assertEqual(notes, [])
        self.assertIn(f"{inside} names {old}/.git/worktrees/session", warning)
        self.assertIn(f"{self.queue} names {old}/.git/worktrees/project", warning)
        command = warning.split("`")[1]
        self.assertEqual(sorted(command.split()), sorted(
            ["git", "-C", str(self.project), "worktree", "repair", str(inside), str(self.queue)]))
        subprocess.run(command, shell=True, check=True, capture_output=True)
        self.assertTrue(works(inside) and works(self.queue))
        self.assertEqual(self.doctor(self.project), ([], []))

    def test_a_renamed_parent_folder_is_followed_to_every_worktree_that_moved_with_it(self):
        self.dev.rename(self.base / "code")
        project = self.base / "code/project"
        [warning], notes = self.doctor(project)
        self.assertEqual(notes, [])
        subprocess.run(warning.split("`")[1], shell=True, check=True, capture_output=True)
        self.assertTrue(works(project / ".claude/worktrees/session")
                        and works(self.base / "code/queuekeeper-workers/project/project"))
        self.assertEqual(self.doctor(project), ([], []))

    def test_relative_links_are_read_from_the_worktree_and_from_its_registration(self):
        near = self.worktree(self.dev / "near", None, "-c", "worktree.useRelativePaths=true")
        self.assertTrue((near / ".git").read_text().startswith("gitdir: .."), "this Git wrote no relative link")
        self.assertEqual(self.doctor(self.project), ([], []))
        self.assertIn(str(near), [each["path"] for each in wo.registrations(self.common())])
        old = self.renamed()
        [warning], _ = self.doctor(self.project)
        self.assertIn(f"{near} names {old}/.git/worktrees/near", warning)

    def test_a_deleted_worktree_and_one_on_an_unmounted_volume_are_noted_and_not_called_broken(self):
        gone = self.worktree(self.dev / "gone")
        volumes = self.base / "Volumes"
        away = self.worktree(volumes / "Disk/away")
        shutil.rmtree(gone)
        shutil.rmtree(volumes / "Disk")
        with patch.object(links, "VOLUMES", volumes): warnings, notes = self.doctor(self.project)
        self.assertEqual(warnings, [])
        unmounted, deleted = notes
        self.assertIn(f"{away} ({volumes}/Disk)", unmounted)
        self.assertIn("not mounted", unmounted)
        self.assertIn(str(gone), deleted)
        self.assertNotIn(str(away), deleted)
        self.assertNotIn("broken", unmounted + deleted)

    def test_a_folder_that_now_belongs_to_another_repository_is_left_out(self):
        other = self.make(self.base / "other")
        git(other, "worktree", "add", "-q", "--detach", str(self.base / "theirs"))
        (self.queue / ".git").write_text((self.base / "theirs/.git").read_text())
        self.assertEqual(self.doctor(self.project), ([], []))

    def test_the_queues_copy_of_a_moved_queuekeeper_is_named_with_queuekeepers_own_folder(self):
        kit = self.make(self.base / "kits/queuekeeper")
        copy = self.dev / "queuekeeper-workers/project/queuekeeper"
        others = self.dev / "queuekeeper-workers/other/queuekeeper"
        for path in (copy, others):
            git(kit, "worktree", "add", "-q", "--detach", "--lock", "--reason", mq.TOOLKIT_REASON, str(path))
        moved = self.base / "queuekeeper"
        kit.rename(moved)
        [warning], _ = links.doctor(self.project, moved)
        self.assertIn(f"`git -C {moved} worktree repair {copy}`", warning)
        self.assertNotIn(str(others), warning)

    def test_the_broken_worktree_itself_says_so_and_names_the_project_it_is_inside(self):
        self.renamed()
        inside = self.project / ".claude/worktrees/session"
        [warning], _ = self.doctor(inside)
        self.assertIn(f"`git -C {self.project} worktree repair {inside}`", warning)
        [warning], _ = self.doctor(self.queue)
        self.assertIn(f"`git -C PROJECT worktree repair {self.queue}`", warning)

    def test_a_pruned_registration_is_not_said_to_be_mended_by_a_repair(self):
        old = self.renamed()
        git(self.project, "worktree", "prune")
        self.project.rename(old)
        [warning], _ = self.doctor(old / ".claude/worktrees/session")
        self.assertIn("no longer lists this worktree", warning)
        self.assertNotIn("Mend it with", warning)

    def test_the_command_prints_the_finding_and_still_exits_0(self):
        self.renamed()
        said = io.StringIO()
        with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["--project", str(self.project), "doctor", "--check-only"]), 0)
        found = [each for each in json.loads(said.getvalue())["warnings"] if "worktree repair" in each]
        self.assertEqual(len(found), 1, said.getvalue())


class Relink(Fixture):
    def rename(self):
        self.project = self.project.rename(self.dev / "renamed")

    def test_only_the_named_checkout_is_linked_again(self):
        other = self.worktree(self.dev / "other", REASON)
        old = self.project
        self.rename()
        before = (other / ".git").read_text()
        self.assertEqual(links.relink(self.common(), self.queue, REASON), old / ".git/worktrees/project")
        self.assertTrue(works(self.queue))
        self.assertEqual((other / ".git").read_text(), before)
        self.assertIsNone(links.relink(self.common(), self.queue, REASON), "a link that holds is left alone")

    def test_what_is_not_proven_to_be_the_checkout_stays_as_it_is(self):
        self.rename()
        stale = (self.queue / ".git").read_text()
        copied = self.dev / "copied"
        shutil.copytree(self.queue, copied)
        linked = self.dev / "linked"
        linked.symlink_to(self.queue)
        before = self.files()
        for path, reason in [(self.queue, "another reason"), (copied, REASON), (linked, REASON),
                             (self.project / ".claude/worktrees/session", REASON), (self.dev / "nowhere", REASON)]:
            with self.subTest(path=path, reason=reason):
                self.assertIsNone(links.relink(self.common(), path, reason))
        # Its repository may be on the volume, and this one a copy of it.
        with patch.object(links, "VOLUMES", self.base), patch.object(links, "missing", lambda path: True):
            self.assertIsNone(links.relink(self.common(), self.queue, REASON))
        self.assertEqual(self.files(), before)
        self.assertEqual((self.queue / ".git").read_text(), stale)

    def test_both_links_are_put_back_when_git_still_finds_no_checkout(self):
        self.rename()
        before = self.files()
        with patch.object(links.git_state, "git", return_value=None):
            self.assertIsNone(links.relink(self.common(), self.queue, REASON))
        self.assertEqual(self.files(), before)

    def test_a_registration_that_moved_with_its_repository_is_not_forgotten(self):
        self.dev.rename(self.base / "code")
        project = self.base / "code/project"
        git(project, "update-ref", "refs/remotes/origin/main", "HEAD")
        [result] = wo.forget_gone(project, (REASON,), settled=-1)
        self.assertEqual(result["outcome"], wo.KEPT)
        moved = self.base / "code/queuekeeper-workers/project/project"
        self.assertIn(str(moved), result["why"])
        self.assertEqual(links.relink(project / ".git", moved, REASON), self.dev / "project/.git/worktrees/project")
        self.assertTrue(works(moved))


class Landing(QueueFixture):
    """The queue's worker and qk's messages once the project's folder, or the one that holds it, was renamed."""
    def landed_once(self):
        self.commit("a", "a")
        self.add("a")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.commit("b", "b")
        return self.add("b")[0]

    def lands(self, identifier):
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.assertEqual(self.work(), 0, said.getvalue())
        self.assertEqual(self.state(identifier)["state"], "landed")
        return said.getvalue()

    def test_an_entry_waiting_when_the_project_is_renamed_lands_from_a_new_checkout(self):
        identifier = self.landed_once()
        self.repo = self.repo.rename(self.base / "renamed")
        self.assertNotIn("linked ", self.lands(identifier))
        self.assertTrue(works(self.base / "queuekeeper-workers/renamed/renamed"))
        self.assertFalse(works(self.base / "queuekeeper-workers/project/project"))

    def test_the_worker_links_its_own_checkout_again_when_the_folder_above_was_renamed(self):
        (self.base / "dev").mkdir()
        self.repo = self.repo.rename(self.base / "dev/project")
        identifier = self.landed_once()
        kept = self.base / "dev/queuekeeper-workers/project/project/kept.pyc"
        kept.write_text("warm")
        run(kept.parent, "git", "config", "core.excludesFile", str(self.base / "excludes"))
        (self.base / "excludes").write_text("*.pyc\n")
        (self.base / "dev").rename(self.base / "code")
        self.repo = self.base / "code/project"
        checkout = self.base / "code/queuekeeper-workers/project/project"
        self.assertIn(f"linked {checkout} to {self.repo} again: it named {self.base}/dev/project/.git/worktrees/",
                      self.lands(identifier))
        self.assertEqual((checkout / "kept.pyc").read_text(), "warm")

    def test_the_worker_links_its_own_checkout_again_when_its_link_alone_is_stale(self):
        identifier = self.landed_once()
        elsewhere = self.base / "elsewhere"
        self.repo.rename(elsewhere)
        run(elsewhere, "git", "worktree", "repair")
        elsewhere.rename(self.repo)
        self.assertIn(f"it named {elsewhere}/.git/worktrees/", self.lands(identifier))

    def test_a_checkout_not_proven_the_queues_holds_with_the_cause_and_the_repair(self):
        self.landed_once()
        checkout = self.base / "queuekeeper-workers/project/project"
        run(self.repo, "git", "worktree", "unlock", str(checkout))
        run(self.repo, "git", "worktree", "lock", "--reason", "a person's", str(checkout))
        named = self.base / "elsewhere/.git/worktrees/project"
        (checkout / ".git").write_text(f"gitdir: {named}\n")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 1)
        held = mq.Queue(self.repo).held()
        self.assertIn(f"the .git file of {checkout} names {named}, which does not exist", held)
        self.assertIn(f"worktree repair {checkout}`", held)

    def test_landing_from_a_session_worktree_with_a_broken_link_names_the_cause_and_the_repair(self):
        inside = self.repo / ".claude/worktrees/session"
        run(self.repo, "git", "worktree", "add", "-q", "-b", "session", str(inside), "origin/main")
        old, self.repo = self.repo, self.repo.rename(self.base / "renamed")
        inside = self.repo / ".claude/worktrees/session"
        with self.assertRaises(ValueError) as refused: mq.Queue(inside)
        self.assertIn(f"names {old}/.git/worktrees/session, which does not exist", str(refused.exception))
        self.assertIn(f"`git -C {self.repo} worktree repair {inside}`", str(refused.exception))


if __name__ == "__main__":
    unittest.main()
