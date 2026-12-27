"""RemoteSentTreeTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Work run on this Mac
from what was sent, and the changes another Mac's run brings back."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config, remote
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, free_wait, git, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteSentTreeTests(RemoteCase):
    """Work run on this Mac from what was sent, and the changes another Mac's run brings back."""

    def test_a_lane_this_mac_takes_after_sending_a_snapshot_runs_only_the_tree_it_sent(self):
        # historical issue 79: a session removed a file after the snapshot went, and this Mac then ran
        # the lane over the tree without it.
        # Both holders stay busy until the dispatcher says both Macs declined. Make one real admission
        # attempt on each Mac before releasing the local holder.
        free_wait(self.toolkit, 0, self.free_wait)
        commit_all(self.toolkit)
        self.work_in_progress()
        waiting, lane = "waits for whichever Mac admits it first", self.project / ".build/queuekeeper/gate"

        def fall_back(release):
            return self.waits_there("gate", waiting, release, first_wait=0)

        with self.subTest("unchanged"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = fall_back(here.close)
            self.assertEqual(status, 0, output)
            receipt = self.ran_here()
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            # The tree the run read, as it stood once admitted.
            self.assertEqual(receipt["project"], config.source_identity(self.project))
        shutil.rmtree(lane)
        with self.subTest("changed"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                (self.project / "edited.txt").write_text("edited again\n")
                here.close()
            # vocaro/queuekeeper#136: the lane refused here, exit 2, after its wait for a slot. It runs what was sent.
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: gate runs on this Mac from what was sent, ", output)
            self.assertIn("since the working tree changed after ", output)
            self.assertIn("D\tnew.txt", output)
            # It ran in a worktree of the commit sent, under the main checkout's name, after its provision lane.
            log = (lane / "run.log").read_text()
            ran = Path(re.search(r"^Ran 2 tests in (.+)$", log, re.M).group(1))
            self.assertEqual(ran.name, self.project.name)
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            self.assertTrue((lane / "provision.log").exists(), output)
            # The session's edits stay, and the worktree and its directory are gone.
            self.assertFalse((self.project / "new.txt").exists())
            self.assertEqual((self.project / "edited.txt").read_text(), "edited again\n")
            self.assertFalse(ran.parent.exists())
            worktrees = [line for line in git(self.project, "worktree", "list", "--porcelain").splitlines()
                         if line.startswith("worktree ")]
            self.assertEqual(worktrees, [f"worktree {self.project.resolve()}"])
            # Its receipt, in the session's checkout, names the tree the run read: the commit sent, with no changes.
            receipt = json.loads((lane / "source.json").read_text())
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            self.assertEqual(receipt["project"]["revision"], receipt["sent"])
            self.assertEqual(receipt["sentTree"]["checkout"], str(ran))
            self.assertEqual(receipt["sentTree"]["moved"][0]["tree"], "working tree")
            self.assertIn("D\tnew.txt", receipt["sentTree"]["moved"][0]["changes"])
            self.assertEqual((receipt["exitStatus"], receipt["outcome"]), (0, "passed"))
            # A snapshot is no commit's run, so it is not kept by commit as one.
            self.assertFalse((remote.store(self.project) / receipt["sent"] / "gate.json").exists())
        (self.project / "edited.txt").write_text("edited\n")
        shutil.rmtree(lane)
        (self.project / "new.txt").write_text("new\n")
        # A change to the toolkit's snapshot does not stop the lane, which runs with the
        # toolkit that was sent: a session editing Queuekeeper's checkout voided the gate it ran (vocaro/queuekeeper#33).
        settings = self.toolkit / "queuekeeper.json"
        settings.write_text(settings.read_text() + "\n")
        sent_settings = settings.read_text()
        project_settings = json.loads((self.project / "queuekeeper.json").read_text())
        project_settings["lanes"]["gate"]["command"] = [
            sys.executable, "-c", "import os; root = os.environ['QUEUEKEEPER_ROOT']; print('Ran 2 tests in', os.getcwd()); "
            "print('toolkit', root); print('settings', repr(open(os.path.join(root, 'queuekeeper.json')).read()))"]
        (self.project / "queuekeeper.json").write_text(json.dumps(project_settings, indent=2))
        with self.subTest("toolkit changed"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                settings.write_text(sent_settings + "\n")
                here.close()
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: gate runs on this Mac with the toolkit that was sent, ", output)
            self.assertIn("M\tqueuekeeper.json", output)
            receipt = self.ran_here()
            log = (lane / "run.log").read_text()
            # It read the toolkit as sent, from a worktree of it that is gone once the lane has ended.
            toolkit = Path(re.search(r"^toolkit (.+)$", log, re.M).group(1))
            self.assertEqual(toolkit.name, self.toolkit.name)
            self.assertTrue(toolkit.parent.name.startswith(remote.SENT_TREE_PREFIX), toolkit)
            self.assertIn(f"settings {sent_settings!r}", log)
            self.assertFalse(toolkit.parent.exists())
            self.assertEqual(settings.read_text(), sent_settings + "\n")
            worktrees = [line for line in git(self.toolkit, "worktree", "list", "--porcelain").splitlines()
                         if line.startswith("worktree ")]
            self.assertEqual(worktrees, [f"worktree {self.toolkit.resolve()}"])
            self.assertEqual(receipt["sentToolkit"]["toolkit"], str(toolkit))
            self.assertIn("M\tqueuekeeper.json", receipt["sentToolkit"]["changes"])
            # The project's tree is the one sent, as it stood once admitted.
            self.assertEqual(receipt["project"], config.source_identity(self.project))
        shutil.rmtree(lane)
        commit_all(self.toolkit)
        commit = commit_all(self.project)
        with self.subTest("changed after a commit was sent"), contextlib.ExitStack() as here, \
                contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertIn(f"queuekeeper: gate runs on this Mac from what was sent, {commit[:12]}, ", output)
            self.assertIn("A\tnotes.txt", output)
            receipt = json.loads((lane / "source.json").read_text())
            self.assertEqual((receipt["sent"], receipt["project"]["revision"]), (commit, commit))
            # The run read the commit and none of the session's edit, so its pass is kept as that commit's.
            kept = json.loads((remote.store(self.project) / commit / "gate.json").read_text())
            self.assertEqual((kept["commit"], kept["result"]["exitStatus"]), (commit, 0))
            self.assertEqual((self.project / "notes.txt").read_text(), "a session edited this meanwhile\n")

    def test_a_lane_run_from_what_was_sent_builds_and_runs_there_and_changes_nothing_in_the_session_tree(self):
        # vocaro/queuekeeper#136: every step of the lane runs in the worktree of what was sent, with the toolkit
        # that was sent, and what it changes there goes with the worktree.
        self.work_in_progress()
        python, waiting = sys.executable, "waits for whichever Mac admits it first"
        where = "import os; print('Ran 2 tests in', os.getcwd())"
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            # Says the toolkit it was given, edits a tracked file and writes a new one.
            "built": {"command": [python, "-c", where + "; root = os.environ['QUEUEKEEPER_ROOT']; print('toolkit', root); "
                                  "print('real', os.path.realpath(root)); "
                                  "print('settings', repr(open(os.path.join(root, 'queuekeeper.json')).read())); "
                                  "open('edited.txt', 'a').write('by the lane\\n'); open('made.txt', 'w').write('made\\n')"],
                      "compileFirst": [python, "-c", "import os; print('compiled in', os.getcwd())"],
                      "resource": "heavy", "minimumTests": 2},
            "one": {"command": [python, "-c", where], "resource": "heavy", "minimumTests": 2},
            "two": {"command": [python, "-c", where], "resource": "heavy", "minimumTests": 2},
            "pair": {"parallel": ["one", "two"], "resource": "heavy"}})
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        toolkit_settings = self.toolkit / "queuekeeper.json"
        sent_settings = toolkit_settings.read_text()
        with self.subTest("a compileFirst lane, the project and the toolkit both changed"), \
                contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                toolkit_settings.write_text(sent_settings + "\n")
                here.close()
            status, output = self.waits_there("built", waiting, change)
            self.assertEqual(status, 0, output)
            self.assertIn("queuekeeper: built runs on this Mac from what was sent, ", output)
            self.assertRegex(output, r"since the working tree changed after \w+ was sent to another Mac:\nD\tnew.txt; "
                                     r"the toolkit's working tree changed after \w+ was sent to another Mac:\n"
                                     r"M\tqueuekeeper.json")
            lane = self.project / ".build/queuekeeper/built"
            log = (lane / "run.log").read_text()
            ran = Path(re.search(r"^Ran 2 tests in (.+)$", log, re.M).group(1))
            self.assertEqual(ran.name, self.project.name)
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            # Its build ran there too, in the lane's one admission, and its output is kept in the session's checkout.
            self.assertIn(f"compiled in {ran}", (lane / "compile.log").read_text())
            # The toolkit beside it is a worktree of the toolkit as sent, not the checkout that changed.
            toolkit = Path(re.search(r"^toolkit (.+)$", log, re.M).group(1))
            self.assertEqual(toolkit, ran.parent / self.toolkit.name)
            self.assertEqual(re.search(r"^real (.+)$", log, re.M).group(1), str(toolkit))
            self.assertIn(f"settings {sent_settings!r}", log)
            self.assertEqual(toolkit_settings.read_text(), sent_settings + "\n")
            receipt = json.loads((lane / "source.json").read_text())
            self.assertEqual((receipt["sentTree"]["checkout"], receipt["sentTree"]["toolkit"]), (str(ran), str(toolkit)))
            self.assertEqual([moved["tree"] for moved in receipt["sentTree"]["moved"]],
                             ["working tree", "toolkit's working tree"])
            # What the lane changed in the worktree, in a tracked file and a new one, went with the worktree: nothing
            # is applied to the session's tree and no patch is kept, as from a lane another Mac runs.
            self.assertNotIn("applied", output)
            self.assertEqual((self.project / "edited.txt").read_text(), "edited\n")
            self.assertFalse((self.project / "made.txt").exists())
            self.assertFalse((self.project / remote.UNAPPLIED_DIRECTORY).exists())
            self.assertFalse(ran.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            self.assertEqual(self.worktrees(self.toolkit), [f"worktree {self.toolkit.resolve()}"])
        with self.subTest("a lane group"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.waits_there("pair", waiting, change)
            self.assertEqual(status, 0, output)
            self.assertIn("queuekeeper: pair runs on this Mac from what was sent, ", output)
            lane = self.project / ".build/queuekeeper/pair"
            receipt = json.loads((lane / "source.json").read_text())
            ran = Path(receipt["sentTree"]["checkout"])
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            # Each of its lanes ran in the worktree, and its log is in the session's checkout.
            for name in ("one", "two"):
                self.assertIn(f"Ran 2 tests in {ran}", (lane / "lanes" / f"{name}.log").read_text())
            self.assertFalse(ran.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_a_concurrent_lane_using_its_sent_tree_keeps_all_results_in_its_run_directory(self):
        self.work_in_progress()
        with contextlib.ExitStack() as primary, contextlib.ExitStack() as here, self.busy_farm_mac():
            main_directory = cli.lane_directory(primary, self.project, "noted")
            here.enter_context(self.busy_here())

            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()

            status, output = self.waits_there("noted", "waits for whichever Mac admits it first", change)

        self.assertEqual(status, 0, output)
        runs = self.project / ".build/queuekeeper" / cli.RUNS / "noted"
        directory, = (path for path in runs.iterdir() if path.is_dir())
        receipt = json.loads((directory / "source.json").read_text())
        self.assertEqual(receipt["sent"], receipt["project"]["revision"])
        ran = Path(receipt["sentTree"]["checkout"])
        self.assertFalse(ran.parent.exists())
        self.assertFalse((self.project / ".build/provisioned").exists())
        self.assertEqual((directory / "results/note.txt").read_text(), "noted")
        self.assertIn("Ran 1 tests", (directory / "run.log").read_text())
        self.assertTrue((directory / "provision.log").is_file(), output)
        self.assertFalse(main_directory.exists())

    def test_a_lane_run_from_what_was_sent_does_not_run_when_its_provision_lane_fails_in_the_worktree(self):
        self.work_in_progress()
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "print('no corpus'); raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        lane = self.project / ".build/queuekeeper/gate"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.waits_there("gate", "waits for whichever Mac admits it first", change)
        # As a provision lane that fails in this checkout: this Mac's environment, and no verdict on the commit.
        self.assertEqual(status, remote.MISCONFIGURED, output)
        said = (lane / "provision.log").resolve()
        failed = re.search(r"queuekeeper: gate not run: this Mac \(.+\) could not provision its checkout: the provision "
                           r"lane exited 4 in the worktree of what was sent, (\S+), so gate did not run here; its log is "
                           + re.escape(str(said)) + r"\n", output)
        self.assertIsNotNone(failed, output)
        # The provision lane's own log went with the worktree, so the one named is what qk run said of it, kept here.
        self.assertIn("no corpus", said.read_text())
        self.assertFalse((lane / "run.log").exists())
        self.assertFalse((self.project / ".build/queuekeeper/provision").exists())
        ran = Path(failed.group(1))
        self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
        self.assertFalse(ran.parent.exists())
        self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    @without_toolkit
    def test_a_lane_whose_worktree_of_what_was_sent_cannot_be_made_exits_2_naming_the_lane(self):
        # No commit of the project's: git refuses the worktree, as it does when the disk or the repository does.
        missing = "0123456789abcdef0123456789abcdef01234567"
        class Offered: sent = {"commit": missing}
        moved = [(self.project, missing, "working tree", "M\tnotes.txt")]
        receipt = {}
        with patch.object(remote, "moved_trees", return_value=moved), contextlib.redirect_stderr(StringIO()) as said, \
                contextlib.ExitStack() as stack:
            self.assertEqual(cli.admitted_tree(stack, self.project, "gate", Offered, receipt), 2)
        self.assertIn("queuekeeper: gate not run on this Mac: the working tree changed after 0123456789ab was sent to "
                      "another Mac:\nM\tnotes.txt\nqueuekeeper: and no worktree of what was sent could be made here: ",
                      said.getvalue())
        self.assertNotIn("sentTree", receipt)
        self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def edits(self, *more):
        """A command that edits the checkout it runs in, in files Git tracks, does not ignore, and ignores."""
        return [sys.executable, "-c", "import os, pathlib, sys\n"
                "pathlib.Path('pkg/README.md').write_text('a package, formatted\\n')\n"
                "pathlib.Path('pkg/generated.bin').write_bytes(bytes(range(256)))\n"
                "pathlib.Path('gone.txt').unlink()\n"
                "pathlib.Path('.build').mkdir(exist_ok=True); pathlib.Path('.build/product').write_text('built')\n"
                "for name in sys.argv[2:] + os.environ.get('EDITS', '').split(): "
                "pathlib.Path(name).write_text('there\\n')\n"
                "edit = os.environ.get('EDIT_HERE_TOO')\n"
                "if edit: pathlib.Path(edit).write_text('a session edited this meanwhile\\n')\n"
                "raise SystemExit(int(sys.argv[1]))", *more]

    def test_what_admit_changed_on_the_farm_mac_comes_back_and_is_applied_here(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        # Its exit status stays the command's, a failure's too: a formatter that failed still made its edits.
        for code in (0, 4):
            with self.subTest(code=code):
                git(self.project, "reset", "-q", "--hard", "HEAD")
                git(self.project, "clean", "-q", "-f", "-d")
                status, output, error = self.admit_in(self.project, "--", *self.edits(str(code)))
                self.assertEqual(status, code, output + error)
                self.assertEqual((self.project / "pkg/README.md").read_text(), "a package, formatted\n")
                self.assertEqual((self.project / "pkg/generated.bin").read_bytes(), bytes(range(256)))
                self.assertFalse((self.project / "gone.txt").exists())
                self.assertIn("queuekeeper: applied here what the command changed on fake: ", error)
                # The index here is the session's: the changes are in the working tree alone.
                self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "")
                # Ignored products stayed there, and the checkout there is clean for the next run, at slot 0 again.
                self.assertFalse((self.project / ".build/product").exists())
                self.assertEqual((self.checkout(0) / ".build/product").read_text(), "built")
                self.assertEqual(git(self.checkout(0), "status", "--porcelain"), "")
                self.assertNotIn("passing over", error)
        # The negative control: a command that changes nothing applies nothing.
        git(self.project, "reset", "-q", "--hard", "HEAD")
        git(self.project, "clean", "-q", "-f", "-d")
        status, output, error = self.admit_in(self.project, "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("applied here", error)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_changes_that_cannot_be_applied_keep_the_patch_and_exit_unapplied(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        # out.txt is ignored here alone, so the tree sent lacks it, and another Mac's command creates it.
        (self.project / ".git/info/exclude").write_text("out.txt\n")
        (self.project / "out.txt").write_text("this Mac's own\n")
        # Named in its environment: a word naming an existing file Git ignores keeps a command here (#390).
        with patch.dict(os.environ, {"EDITS": "out.txt"}):
            status, output, error = self.admit_in(self.project, "--", *self.edits("0"))
        self.assertEqual(status, remote.UNAPPLIED, output + error)
        kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
        self.assertEqual(len(kept), 1, error)
        self.assertIn(f"queuekeeper: the patch is {kept[0]}", error)
        self.assertIn("git apply refused it", error)
        # git apply applies all of it or none: nothing of it reached the tree here.
        self.assertEqual((self.project / "out.txt").read_text(), "this Mac's own\n")
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package\n")
        self.assertTrue((self.project / "gone.txt").exists())
        self.assertIn(b"pkg/generated.bin", kept[0].read_bytes())
        self.assertEqual(git(self.checkout(0), "status", "--porcelain"), "")
        # The patch kept applies once the tree allows it.
        (self.project / "out.txt").unlink()
        subprocess.run(["git", "apply", "--binary", str(kept[0])], cwd=self.project, check=True)
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package, formatted\n")

    def test_changes_are_applied_beside_what_changed_here_meanwhile_in_other_files(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        notes = self.project / "notes.txt"
        with patch.dict(os.environ, {"EDIT_HERE_TOO": str(notes)}):
            status, output, error = self.admit_in(self.project, "--", *self.edits("0"))
        self.assertEqual(status, 0, output + error)
        self.assertIn("the command did not see what changed here meanwhile, which stays: notes.txt\n", error)
        self.assertEqual(notes.read_text(), "a session edited this meanwhile\n")
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package, formatted\n")
        self.assertFalse((self.project / "gone.txt").exists())
        self.assertFalse((self.project / remote.UNAPPLIED_DIRECTORY).exists())

    def test_changes_are_not_applied_once_a_file_of_theirs_changed_here_after_it_was_sent(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        readme = self.project / "pkg/README.md"
        # The command, running there, stands in for a session that edits the checkout here meanwhile.
        with patch.dict(os.environ, {"EDIT_HERE_TOO": str(readme)}):
            status, output, error = self.admit_in(self.project, "--", *self.edits("0"))
        self.assertEqual(status, remote.UNAPPLIED, output + error)
        self.assertIn("the working tree here changed after", error)
        self.assertIn("in files the command changed too: pkg/README.md\n", error)
        # The session's edit stays, and none of the command's changes were applied over it.
        self.assertEqual(readme.read_text(), "a session edited this meanwhile\n")
        self.assertTrue((self.project / "gone.txt").exists())
        kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
        self.assertEqual(len(kept), 1, error)
        self.assertIn(f"queuekeeper: the patch is {kept[0]}", error)

    def admits_after_waiting(self, words, release, directory=None):
        """`qk admit -- WORDS` from directory, the checkout's pkg by default, in a process of its own: call release
        once it waits for whichever Mac admits it first, and return its status and output once it has ended."""
        log = Path(self.temp.name) / "admit.log"
        with log.open("w") as output:
            admitting = subprocess.Popen(self.quick_dispatcher("admit", "--", *words),
                                         cwd=directory or self.project / "pkg",
                                         stdout=output, stderr=subprocess.STDOUT,
                                         env={key: value for key, value in os.environ.items()
                                              if key != "QUEUEKEEPER_ROOT"})
        try:
            # Staging and provisioning the snapshot can keep working past a 120 s wall-clock deadline
            # under gate load (#149). Bound a stall instead, watching the snapshot, fake host and log;
            # the phrase still proves both admissions are waiting before release changes the sent tree.
            phrase = "the command waits for whichever Mac admits it first"
            progress = waiting.combined(waiting.files(self.project, self.toolkit, self.home / remote.ROOT),
                                        lambda: log.stat().st_size)
            waiting.wait_until(lambda: phrase in log.read_text() or admitting.poll() is not None,
                               progress, stall=120)
            self.assertIn(phrase, log.read_text())
            self.assertIsNone(admitting.poll(), log.read_text())
            release()
            admitting.wait(timeout=stretched(300))
        finally:
            if admitting.poll() is None:
                admitting.kill()
                admitting.wait()
        return admitting.returncode, log.read_text()

    def reader(self):
        """A command that writes to PROBE_FILE, as JSON, the directory it runs in, what it reads of the tree there and
        the toolkit queuekeeper gives it; with the argument edit, it also edits pkg/README.md, and it exits with its first
        argument."""
        self.ran = Path(self.temp.name) / "read.json"
        os.environ["PROBE_FILE"] = str(self.ran)
        script = ("import json, os, sys; here = os.path.join(os.getcwd(), os.pardir); "
                  "read = lambda name: open(os.path.join(here, name)).read() if os.path.exists(os.path.join(here, name)) "
                  "else None; root = os.environ.get('QUEUEKEEPER_ROOT'); "
                  "json.dump({'directory': os.getcwd(), 'new': read('new.txt'), 'edited': read('edited.txt'), "
                  "'provisioned': os.path.exists(os.path.join(here, '.build', 'provisioned')), 'toolkit': root, "
                  "'real': root and os.path.realpath(root), "
                  "'settings': open(os.path.join(root, 'queuekeeper.json')).read() if root else None}, "
                  "open(os.environ['PROBE_FILE'], 'w'))\n"
                  "if 'edit' in sys.argv[2:]: open('README.md', 'a').write('formatted\\n')\n"
                  "sys.exit(int(sys.argv[1]))")
        return [sys.executable, "-c", script]

    def read(self):
        return json.loads(self.ran.read_text())

    def worktrees(self, checkout):
        return [line for line in git(checkout, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]

    def test_a_command_this_mac_takes_after_waiting_runs_in_place_when_the_tree_is_unchanged(self):
        # historical issue 276: a command sent to a declining other Mac waited here behind a gate, then refused over
        # a documentation edit the session made meanwhile, with nothing run.
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            # The control: a tree still the one sent runs in place, in the session's checkout.
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = self.admits_after_waiting([*reader, "0"], here.close)
            self.assertEqual(status, 0, output)
            self.assertIn("remote: sending ", output)
            self.assertEqual(Path(self.read()["directory"]), (self.project / "pkg").resolve())
            self.assertIsNone(self.read()["toolkit"])
            receipt = json.loads(receipt_file.read_text())
            self.assertNotIn("sentTree", receipt)
            self.assertEqual(receipt["project"], config.source_identity(self.project))

    def test_a_command_this_mac_takes_after_the_tree_changed_runs_from_what_was_sent(self):
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                (self.project / "edited.txt").write_text("edited again\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "0"], change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: the command runs on this Mac from what was sent, ", output)
            self.assertIn("D\tnew.txt", output)
            read = self.read()
            # The raw command reads the sent tree in its matching directory.
            ran = Path(read["directory"])
            self.assertEqual((ran.name, ran.parent.name), ("pkg", "example"))
            self.assertTrue(ran.parent.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            self.assertEqual((read["new"], read["edited"], read["provisioned"]), ("new\n", "edited\n", False))
            # The toolkit beside it is the toolkit's checkout, whose tree is still the one sent.
            self.assertEqual(Path(read["toolkit"]), ran.parent.parent / "example-project")
            self.assertEqual(Path(read["real"]), self.toolkit.resolve())
            # The session's edits stay, and the worktree and its directory are gone.
            self.assertFalse((self.project / "new.txt").exists())
            self.assertEqual((self.project / "edited.txt").read_text(), "edited again\n")
            self.assertFalse(ran.parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            receipt = json.loads(receipt_file.read_text())
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            # The tree the run read: the commit sent, with no changes of its own.
            self.assertEqual(receipt["project"]["revision"], receipt["sent"])
            self.assertEqual(receipt["sentTree"]["moved"][0]["tree"], "working tree")
            self.assertEqual(receipt["exitStatus"], 0)

    def test_a_failing_command_run_from_what_was_sent_keeps_its_edits_off_a_file_changed_here(self):
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "pkg/README.md").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "4", "edit"], change)
            # What it changed is not applied over the session's edit, as from another Mac, and the patch is kept.
            self.assertEqual(status, remote.UNAPPLIED, output)
            self.assertIn("queuekeeper: what the command changed in the worktree of what was sent (pkg/README.md) was not "
                          "applied here: the working tree here changed after", output)
            kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
            self.assertEqual(len(kept), 1, output)
            self.assertIn(b"formatted", kept[0].read_bytes())
            self.assertEqual((self.project / "pkg/README.md").read_text(), "a session edited this meanwhile\n")
            self.assertFalse(Path(self.read()["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            self.assertEqual(json.loads(receipt_file.read_text())["exitStatus"], remote.UNAPPLIED)

    def test_a_failing_command_run_from_what_was_sent_keeps_its_exit_status(self):
        self.work_in_progress()
        reader = self.reader()
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "4"], change)
            self.assertEqual(status, 4, output)
            self.assertFalse(Path(self.read()["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_a_command_this_mac_takes_after_the_toolkit_changed_runs_from_what_was_sent(self):
        self.work_in_progress()
        reader = self.reader()
        # The toolkit's tree is held to what was sent the same way: a worktree of it at the commit sent goes beside.
        settings = self.toolkit / "queuekeeper.json"
        sent_settings = settings.read_text()
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                settings.write_text(sent_settings + "\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "0"], change)
            self.assertEqual(status, 0, output)
            self.assertIn("the toolkit's working tree changed after ", output)
            read = self.read()
            self.assertEqual(read["real"], str(Path(read["toolkit"])))
            self.assertEqual(read["settings"], sent_settings)
            self.assertEqual(settings.read_text(), sent_settings + "\n")
            self.assertFalse(Path(read["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.toolkit), [f"worktree {self.toolkit.resolve()}"])
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])


if __name__ == "__main__":
    unittest.main()
