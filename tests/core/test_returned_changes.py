"""What another Mac's command changed, as its patch says and not as that Mac does, before it is applied here."""
import contextlib
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unicodedata
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation
from queuekeeper import offload_host, remote

IGNORED = "*.local.json\nout/\n"


class ReturnedChanges(unittest.TestCase):
    """remote.brought_back, given a patch made in a clone that stands in for another Mac's checkout."""

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root, self.there = (Path(folder).resolve() / name for name in ("here", "there"))
        self.results = Path(folder) / "results"
        self.results.mkdir()
        self.root.mkdir()
        self.git(self.root, "init", "-q")
        for name, text in ((".gitignore", IGNORED + ".build/\n"), ("kept.txt", "kept\n"), ("gone.txt", "gone\n"),
                           ("tracked.local.json", "{}\n")):
            (self.root / name).write_text(text)
        self.git(self.root, "add", "-A", "-f")
        self.git(self.root, "commit", "-q", "-m", "first")
        self.commit = self.git(self.root, "rev-parse", "HEAD").strip()
        self.git(self.root, "clone", "-q", str(self.root), str(self.there))

    def git(self, folder, *arguments):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments], cwd=folder,
                              env=remote.environment(), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def change(self, files):
        """Write files there, None to delete one, and the patch of them all, ignored ones too."""
        for name, text in files.items():
            path = self.there / name
            if text is None: path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git(self.there, "add", "-A", "-f")
        made = self.git(self.there, "diff", "--cached", "--binary", "--no-renames", "HEAD")
        (self.results / remote.CHANGES).write_text(made)

    def bring(self, said, head=None):
        """(status, what is printed) once a run that said it changed these files is brought back."""
        ran = {"mac": "studio", "results": str(self.results), "returned": True, "changes": {"files": said}}
        with contextlib.redirect_stderr(StringIO()) as error:
            status = remote.brought_back(self.root, {"commit": self.commit, "head": head or self.commit, "ran": ran}, 0, products=False)
        return status, error.getvalue()

    def refused(self, said, why):
        """What is printed, once nothing of the patch is found here and it is kept."""
        status, error = self.bring(said)
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertIn(why, error)
        self.assertIn("once you have read it", error)
        self.assertEqual(self.git(self.root, "status", "--porcelain", "--ignored"), "!! .build/\n")
        kept, = (self.root / remote.UNAPPLIED_DIRECTORY).glob("*.patch")
        self.assertEqual(kept.read_bytes(), (self.results / remote.CHANGES).read_bytes())
        return error

    def test_what_the_patch_holds_is_applied_and_named(self):
        self.change({"kept.txt": "changed\n", "gone.txt": None, "new/tool.sh": "new\n", "tracked.local.json": "[]\n"})
        files = ["gone.txt", "kept.txt", "new/tool.sh", "tracked.local.json"]
        status, error = self.bring(files)
        self.assertEqual(status, 0, error)
        self.assertIn(f"applied here what the command changed on studio: {', '.join(files)}\n", error)
        self.assertNotIn("does not show", error)
        self.assertEqual((self.root / "kept.txt").read_text(), "changed\n")
        self.assertFalse((self.root / "gone.txt").exists())
        # An ignore rule covers it, but Git tracks it, so its change shows.
        self.assertEqual((self.root / "tracked.local.json").read_text(), "[]\n")
        self.assertEqual(self.git(self.root, "diff", "--cached", "--name-only"), "")

    def test_a_patch_of_other_files_than_were_named_is_kept(self):
        self.change({"kept.txt": "changed\n", "tool.sh": "new\n"})
        for said in (["kept.txt"], ["kept.txt", "tool.sh", "more.txt"], ["notes.txt"]):
            with self.subTest(said=said):
                error = self.refused(said, f"it was sent as a change to other files: {', '.join(said)}\n")
                self.assertIn("what the command changed on studio (kept.txt, tool.sh) was not applied here", error)

    def test_names_that_are_no_list_of_names_are_refused(self):
        self.change({"kept.txt": "changed\n"})
        for said in ("kept.txt", [1], {"kept.txt": 1}):
            with self.subTest(said=said): self.refused(said, "files it did not name")

    def meanwhile(self, theirs, here, head=None):
        """(status, what is printed) once a run's changes are brought back to a checkout that changed too."""
        self.change(theirs)
        for name, text in here.items():
            path = self.root / name
            if text is None: path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        return self.bring(sorted(theirs), head)

    def test_what_changed_here_meanwhile_in_other_files_stays_beside_the_patch(self):
        status, error = self.meanwhile({"kept.txt": "theirs\n", "new/tool.sh": "new\n"},
                                       {"gone.txt": None, "new/mine.txt": "mine\n"})
        self.assertEqual(status, 0, error)
        self.assertIn("applied here what the command changed on studio: kept.txt, new/tool.sh\n", error)
        self.assertIn("the command did not see what changed here meanwhile, which stays: gone.txt, new/mine.txt\n", error)
        self.assertEqual((self.root / "kept.txt").read_text(), "theirs\n")
        self.assertEqual((self.root / "new/mine.txt").read_text(), "mine\n")
        self.assertFalse((self.root / "gone.txt").exists())

    def test_a_file_that_both_changed_keeps_the_whole_patch_aside(self):
        for theirs, here, both in (({"kept.txt": "theirs\n", "other.txt": "new\n"}, {"kept.txt": "mine\n"}, "kept.txt"),
                                   ({"new": "file\n"}, {"new/mine.txt": "mine\n"}, "new"),
                                   ({"part/new.txt": "new\n"}, {"part": "mine\n"}, "part/new.txt")):
            with self.subTest(both=both):
                status, error = self.meanwhile(theirs, here)
                self.assertEqual(status, remote.UNAPPLIED, error)
                self.assertIn(f"was sent, in files the command changed too: {both}\n", error)
                for name, text in here.items(): self.assertEqual((self.root / name).read_text(), text)
                self.assertFalse((self.root / "other.txt").exists())
                for folder in (self.root, self.there):
                    self.git(folder, "reset", "-q", "--hard", "HEAD")
                    self.git(folder, "clean", "-q", "-f", "-d")

    def test_a_new_name_that_is_a_file_here_in_other_letters_is_kept_aside(self):
        status, error = self.meanwhile({"Notes.txt": "theirs\n"}, {"notes.txt": "mine\n"})
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertEqual((self.root / "notes.txt").read_text(), "mine\n")

    def test_a_file_that_both_changed_is_found_whatever_its_name(self):
        for name in (" first.txt", "line\rend.txt", "line\nend.txt"):
            with self.subTest(name=name):
                (self.root / name).write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n")
                self.git(self.root, "add", "-A")
                self.git(self.root, "commit", "-q", "-m", "named")
                self.commit = self.git(self.root, "rev-parse", "HEAD").strip()
                self.git(self.there, "reset", "-q", "--hard")
                self.git(self.there, "pull", "-q")
                mine = "ONE\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n"
                status, error = self.meanwhile({name: "one\ntwo\nthree\nfour\nfive\nsix\nseven\nEIGHT\n"}, {name: mine})
                self.assertEqual(status, remote.UNAPPLIED, error)
                self.assertIn("in files the command changed too", error)
                self.assertEqual((self.root / name).read_bytes(), mine.encode())
                self.git(self.root, "reset", "-q", "--hard")

    def test_a_rebase_under_way_keeps_the_patch_aside(self):
        (self.root / ".git/rebase-merge").mkdir()
        status, error = self.meanwhile({"kept.txt": "theirs\n"}, {"gone.txt": None})
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertIn("a rebase is under way here", error)
        self.assertEqual((self.root / "kept.txt").read_text(), "kept\n")

    def test_a_tree_that_cannot_be_read_keeps_the_patch(self):
        self.change({"kept.txt": "theirs\n"})
        with patch.object(remote, "snapshot", side_effect=RuntimeError("git add -A failed")):
            status, error = self.bring(["kept.txt"])
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertEqual(len(list((self.root / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))), 1)

    def test_what_status_hides_is_said_next_to_what_was_applied(self):
        status, error = self.meanwhile({"out/tool.sh": "new\n"}, {"gone.txt": None})
        self.assertEqual(status, 0, error)
        applied, hidden, stays = error.splitlines()
        self.assertIn("applied here", applied)
        self.assertTrue(hidden.endswith("of those, `git status` does not show: out/tool.sh"), hidden)
        self.assertTrue(stays.endswith("which stays: gone.txt"), stays)

    def test_a_commit_made_meanwhile_is_no_hindrance_but_another_branch_is(self):
        first = self.commit
        self.git(self.root, "checkout", "-q", "-b", "other")
        (self.root / "later.txt").write_text("mine\n")
        self.git(self.root, "add", "later.txt")
        self.git(self.root, "commit", "-q", "-m", "later")
        status, error = self.meanwhile({"kept.txt": "theirs\n"}, {}, first)
        self.assertEqual(status, 0, error)
        self.assertIn("meanwhile, which stays: later.txt\n", error)
        # A checkout that left the commit behind: what the command changed belongs to the other branch.
        self.git(self.root, "checkout", "-q", "-f", "--orphan", "apart")
        self.git(self.root, "commit", "-q", "-m", "apart")
        self.assertEqual(self.git(self.root, "status", "--porcelain"), "")
        status, error = self.bring(["kept.txt"], first)
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertIn("the checkout here is no longer on the commit that", error)
        self.assertEqual((self.root / "kept.txt").read_text(), "kept\n")

    def unseen(self, files, *hidden):
        """Bring back these changes, which are applied, and see that only hidden is said to be missing from status."""
        self.change(files)
        status, error = self.bring(sorted(files))
        self.assertEqual(status, 0, error)
        for name, text in files.items(): self.assertEqual((self.root / name).read_text(), text)
        said = f"of those, `git status` does not show: {', '.join(hidden)}\n"
        self.assertIn(said, error) if hidden else self.assertNotIn("does not show", error)

    def test_a_new_file_that_git_ignores_here_is_applied_and_named(self):
        self.unseen({".claude/settings.local.json": "{}\n", "out/tool.sh": "new\n", "seen.txt": "new\n"},
                    ".claude/settings.local.json", "out/tool.sh")

    def test_a_new_file_that_the_patchs_own_rules_hide_is_named(self):
        self.unseen({".gitignore": IGNORED + ".build/\nhidden.sh\n", "deep/hidden.sh": "new\n"}, "deep/hidden.sh")

    def test_a_change_of_rules_that_hides_nothing_new_names_nothing(self):
        self.unseen({".gitignore": IGNORED + ".build/\nlater/\n", "new.txt": "new\n"})

    def test_a_hidden_file_is_named_past_the_limit_of_names(self):
        self.unseen({**{f"a{number:02}.txt": "new\n" for number in range(25)}, "out/tool.sh": "new\n"}, "out/tool.sh")

    def test_a_file_that_lands_in_an_ignored_folder_by_another_spelling_is_named(self):
        (self.root / ".git/info/exclude").write_text("dist/\n")
        (self.root / "dist").mkdir()
        # The volume takes a long s for an s, which Git's own rules never do.
        if not (self.root / "di\u017ft").exists(): self.skipTest("this volume tells the two apart")
        self.unseen({"di\u017ft/tool.sh": "new\n"}, "di\u017ft/tool.sh")
        self.assertTrue((self.root / "dist/tool.sh").exists())

    def raw(self, *names, content="new"):
        """A patch that adds each name with that content, as no checkout on this volume could hold them."""
        (self.results / remote.CHANGES).write_bytes(b"".join(
            b"diff --git a/%s b/%s\nnew file mode 100644\n--- /dev/null\n+++ b/%s\n@@ -0,0 +1 @@\n+%s\n"
            % (name, name, name, content.encode()) for name in (quoted.encode() for quoted in names)))

    def test_names_that_are_one_file_here_are_refused_before_anything_is_written(self):
        for names in (["a.sh", "q", "Q/b"], ["Foo", "foo"], ["a.sh", "KEPT.txt"], ["caf\u00e9", "cafe\u0301"]):
            with self.subTest(names=names):
                self.raw(*names)
                self.refused(names, "it holds more than one spelling of a name: ")

    def test_a_name_no_volume_here_can_hold_is_refused(self):
        path = self.results / remote.CHANGES
        path.write_bytes(b"diff --git a/x\xff b/x\xff\nnew file mode 100644\n--- /dev/null\n+++ b/x\xff\n@@ -0,0 +1 @@\n+new\n")
        self.refused(["x\udcff"], "it holds names that are not UTF-8: x\\udcff\n")

    def test_what_git_apply_wrote_before_it_failed_is_named(self):
        self.change({"a.txt": "new\n", "kept.txt": "changed\n"})
        real = subprocess.run

        def run(command, *arguments, **options):
            if command[:2] != ["git", "apply"] or "--cached" in command: return real(command, *arguments, **options)
            (self.root / "a.txt").write_text("new\n")
            return subprocess.CompletedProcess(command, 1, b"", b"error: unable to write \xff\x1b[2K\n")
        with patch.object(subprocess, "run", run): status, error = self.bring(["a.txt", "kept.txt"])
        self.assertEqual(status, remote.UNAPPLIED, error)
        self.assertIn("it had already changed these files here: a.txt\n", error)
        self.assertNotIn("\x1b", error)
        self.assertEqual(len(list((self.root / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))), 1)

    def test_an_applied_change_that_status_does_not_show_is_named(self):
        self.git(self.root, "update-index", "--assume-unchanged", "kept.txt")
        self.change({"kept.txt": "changed\n", "new.txt": "new\n"})
        status, error = self.bring(["kept.txt", "new.txt"])
        self.assertEqual(status, 0, error)
        self.assertIn("of those, `git status` does not show: kept.txt\n", error)

    def test_a_staged_change_does_not_stand_in_for_one_that_status_hides(self):
        (self.root / "kept.txt").write_text("staged\n")
        self.git(self.root, "add", "kept.txt")
        self.commit, _head = remote.snapshot(self.root)
        self.git(self.there, "fetch", "-q", str(self.root), self.commit)
        self.git(self.there, "checkout", "-q", self.commit)
        self.git(self.root, "update-index", "--assume-unchanged", "kept.txt")
        self.change({"kept.txt": "changed\n"})
        status, error = self.bring(["kept.txt"])
        self.assertEqual(status, 0, error)
        self.assertIn("of those, `git status` does not show: kept.txt\n", error)

    def test_new_files_are_named_where_status_shows_none(self):
        self.git(self.root, "config", "status.showUntrackedFiles", "no")
        self.change({"kept.txt": "changed\n", "new.txt": "new\n"})
        status, error = self.bring(["kept.txt", "new.txt"])
        self.assertEqual(status, 0, error)
        self.assertIn("of those, `git status` does not show: new.txt\n", error)

    def test_a_folder_in_place_of_a_link_is_applied(self):
        (self.root / "link").symlink_to("kept.txt")
        self.git(self.root, "add", "link")
        self.git(self.root, "commit", "-q", "-m", "link")
        self.commit = self.git(self.root, "rev-parse", "HEAD").strip()
        self.git(self.there, "pull", "-q")
        (self.there / "link").unlink()
        self.change({"link/new.txt": "new\n"})
        status, error = self.bring(["link", "link/new.txt"])
        self.assertEqual(status, 0, error)
        self.assertEqual((self.root / "link/new.txt").read_text(), "new\n")

    def test_a_folder_the_patch_stops_ignoring_is_applied(self):
        self.change({".gitignore": ".build/\n*.local.json\n", "out/new.txt": "new\n"})
        status, error = self.bring([".gitignore", "out/new.txt"])
        self.assertEqual(status, 0, error)
        self.assertNotIn("does not show", error)
        self.assertTrue((self.root / "out/new.txt").exists())

    def test_a_patch_that_git_refuses_is_kept(self):
        self.change({"kept.txt": "changed\n"})
        path = self.results / remote.CHANGES
        for name in (".git/hooks/post-checkout", "../outside.txt"):
            with self.subTest(name=name):
                path.write_text(f"diff --git a/{name} b/{name}\nnew file mode 100755\n--- /dev/null\n+++ b/{name}\n"
                                "@@ -0,0 +1 @@\n+new\n")
                status, error = self.bring([name])
                self.assertEqual(status, remote.UNAPPLIED, error)
                self.assertIn("git apply refused it", error)
        self.assertFalse((self.root / ".git/hooks/post-checkout").exists())
        self.assertFalse((self.root.parent / "outside.txt").exists())

    def test_what_gather_changes_leaves_is_what_the_patch_holds(self):
        """The two ends agree on every kind of change, so an honest run is never refused."""
        host_isolation.executable(self.there / "kept.txt", "#!/bin/sh\nexit 0\n")
        (self.there / "gone.txt").unlink()
        (self.there / "link").symlink_to("kept.txt")
        (self.there / "with space \u00e9.bin").write_bytes(bytes(range(256)))
        (self.there / "out").mkdir()
        (self.there / "out/product").write_text("ignored\n")
        files = offload_host.gather_changes(self.there, self.results / remote.CHANGES)
        self.assertEqual(len(files), 4, files)
        status, error = self.bring(files)
        self.assertEqual(status, 0, error)
        self.assertTrue((self.root / "link").is_symlink())
        self.assertTrue((self.root / "kept.txt").stat().st_mode & 0o100)

    def test_the_names_shown_are_bounded_and_printable(self):
        self.assertEqual(remote.named_files(["a\x1b[2K\nb", "\u00e9"]), "a\\x1b[2K\\nb, \u00e9")
        many = [f"{number:02}" for number in range(23)]
        self.assertEqual(remote.named_files(many), ", ".join(many[:20]) + " and 3 more")


if __name__ == "__main__": unittest.main()
