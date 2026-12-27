"""When a project's own plugins load: only for its own work, or once approved (plugin_approval)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module

from queuekeeper import config, offload_host, plugin_approval, resources, views

TOOLKIT = Path(__file__).resolve().parents[2]
KIT = {"module": "example_kit", "path": "kit"}
PLUGIN = """from pathlib import Path
from queuekeeper import plugins
with Path({marker!r}).open("a") as marker: marker.write("loaded\\n")
def register(): plugins.COMMANDS["example"] = ("an example", lambda arguments, project: print("example ran") or 0)
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.base / "slots")}))
        self.root, self.marker = self.base / "project", self.base / "marker"
        self.make([KIT])

    def make(self, declared):
        (self.root / "kit").mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists(): subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "kit/example_kit.py").write_text(PLUGIN.format(marker=str(self.marker)))
        (self.root / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "example", "integration": "direct-main", "plugins": declared,
             "lanes": {"quick": {"command": ["true"]}, "nested": {"command": self.command("example")}}}))

    def command(self, *words):
        return [sys.executable, str(TOOLKIT / "bin/qk"), "--project", str(self.root), *words]


class Commands(Fixture):
    """Whole commands, each a process of its own, as a person or an agent starts them."""

    def qk(self, *words, **options):
        return subprocess.run(self.command(*words), capture_output=True, text=True, timeout=host_isolation.stretched(60),
                              stdin=subprocess.DEVNULL, **options)

    def loads(self):
        return self.marker.read_text().count("loaded") if self.marker.exists() else 0

    def test_help_version_and_readings_run_none_of_a_new_projects_code(self):
        for words in (["--version"], ["--help"], ["run", "--help"], ["queue", "status"], ["view", "--help"]):
            with self.subTest(words=words):
                done = self.qk(*words)
                self.assertEqual((done.returncode, self.loads()), (0, 0), done.stderr)
        self.assertIn("plugins allow", self.qk("queue", "status").stderr)
        self.assertNotIn("left out", self.qk("--version").stderr)

    def test_a_command_the_plugin_adds_says_why_it_is_missing_until_the_plugin_is_allowed(self):
        done = self.qk("example")
        self.assertEqual((done.returncode, self.loads()), (2, 0))
        self.assertIn("plugins allow", done.stderr)
        self.assertIn("allowed: \"example_kit\"", self.qk("plugins", "allow").stdout)
        self.assertEqual(self.loads(), 0)
        done = self.qk("example")
        self.assertEqual((done.returncode, done.stdout, self.loads()), (0, "example ran\n", 1), done.stderr)

    def test_running_a_lane_loads_the_plugin_there_and_in_its_commands_and_approves_it(self):
        done = self.qk("run", "--here", "nested")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.loads(), 2)
        self.assertNotIn("left out", done.stdout + done.stderr)
        self.assertEqual(self.qk("example").returncode, 0)

    def test_a_refused_plugin_loads_for_a_lane_and_stays_refused(self):
        self.qk("plugins", "refuse")
        self.assertEqual(self.qk("run", "--here", "nested").returncode, 0)
        self.assertEqual(self.loads(), 2)  # by the lane's own command too, for which only the run speaks
        self.assertIn("refused:", self.qk("plugins").stdout)
        self.assertEqual(self.qk("example").returncode, 2)

    def answered(self, answer, *words, before=b""):
        """(what the terminal showed, the command's status) for words started at a terminal of its own, where a person
        types answer once asked, and before ahead of that."""
        process, person = pty.fork()
        if not process:
            try: os.execv(sys.executable, self.command(*words))
            finally: os._exit(99)
        self.addCleanup(os.close, person)
        if before: os.write(person, before)
        said, deadline, asked = b"", time.monotonic() + host_isolation.stretched(60), False
        with contextlib.suppress(OSError):  # the terminal closes with the command
            while time.monotonic() < deadline:
                if not select.select([person], [], [], 1)[0]: continue
                if not (more := os.read(person, 65536)): break
                said += more
                if not asked and b"[y/n]" in said:
                    asked = True
                    os.write(person, answer)
        self.assertTrue(asked, said)
        return said, os.waitstatus_to_exitcode(os.waitpid(process, 0)[1])

    def test_a_person_at_a_terminal_is_asked_until_they_say_yes_or_no(self):
        for answer, before, status, kept in ((b"\n", b"", 2, "not approved"), (b"n\n", b"", 2, "refused"),
                                             (b"y\n", b"", 0, "allowed"), (b"y\n", b"git push\n", 0, "allowed")):
            with self.subTest(answer=answer, before=before):
                shutil.rmtree(self.base / "slots/project-plugins", True)
                said, ended = self.answered(answer, "example", before=before)
                self.assertEqual(ended, status, said)
                self.assertIn(b"example_kit", said)
                self.assertTrue(self.qk("plugins").stdout.startswith(f"{kept}:"))

    def test_ctrl_c_at_the_question_ends_the_command(self):
        said, ended = self.answered(b"\x03", "docs", "check")
        self.assertNotEqual(ended, 0)
        self.assertNotIn(b"left out", said)
        self.assertNotIn(b"passed", said)
        self.assertEqual(self.loads(), 0)

    def test_a_shipped_plugins_command_that_runs_the_project_loads_it(self):
        self.make(["queuekeeper_apple", KIT])
        done = self.qk("apple", "app", "build")  # the project configures no app, so it goes no further
        self.assertNotIn("left out", done.stderr)
        self.assertEqual(self.loads(), 1, done.stderr)


class Decisions(Fixture):
    def left_out(self, declared=(KIT,), root=None, **options):
        return [module for module, _ in plugin_approval.left_out(root or self.root, list(declared), **options)]

    def allow(self, *entries):
        plugin_approval.Approvals(self.root).keep([(entry["module"], entry["path"]) for entry in entries or [KIT]], True)

    def test_a_plugin_with_no_folder_needs_no_approval_and_keeps_no_record(self):
        self.assertEqual(self.left_out(["queuekeeper_apple", {"module": "queuekeeper_android"}]), [])
        self.assertFalse((self.base / "slots/project-plugins").exists())

    def test_an_approval_covers_the_folder_and_name_it_was_given_for(self):
        self.allow()
        self.assertEqual(self.left_out(), [])
        self.assertEqual(self.left_out([KIT, {"module": "other_kit", "path": "kit"}]), ["other_kit"])
        self.assertEqual(self.left_out([{**KIT, "path": "."}]), ["example_kit"])

    def test_an_approval_covers_the_projects_worktrees(self):
        self.allow()
        private, linked = self.root / ".git/worktrees/linked", self.base / "linked"
        private.mkdir(parents=True)
        linked.mkdir()
        (private / "commondir").write_text("../..\n")
        (linked / ".git").write_text(f"gitdir: {private}\n")
        self.assertEqual(self.left_out(root=linked), [])

    def test_a_choice_follows_the_clone_and_not_its_path(self):
        self.allow()
        self.root.rename(self.base / "moved")
        self.assertEqual(self.left_out(root=self.base / "moved"), [])
        self.make([KIT])  # another clone at the first one's path
        self.assertEqual(self.left_out(), ["example_kit"])

    def test_worktrees_of_a_bare_repository_are_one_project(self):
        # As the checkouts a dispatch makes on another Mac are, and a scratch worktree its lane makes there.
        bare, names = self.base / "bare.git", []
        for name in ("one", "two"):
            private, checkout = bare / "worktrees" / name, self.base / name
            private.mkdir(parents=True)
            checkout.mkdir()
            (private / "commondir").write_text("../..\n")
            (checkout / ".git").write_text(f"gitdir: {private}\n")
            names.append(plugin_approval.Approvals(checkout).name)
        self.assertEqual(names[0], names[1])
        with patch.dict(os.environ, {plugin_approval.RUNNING: names[0], offload_host.DISPATCHER: "Mac"}):
            self.assertEqual(self.left_out(root=self.base / "two"), [])

    def test_a_folder_that_cannot_be_read_is_approved_by_nothing(self):
        gone = self.base / "gone"
        self.assertEqual(self.left_out(root=gone, work=True), [])
        self.assertEqual(self.left_out(root=gone), ["example_kit"])
        self.assertFalse((self.base / "slots/project-plugins").exists())

    def test_a_record_that_cannot_be_read_approves_nothing(self):
        self.allow()
        path = plugin_approval.Approvals(self.root).path
        for text in ("", "[]", "{}", path.read_text().replace('"allowed": [', '"allowed": [3, ["example_kit"],').replace(
                '"example_kit",\n', '"another",\n')):
            path.write_text(text)
            self.assertEqual(self.left_out(), ["example_kit"], text)

    def test_the_projects_work_goes_on_when_its_approval_cannot_be_kept(self):
        with patch.object(plugin_approval.Approvals, "keep", side_effect=OSError):
            self.assertEqual(self.left_out(work=True), [])
        self.assertEqual(self.left_out(), ["example_kit"])

    def test_what_the_projects_work_starts_loads_them_and_approves_nothing(self):
        for name, value in ((plugin_approval.RUNNING, plugin_approval.Approvals(self.root).name),
                            (offload_host.DISPATCHER, "Mac")):
            with patch.dict(os.environ, {name: value}):
                self.assertEqual((self.left_out(), self.left_out(work=True)), ([], []))
        self.assertEqual(self.left_out(), ["example_kit"])

    def test_a_command_marked_as_the_projects_work_loads_them_whatever_its_words_say(self):
        # The merge queue asks `qk --version` whether the project's plugins load.
        with patch.dict(os.environ, plugin_approval.for_work(self.root)): self.assertEqual(self.left_out(), [])

    def test_one_projects_work_speaks_for_no_other(self):
        for more in ({}, {offload_host.DISPATCHER: "Mac"}):
            with patch.dict(os.environ, {plugin_approval.RUNNING: "another", **more}):
                self.assertEqual(self.left_out(work=True), [])
                self.assertEqual(self.left_out(), ["example_kit"])

    def test_work_that_read_the_record_before_a_refusal_does_not_undo_it(self):
        entries, early = [("example_kit", "kit")], plugin_approval.Approvals(self.root)
        plugin_approval.Approvals(self.root).keep(entries, False)
        early.keep(entries, True, unasked=True)
        self.assertEqual(plugin_approval.Approvals(self.root).refused, set(entries))

    def test_a_question_nobody_answers_records_nothing(self):
        person, terminal = pty.openpty()
        self.addCleanup(os.close, person)
        with os.fdopen(terminal) as stdin, patch.object(sys, "stdin", stdin), patch.object(plugin_approval, "ANSWER", 0), \
                patch.object(plugin_approval, "at_terminal", return_value=True), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(self.left_out(may_ask=True), ["example_kit"])
        self.assertFalse(plugin_approval.Approvals(self.root).path.exists())

    def test_a_job_in_the_background_of_a_terminal_is_not_asked(self):
        person, terminal = pty.openpty()
        self.addCleanup(os.close, person)
        with os.fdopen(terminal) as both, patch.object(sys, "stdin", both), patch.object(sys, "stderr", both):
            for group, asked in ((os.getpgrp(), True), (os.getpgrp() + 1, False)):
                with patch.object(os, "tcgetpgrp", return_value=group):
                    self.assertEqual(plugin_approval.at_terminal(), asked)

    def test_doctors_errors_say_that_a_plugin_was_left_out(self):
        with patch.object(config.hooks, "DOCTOR_CHECKS", []), patch.object(config.hooks, "LEFT_OUT", []):
            self.assertIn("example_kit", views.doctor_errors(str(self.root))["loadError"])

    def test_a_plugin_only_the_skipped_ones_folder_holds_is_skipped_with_it(self):
        resolved = [("example_kit", "/kit"), ("example_kit_more", None), ("json", None), ("other", "/other")]
        self.assertEqual(plugin_approval.without(resolved, [("example_kit", "kit")]), [("json", None), ("other", "/other")])

    def test_a_background_look_at_the_project_loads_only_what_is_approved(self):
        with patch.object(config.hooks, "load") as load, patch.object(config.hooks, "LEFT_OUT", []) as left:
            self.assertEqual(config.load_project_plugins(self.root), [("example_kit", "kit")])
            load.assert_called_once_with([])
            self.assertEqual(left, ["example_kit"])
            self.allow()
            self.assertEqual(config.load_project_plugins(self.root), [])
            load.assert_called_with([("example_kit", str(self.root / "kit"))])
            self.assertEqual(left, [])

    def test_which_commands_run_the_projects_work(self):
        for words in ("run gate", "admit -- make --help", "land --wait", "queue add", "remote run gate", "pr check 3"):
            self.assertTrue(plugin_approval.runs_work(words.split()), words)
        for words in ("", "--help", "run --help", "queue status", "queue wait qk1", "doctor", "remote passed", "apple xctest"):
            self.assertFalse(plugin_approval.runs_work(words.split()), words)
        self.assertTrue(plugin_approval.runs_work(["apple", "xctest"], {("apple", "xctest")}))
        self.assertFalse(plugin_approval.runs_work(["unity", "open", "--status"], {("unity", "open")}))

    def test_a_project_with_none_or_an_unreadable_configuration(self):
        self.make(["queuekeeper_apple"])
        with contextlib.redirect_stdout(StringIO()) as said: self.assertEqual(plugin_approval.main([], self.root), 0)
        self.assertIn("no plugins of its own", said.getvalue())
        (self.root / "queuekeeper.json").write_text("{")
        with contextlib.redirect_stderr(StringIO()): self.assertEqual(plugin_approval.main(["allow"], self.root), 2)

    def test_the_record_is_beside_the_admission_log(self):
        self.assertEqual(plugin_approval.Approvals(self.root).path.parent, resources.log_path().parent / "project-plugins")


if __name__ == "__main__":
    unittest.main()
