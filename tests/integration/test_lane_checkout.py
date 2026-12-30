"""The checkout a lane names and what changed while it waited or ran."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper import cli, lane_results
from test_support.admission import AdmissionCase


class CheckoutChangeTests(unittest.TestCase):
    def test_a_run_whose_checkout_moves_while_it_runs_is_no_commits_pass(self):
        """ExampleApp, 2026-11-19: a session ran `git switch` in the worktree an hour into a local run, which built and
        tested the switched files with no word of it (vocaro/queuekeeper#310). A run on another commit by its end is
        unmeasured and kept as neither commit's; a run whose tracked files changed keeps its verdict as no commit's
        pass; a group says so as its lane ends; and a run left alone passes and counts, as before."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*arguments):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                                       *arguments], check=True, capture_output=True, text=True).stdout.strip()
            def lane(*commands):
                # The session's Git command, run mid-run from the lane's own command, which then passes.
                return {"command": [sys.executable, "-c", "import subprocess, sys\n"
                                    f"for command in {list(commands)!r}: subprocess.run(command, check=True)\n"
                                    "print('Ran 1 tests'); print(); print('OK')"]}
            git("init", "-q", "-b", "main")
            (root / ".gitignore").write_text(".build/\n")
            (root / "project.yml").write_text("pin: 1\n")
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Lanes", "lanes": {
                "still": lane(), "switch": lane(["git", "switch", "-q", "other"]),
                "edit": lane(["git", "checkout", "other", "--", "project.yml"]),
                "untracked": lane([sys.executable, "-c", "open('output.txt', 'w').write('made')"]),
                "group": {"parallel": ["still", "switch"]}}}))
            git("add", "-A")
            git("commit", "-q", "-m", "start")
            start = git("rev-parse", "HEAD")
            git("switch", "-q", "-c", "other")
            (root / "project.yml").write_text("pin: 2\n")
            git("commit", "-q", "-am", "other")
            other = git("rev-parse", "HEAD")
            def run(name):
                git("switch", "-q", "--discard-changes", "main")
                (root / "output.txt").unlink(missing_ok=True)
                with patch.object(cli, "refresh_policy", return_value="policy"), \
                        patch.object(cli.remote, "keep_here", return_value=None) as kept, \
                        contextlib.redirect_stderr(StringIO()) as error:
                    status = cli.main(["--project", directory, "run", name])
                receipt = json.loads((root / ".build/queuekeeper" / name / "source.json").read_text())
                # Whether the run would be kept as its commit's pass (remote.keep_here's whole).
                return status, error.getvalue(), receipt, kept.call_args.args[4]
            # The negative control: nothing moves, and the run passes and counts for its commit.
            status, said, receipt, counts = run("still")
            self.assertEqual((status, receipt["outcome"], receipt["project"]["revision"], counts),
                             (0, "passed", start, True), said)
            self.assertNotIn("checkoutMoved", receipt)
            self.assertNotIn("checkout", said)
            # A lane's own untracked outputs move nothing.
            status, said, receipt, counts = run("untracked")
            self.assertEqual((status, counts), (0, True), said)
            self.assertNotIn("checkoutChanged", receipt)
            # A branch switch mid-run: unmeasured, naming both commits, and kept as neither's.
            status, said, receipt, counts = run("switch")
            self.assertEqual((status, receipt["outcome"], counts), (lane_results.UNMEASURED, "unmeasured", False), said)
            self.assertEqual(receipt["checkoutMoved"], {"from": start, "to": other})
            self.assertIn(f"queuekeeper: unmeasured: the checkout {root.resolve()} moved from {start[:12]} to {other[:12]} (other) "
                          "while switch ran", said)
            self.assertIn("its result is neither commit's", receipt["error"])
            self.assertIn("commit first, hold the commit until the run reports", receipt["error"])
            self.assertNotIn("tests", receipt)
            # Another file checked out at the same commit: the verdict stands, as no commit's pass.
            status, said, receipt, counts = run("edit")
            self.assertEqual((status, receipt["outcome"], counts), (0, "passed", False), said)
            self.assertEqual(receipt["checkoutChanged"], {"commit": start, "files": ["project.yml"]})
            self.assertIn(f"the checkout's tracked files changed while edit ran (project.yml), so its result is what it "
                          f"read but no pass of {start[:12]}", said)
            # A group says so when its lane ends, and ends unmeasured.
            status, said, receipt, counts = run("group")
            self.assertEqual((status, receipt["outcome"], counts), (lane_results.UNMEASURED, "unmeasured", False), said)
            self.assertIn("the group runs on, and its result will be unmeasured", said)
            self.assertEqual(receipt["checkoutMoved"], {"from": start, "to": other})

    def test_a_run_whose_checkout_moved_while_it_waited_names_the_commit_it_reads(self):
        """A checkout that moved during the wait for a slot is read as it is once the command starts, and the receipt
        names that commit, not the one `qk run` was called at (vocaro/queuekeeper#310)."""
        with tempfile.TemporaryDirectory() as directory:
            def git(*arguments):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                                       *arguments], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "first")
            first = git("rev-parse", "HEAD")
            git("commit", "-q", "--allow-empty", "-m", "second")
            second = git("rev-parse", "HEAD")
            receipt = {"project": {"revision": first}}
            with contextlib.redirect_stderr(StringIO()) as error:
                began = cli.started_here(Path(directory), "gate", receipt)
            self.assertEqual((began["head"], receipt["project"]["revision"]), (second, second))
            self.assertIn(f"moved from {first[:12]} to {second[:12]} while gate waited, so it runs {second[:12]}",
                          error.getvalue())
            # Unmoved, it says nothing; and a folder that is no repository has no reading to compare.
            with contextlib.redirect_stderr(StringIO()) as error:
                self.assertEqual(cli.started_here(Path(directory), "gate", receipt)["head"], second)
                self.assertIsNone(cli.checkout_moved(Path(directory), "gate", None))
            self.assertEqual(error.getvalue(), "")
            with tempfile.TemporaryDirectory() as elsewhere:
                self.assertIsNone(cli.checkout_state(Path(elsewhere)))

    def test_a_run_names_only_the_tracked_files_that_changed_during_it(self):
        """Uncommitted changes a run started with are not named when it ends: only the files it edited, and those it
        undid, are (vocaro/queuekeeper#463)."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*arguments):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                                       *arguments], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q", "-b", "main")
            for name in ("a.txt", "b.txt", "c.txt", "d e.txt"):
                (root / name).write_text("one\n")
            git("add", "-A")
            git("commit", "-q", "-m", "start")
            # Three files differ as the run starts; the fourth is untouched.
            (root / "a.txt").write_text("changed\n")
            (root / "b.txt").write_text("changed\n")
            (root / "d e.txt").write_text("changed\n")
            began = cli.checkout_state(root)
            self.assertIsNone(cli.checkout_moved(root, "gate", began))
            # One of them is edited again, and an untouched one is changed: only those two are named.
            (root / "b.txt").write_text("changed again\n")
            (root / "c.txt").write_text("new\n")
            with contextlib.redirect_stderr(StringIO()):
                words, fields, unmeasured = cli.checkout_moved(root, "gate", began)
            self.assertEqual(fields["checkoutChanged"]["files"], ["b.txt", "c.txt"])
            self.assertFalse(unmeasured)
            self.assertIn("(b.txt, c.txt)", words)
            self.assertNotIn("a.txt", words)
            # Changes the run started with and undid are named too, as is one with a space in its name.
            git("checkout", "-q", "HEAD", "--", "b.txt", "c.txt")
            (root / "a.txt").write_text("one\n")
            (root / "d e.txt").write_text("changed twice\n")
            moved = cli.checkout_moved(root, "gate", began)
            self.assertEqual(moved[1]["checkoutChanged"]["files"], ["a.txt", "b.txt", "d e.txt"])


class ProjectCheckoutTests(AdmissionCase):
    def test_a_lane_names_the_main_checkout_and_leaves_its_process_as_it_was(self):
        """vocaro/queuekeeper#186: qk run in-process once left QUEUEKEEPER_PROJECT_CHECKOUT set for every later test."""
        root = Path(self.temp.name)
        probe = [sys.executable, "-c", f"import os; print('at', os.environ[{cli.PROJECT_CHECKOUT_VARIABLE!r}])"]
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Where", "lanes": {
            "where": {"command": probe, "resource": "heavy"}}}))
        self.assertNotIn(cli.PROJECT_CHECKOUT_VARIABLE, os.environ)
        with patch.object(cli, "refresh_policy", return_value="policy"), patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--project", str(root), "run", "where"]), 0)
        self.assertIn(f"at {root.resolve()}", (root / ".build/queuekeeper/where/run.log").read_text())
        self.assertNotIn(cli.PROJECT_CHECKOUT_VARIABLE, os.environ)
