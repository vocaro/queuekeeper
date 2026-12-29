"""The Unity plugin: the editor a project pins, its lock, the licensing helper, a batch run that goes silent, and
the `qk unity` commands (vocaro/queuekeeper#6). No test starts, closes or signals a Unity process: the
process list and the launch are stand-ins."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # first, as every test module

from queuekeeper import config; from queuekeeper import disk; from queuekeeper import plugins; import queuekeeper_unity as unity
from queuekeeper import merge_queue as mq
from queuekeeper.lane_results import UNMEASURED, executed_tests
from test_support.queue import Fixture, run
from queuekeeper_unity import batch, commands, disk as unity_disk, doctor, editor, host, lane, licensing, project, \
    results, settings, unity_cli

unity.register()


def fake_editor(hub, version, executable=True):
    binary = Path(hub) / version / editor.BINARY
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    return host_isolation.executable(binary) if executable else binary


class Folder(unittest.TestCase):
    def setUp(self):
        # Resolved, as lsof and a process's command line name a path.
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def unity_project(self, version="6000.6.0f1", name="lab"):
        found = self.folder / "repo" / name
        (found / "ProjectSettings").mkdir(parents=True)
        (found / "Temp").mkdir()
        (found / "ProjectSettings/ProjectVersion.txt").write_text(
            f"m_EditorVersion: {version}\nm_EditorVersionWithRevision: {version} (abc)\n")
        return found


class EditorTests(Folder):
    def pick(self, hub, want):
        found = editor.resolve(self.folder / hub, want)
        return found.relative_to(self.folder / hub).parts[0] if found else None

    def test_the_pinned_editor_is_picked_over_a_newer_patch_beside_it(self):
        for version in ("6000.6.0f1", "6000.6.1f1"): fake_editor(self.folder / "hub", version)
        self.assertEqual(self.pick("hub", "6000.6.0f1"), "6000.6.0f1")

    def test_a_mac_without_the_pinned_editor_falls_back_to_its_newest_by_number(self):
        for version in ("6000.5.0f1", "6000.6.1f1"): fake_editor(self.folder / "absent", version)
        self.assertEqual(self.pick("absent", "6000.6.0f1"), "6000.6.1f1")
        for version in ("6000.9.0f1", "6000.10.0f1"): fake_editor(self.folder / "numeric", version)
        self.assertEqual(self.pick("numeric", "6000.6.0f1"), "6000.10.0f1")
        self.assertEqual(self.pick("numeric", None), "6000.10.0f1")

    def test_a_pinned_install_that_cannot_run_is_passed_over_and_an_empty_hub_finds_nothing(self):
        fake_editor(self.folder / "broken", "6000.6.0f1", executable=False)
        fake_editor(self.folder / "broken", "6000.6.1f1")
        self.assertEqual(self.pick("broken", "6000.6.0f1"), "6000.6.1f1")
        (self.folder / "empty").mkdir()
        self.assertIsNone(self.pick("empty", "6000.6.0f1"))
        self.assertIsNone(self.pick("missing", "6000.6.0f1"))

    def test_the_project_s_pin_is_read_and_an_editor_named_by_the_variable_is_taken_first(self):
        found = self.unity_project("6000.6.0f1")
        self.assertEqual(editor.pinned(found), "6000.6.0f1")
        self.assertIsNone(editor.pinned(self.folder / "nowhere"))
        pinned = fake_editor(self.folder / "hub", "6000.6.0f1")
        named = fake_editor(self.folder / "other", "6000.7.0f1")
        self.assertEqual(editor.find(found, {}, self.folder / "hub"), (pinned, "hub", "6000.6.0f1"))
        self.assertEqual(editor.find(found, {"UNITY": str(named)}, self.folder / "hub"), (named, "$UNITY", "6000.6.0f1"))
        self.assertEqual(editor.find(found, {"UNITY": "/no/such/editor"}, self.folder / "hub")[0], pinned)

    def test_a_run_says_when_its_editor_is_not_the_pinned_one(self):
        pinned = fake_editor(self.folder / "hub", "6000.6.0f1")
        newer = fake_editor(self.folder / "hub", "6000.6.1f1")
        self.assertIn("matches the pinned 6000.6.0f1", editor.described(pinned, "hub", "6000.6.0f1"))
        self.assertIn("WARNING", editor.described(newer, "hub", "6000.6.0f1"))
        self.assertEqual(editor.app(pinned), self.folder / "hub/6000.6.0f1/Unity.app")


class LockTests(Folder):
    """The five cases of an example project's tools/unity/test-with-editor-closed.sh."""

    def setUp(self):
        super().setUp()
        self.project = self.unity_project()
        self.lock = self.project / project.LOCK
        self.said = []

    def clear(self):
        return project.clear_stale_lock(self.project, say=self.said.append)

    def test_a_lock_no_process_holds_is_removed(self):
        self.lock.touch()
        self.assertEqual(self.clear(), project.CLEARED)
        self.assertFalse(self.lock.exists())
        self.assertIn("cleared stale", self.said[0])

    def test_a_lock_a_process_holds_open_is_kept_and_its_holder_named(self):
        self.lock.touch()
        with open(self.lock) as held:
            holder = subprocess.Popen(["sleep", "60"], stdin=held)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        for _ in range(50):
            if str(holder.pid) in subprocess.run(["lsof", "-w", "-t", "--", str(self.lock)], capture_output=True,
                                                 text=True).stdout.split(): break
            time.sleep(0.1)
        else: self.skipTest("could not make a process hold the lock file")
        with self.assertRaises(project.Held) as refused: self.clear()
        self.assertIn(holder.pid, refused.exception.pids)
        self.assertIn(str(holder.pid), str(refused.exception))
        self.assertTrue(self.lock.exists())

    def test_an_lsof_that_cannot_answer_is_not_proof_and_the_lock_stays(self):
        # It fails as a denied one does: an error and exit 1, which is also its status for "no holders".
        (self.folder / "bin").mkdir()
        host_isolation.executable(
            self.folder / "bin/lsof",
            '#!/bin/sh\necho "lsof: cannot read process table: Operation not permitted" >&2\nexit 1\n')
        self.lock.touch()
        with patch.dict(os.environ, {"PATH": f"{self.folder / 'bin'}:{os.environ['PATH']}"}):
            self.assertEqual(self.clear(), project.KEPT)
        self.assertTrue(self.lock.exists())
        self.assertIn("could not ask lsof", self.said[0])
        self.assertIn("Operation not permitted", self.said[0])

    def test_no_lock_is_no_notice(self):
        self.assertEqual(self.clear(), project.ABSENT)
        self.assertEqual(self.said, [])

    def test_a_lock_whose_path_uses_a_symlink_is_kept_with_what_it_points_to(self):
        other = self.folder / "other-lock"
        other.touch()
        self.lock.symlink_to(other)
        self.assertEqual(self.clear(), project.KEPT)
        self.assertTrue(self.lock.is_symlink() and other.exists())
        self.assertIn("symlink", self.said[0])


class ProcessTests(unittest.TestCase):
    FOUND = [(11, "/Applications/Unity/Hub/Editor/6/Unity.app/Contents/MacOS/Unity -projectPath /w/one/lab"),
             (12, "/Applications/Unity/Hub/Editor/6/Unity.app/Contents/MacOS/Unity -batchMode -projectPath /w/one/lab -x"),
             (13, "/Applications/Unity/Hub/Editor/6/Unity.app/Contents/MacOS/Unity -projectPath /w/two/lab")]

    def test_editors_are_matched_by_their_own_project_path_and_a_batch_run_is_not_a_window(self):
        mine = project.on("/w/one/lab", self.FOUND)
        self.assertEqual([pid for pid, _ in mine], [11, 12])
        self.assertEqual([pid for pid, _ in project.interactive(mine)], [11])

    def test_a_process_list_that_cannot_be_read_is_not_an_empty_one(self):
        denied = subprocess.CompletedProcess([], 3, "", "pgrep: Cannot get process list")
        with patch.object(subprocess, "run", return_value=denied), self.assertRaises(project.Unreadable):
            project.editors()
        none = subprocess.CompletedProcess([], 1, "", "")
        listed = subprocess.CompletedProcess([], 0, "41 /x/Unity.app/Contents/MacOS/Unity -projectPath /p\n", "")
        with patch.object(subprocess, "run", side_effect=[none, listed]):
            self.assertEqual(project.editors(), [])
            self.assertEqual(project.editors(), [(41, "/x/Unity.app/Contents/MacOS/Unity -projectPath /p")])


class LicensingTests(unittest.TestCase):
    def repair(self, editors, helpers, alive=()):
        """What repair said and signaled, with the Mac's editors, helpers and the helpers that stay alive."""
        said, signaled = [], []
        with patch.object(project, "editors", return_value=editors), \
                patch.object(project, "pgrep", return_value=[(pid, "helper") for pid in helpers]), \
                patch.object(os, "kill", side_effect=lambda pid, sent: signaled.append((pid, sent))), \
                patch.object(licensing, "alive", side_effect=lambda pid: pid in alive):
            stopped = licensing.repair(say=said.append, pause=lambda seconds: None)
        return stopped, said, signaled

    def test_an_orphaned_helper_is_asked_to_stop_and_never_killed(self):
        import signal
        stopped, said, signaled = self.repair([], [71])
        self.assertEqual((stopped, signaled), ([71], [(71, signal.SIGTERM)]))
        self.assertIn("pid=71", said[0])

    def test_a_helper_is_left_alone_while_any_editor_runs_and_nothing_is_done_without_one(self):
        self.assertEqual(self.repair([(5, "Unity")], [71]), ([], [], []))
        self.assertEqual(self.repair([], []), ([], [], []))

    def test_a_helper_that_stays_or_a_list_that_cannot_be_read_stops_the_run(self):
        with self.assertRaisesRegex(licensing.Unrepaired, "not force-killed"): self.repair([], [71], alive=[71])
        with patch.object(project, "editors", side_effect=project.Unreadable("cannot inspect processes")), \
                self.assertRaisesRegex(licensing.Unrepaired, "no licensing repair attempted"):
            licensing.repair(say=lambda line: None)

    def test_a_log_says_when_licensing_never_started(self):
        self.assertTrue(licensing.never_started("x\nFound 0 entitlement groups\n"))
        self.assertTrue(licensing.never_started("attempt to write a readonly database"))
        self.assertFalse(licensing.never_started("Licensing initialized"))


class StepClock:
    """A clock that moves only when the watcher polls, by STEP a poll, so a loaded Mac cannot change what the
    watcher sees. With a writer that waits on gate files, it first waits for the writer's step to land in the log
    and then lets the writer take its next one, so the writer and the watcher go in lockstep."""
    STEP = 0.4

    def __init__(self, log=None):
        self.log, self.now, self.polls = log, 0.0, 0

    def __call__(self):
        if self.polls and self.log is not None:
            deadline = time.monotonic() + host_isolation.stretched(60)
            while (not self.log.exists() or self.log.stat().st_size < self.polls) and time.monotonic() < deadline:
                time.sleep(0.01)
            Path(f"{self.log}.gate{self.polls}").touch()
        if self.polls: self.now += self.STEP
        self.polls += 1
        return self.now


class BatchTests(Folder):
    def run_batch(self, script, quiet, clock=None):
        said = []
        log = self.folder / "run.log"
        extra = {} if clock is None else {"clock": clock}
        with patch.object(project, "editors", return_value=[]):
            status = batch.run([sys.executable, "-c", script, str(log)], log, self.folder, quiet=quiet, poll=0.1,
                               grace=2, say=said.append, **extra)
        return status, said

    def test_a_run_that_ends_gives_its_own_status(self):
        self.assertEqual(self.run_batch("import sys; sys.exit(7)", 30), (7, []))
        self.assertEqual(self.run_batch("pass", 30), (0, []))

    def test_a_run_whose_log_goes_silent_is_ended_and_one_that_keeps_writing_is_not(self):
        status, said = self.run_batch("import time; time.sleep(60)", 1.0, StepClock())
        self.assertEqual(status, batch.HUNG)
        self.assertIn("treating it as hung", said[0])
        # Eight writes, each taken only once the watcher has polled, over 3.2 watched seconds against 1 allowed.
        writing = ("import os, sys, time\n"
                   "for step in range(1, 9):\n"
                   "    open(sys.argv[1], 'a').write('.')\n"
                   "    while not os.path.exists(f'{sys.argv[1]}.gate{step}'): time.sleep(0.01)\n")
        self.assertEqual(self.run_batch(writing, 1.0, StepClock(self.folder / "run.log")), (0, []))

    def test_the_silence_allowed_is_ten_minutes_unless_the_variable_says(self):
        self.assertEqual(batch.quiet({}), 600)
        self.assertEqual(batch.quiet({"QUEUEKEEPER_UNITY_QUIET": "90"}), 90)
        self.assertEqual(batch.quiet({"QUEUEKEEPER_UNITY_QUIET": "soon"}), 600)


class SettingsTests(unittest.TestCase):
    BASE = {"schemaVersion": 1, "name": "Project", "plugins": ["queuekeeper_unity"]}

    def parse(self, **changes):
        return config.parse(json.dumps({**self.BASE, **changes}))

    def test_a_project_names_its_unity_project_and_layout(self):
        found = self.parse(unity={"project": "lab", "layout": "tools/layout.dwlt"})
        self.assertEqual(settings.project("/r", found), Path("/r/lab"))
        self.assertEqual(settings.layout("/r", found), Path("/r/tools/layout.dwlt"))
        self.assertEqual(settings.project("/r", self.parse()), Path("/r"))
        self.assertIsNone(settings.layout("/r", self.parse()))

    def test_a_path_outside_the_checkout_or_an_unknown_key_is_refused(self):
        for value in ({"project": "../lab"}, {"project": "/lab"}, {"project": ""}, {"project": 1}, {"editor": "x"}, "lab"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unity"):
                self.parse(unity=value)

    def test_the_key_without_the_plugin_is_refused_naming_it(self):
        with patch.dict(plugins.CONFIG_KEYS, {}, clear=True), patch.object(plugins, "LOADED", ["queuekeeper_unity"]), \
                self.assertRaisesRegex(ValueError, "unity is the queuekeeper_unity plugin's key"):
            self.parse(plugins=[], unity={"project": "lab"})

    def test_the_plugin_requires_the_desktop_plugin_and_adds_its_command(self):
        self.assertEqual(unity.REQUIRES, ("queuekeeper_mac_desktop",))
        self.assertIs(plugins.COMMANDS["unity"][1], commands.main)

    def test_the_schema_lists_the_key_s_own_keys(self):
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertEqual(set(schema["properties"]["unity"]["properties"]), settings.KEYS)


RESULTS = """<?xml version="1.0"?>
<test-run total="3" passed="{passed}" failed="{failed}" skipped="1" inconclusive="0">
  <test-case fullname="Lab.Grid.Wraps" result="Passed"/>
  <test-case fullname="Lab.Grid.Skips" result="Skipped"/>
  <test-case fullname="Lab.Grid.Clamps" result="{result}"><failure><message>  Expected: 4
  But was: 5</message></failure></test-case>
</test-run>
"""


class CommandTests(Folder):
    def setUp(self):
        super().setUp()
        self.project = self.unity_project()
        self.root = self.project.parent
        (self.root / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "Project", "plugins": ["queuekeeper_unity"],
            "unity": {"project": "lab", "layout": "layout.dwlt"}}))
        (self.root / "layout.dwlt").write_text("layout")
        self.binary = fake_editor(self.folder / "hub", "6000.6.0f1")
        self.client = self.binary.parent.parent / licensing.CLIENT
        self.client.parent.mkdir(parents=True)
        host_isolation.executable(self.client, '#!/bin/sh\n[ "$*" = --showEntitlements ] || exit 1\n'
                                  'echo "\tcom.unity.editor.headless"\n')
        self.editors = []
        self.launched = []
        self.signaled = []
        for target, name, stand_in in (
                (editor, "HUB", self.folder / "hub"),
                (project, "editors", lambda: list(self.editors)),
                (licensing, "repair", lambda say=None: []),
                (editor, "launch", lambda binary, found: self.launched.append((binary, found))),
                (os, "kill", self.kill)):
            self.enterContext(patch.object(target, name, stand_in))
        self.enterContext(patch.dict(os.environ))
        for variable in ("UNITY", commands.OPEN_VARIABLE, batch.VARIABLE): os.environ.pop(variable, None)

    def kill(self, pid, sent):
        self.signaled.append(pid)
        self.editors = [found for found in self.editors if found[0] != pid]

    def window(self, pid=31):
        return (pid, f"{self.binary} -projectPath {self.project}")

    def unity(self, *arguments):
        """(status, what it printed, what it warned of) for `qk unity ARGUMENTS` in the project."""
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            status = commands.main(list(arguments), str(self.root))
        return status, output.getvalue(), error.getvalue()

    def editor_writes(self, results=None, log=""):
        """Make the batch run a stand-in that writes the editor's log and, when given, its results."""
        def ran(command, log_path, found, **options):
            self.assertEqual(command[:4], [str(self.binary), "-batchmode", "-projectPath", str(self.project)])
            self.assertNotIn("-nographics", command)
            Path(log_path).write_text(log)
            if results: Path(command[command.index("-testResults") + 1]).write_text(results)
            return 0
        self.enterContext(patch.object(batch, "run", ran))

    def test_test_reports_the_counts_a_lane_reads_and_passes(self):
        self.editor_writes(RESULTS.format(passed=2, failed=0, result="Passed"))
        status, output, _ = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, 0)
        self.assertIn("2/3 passed, 0 failed", output)
        self.assertEqual(executed_tests(output), 2)
        self.assertTrue((self.folder / "out/tests.log").exists())

    def test_test_fails_naming_each_test_that_failed_with_its_first_line(self):
        self.editor_writes(RESULTS.format(passed=1, failed=1, result="Failed"))
        status, output, _ = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, 1)
        self.assertIn("Failed: Lab.Grid.Clamps", output)
        self.assertIn("Expected: 4", output)
        self.assertNotIn("Lab.Grid.Skips", output)

    def test_test_fails_on_compile_errors_and_on_no_results(self):
        self.editor_writes(log="Assets/A.cs(3,1): error CS0103: The name 'x' does not exist\n" * 2)
        status, _, error = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, 1)
        self.assertIn("1 compile error(s)", error)
        self.editor_writes(log="Something else broke\n")
        status, _, error = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, 1)
        self.assertIn("no test results were written", error)

    def test_test_is_unmeasured_when_licensing_never_started_or_the_run_hung(self):
        self.editor_writes(log="Found 0 entitlement groups\n")
        status, _, error = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, UNMEASURED)
        self.assertIn("licensing did not initialize", error)
        self.enterContext(patch.object(batch, "run", lambda *a, **k: batch.HUNG))
        status, _, error = self.unity("test", "--results", str(self.folder / "out"))
        self.assertEqual(status, UNMEASURED)
        self.assertIn("hung", error)

    def test_a_filter_runs_one_test_by_its_anchored_full_name_and_no_such_test_is_unmeasured(self):
        # The merge queue's rerun of one failed test alone (vocaro/queuekeeper#109).
        filters = []
        def ran(command, log_path, found, **options):
            filters.append(command[command.index("-testFilter") + 1])
            Path(log_path).write_text("")
            Path(command[command.index("-testResults") + 1]).write_text(self.written)
            return 0
        self.enterContext(patch.object(batch, "run", ran))
        name = "Lab.Grid.Clamps(1,2)"
        case = f'<test-case fullname="{name}" result="{{}}"/>'
        for result, status in (("Passed", 0), ("Failed", 1)):
            self.written = f'<test-run total="1" passed="{int(result == "Passed")}" ' \
                           f'failed="{int(result == "Failed")}">{case.format(result)}</test-run>'
            with self.subTest(result):
                self.assertEqual(self.unity("test", "--filter", name, "--results", str(self.folder / "out"))[0], status)
        self.assertEqual(filters[0], r"^Lab\.Grid\.Clamps\(1,2\)$")
        # A filter Unity matched no test with passes nothing, which is no verdict on the test.
        self.written = '<test-run total="0" passed="0" failed="0"></test-run>'
        status, _, error = self.unity("test", "--filter", name, "--results", str(self.folder / "out"))
        self.assertEqual(status, UNMEASURED)
        self.assertIn(f"name no test {name}", error)

    def test_test_starts_nothing_while_an_editor_has_the_project_or_this_mac_has_no_editor(self):
        self.enterContext(patch.object(batch, "run", lambda *a, **k: self.fail("a batch run started")))
        self.editors = [self.window()]
        status, _, error = self.unity("test")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("qk unity closed --", error)
        self.editors = [(32, f"{self.binary} -projectPath {self.folder}/other/lab")]
        with patch.object(editor, "HUB", self.folder / "no-hub"):
            status, _, error = self.unity("test")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("no Unity editor", error)

    def test_closed_closes_the_editor_runs_the_command_and_opens_the_editor_again(self):
        self.editors = [self.window(), (33, f"{self.binary} -projectPath {self.folder}/other/lab")]
        ran = self.folder / "ran"
        status, output, _ = self.unity("closed", "--", "sh", "-c", f"touch '{ran}'; exit 5")
        self.assertEqual((status, self.signaled), (5, [31]))
        self.assertTrue(ran.exists())
        self.assertEqual(self.launched, [(self.binary, self.project)])
        self.assertIn("command exit=5", output)

    def test_closed_with_no_editor_open_runs_the_command_without_a_stale_lock_and_opens_nothing(self):
        (self.project / project.LOCK).touch()
        seen = self.folder / "seen"
        probe = f"if [ -e '{self.project / project.LOCK}' ]; then echo present; else echo absent; fi > '{seen}'"
        status, output, error = self.unity("closed", "--", "sh", "-c", probe)
        self.assertEqual((status, seen.read_text().strip(), self.launched, self.signaled), (0, "absent", [], []))
        self.assertIn("running directly", output)
        self.assertIn("cleared stale", error)

    def test_closed_runs_nothing_when_the_editor_stays_or_the_lock_is_held(self):
        ran = self.folder / "ran"
        self.editors = [self.window()]
        with patch.object(os, "kill", lambda pid, sent: None), patch.object(commands, "CLOSE_WAIT", 4), \
                patch.object(commands.time, "sleep", lambda seconds: None):
            status, _, error = self.unity("closed", "--", "touch", str(ran))
        self.assertEqual((status, ran.exists(), self.launched), (UNMEASURED, False, []))
        self.assertIn("not force-killed", error)
        held = project.Held(self.project / project.LOCK, [99])
        with patch.object(project, "clear_stale_lock", side_effect=held):
            status, _, error = self.unity("closed", "--", "touch", str(ran))
        self.assertEqual((status, ran.exists(), self.launched), (UNMEASURED, False, []))
        self.assertIn("pid 31) was not opened again", error)

    def test_closed_takes_its_command_after_the_dashes_and_only_it_does(self):
        for arguments in (["closed"], ["closed", "--"], ["test", "--", "true"]):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                commands.main(arguments, str(self.root))

    def test_ready_becomes_the_command_once_a_batch_run_may_start(self):
        became = []
        self.enterContext(patch.object(commands, "replace", became.append))
        self.assertIsNone(self.unity("ready", "--", "check.sh", "--gates")[0])
        self.assertEqual(became, [["check.sh", "--gates"]])

    def test_no_license_stops_batch_work_before_the_command_or_editor_starts(self):
        # The licensing client on an unlicensed receiver exits successfully (vocaro/queuekeeper#123).
        host_isolation.executable(self.client, '#!/bin/sh\necho "No licenses were found."\n')
        self.enterContext(patch.object(commands, "replace", lambda command: self.fail("the command ran")))
        self.enterContext(patch.object(batch, "run", lambda *a, **k: self.fail("a batch run started")))
        log = self.folder / "gate.log"
        log.write_text("an earlier verdict")
        for arguments in (("ready", "--", "check.sh"), ("test",),
                          ("run", "--log", str(log), "--", str(self.binary), "-batchmode")):
            with self.subTest(arguments=arguments):
                status, _, error = self.unity(*arguments)
                self.assertEqual(status, UNMEASURED)
                self.assertIn("no licenses", error)
                self.assertIn("nothing ran", error)
        self.assertIn("no licenses", log.read_text())
        self.assertNotIn("earlier verdict", log.read_text())
        self.editors = [self.window()]
        ran = self.folder / "ran"
        status, _, error = self.unity("closed", "--", "touch", str(ran))
        self.assertEqual((status, self.signaled, ran.exists()), (UNMEASURED, [], False))
        self.assertIn("no licenses", error)

    def test_readiness_requires_the_selected_editors_batch_entitlement_and_keeps_license_details_private(self):
        other = fake_editor(self.folder / "elsewhere", "6000.5.0f1")
        os.environ["UNITY"] = str(other)
        client = other.parent.parent / licensing.CLIENT
        client.parent.mkdir(parents=True)
        self.enterContext(patch.object(commands, "replace", lambda command: self.fail("the command ran")))
        for response in ("", "com.unity.editor.ui", "com.unity.editor.headless.extra",
                         "Missing entitlement com.unity.editor.headless"):
            with self.subTest(response=response):
                host_isolation.executable(client, f'#!/bin/sh\necho private-info >&2\necho private-id\necho "{response}"\n')
                status, output, error = self.unity("ready", "--", "check.sh")
                self.assertEqual(status, UNMEASURED)
                self.assertIn("batch entitlement", error)
                self.assertNotIn("private-", output + error)

    def test_a_missing_failed_or_silent_licensing_client_gives_no_verdict(self):
        self.enterContext(patch.object(commands, "replace", lambda command: self.fail("the command ran")))
        self.client.unlink()
        status, _, error = self.unity("ready", "--", "check.sh")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("could not check", error)
        host_isolation.executable(self.client, '#!/bin/sh\necho com.unity.editor.headless\nexit 14\n')
        status, _, error = self.unity("ready", "--", "check.sh")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("licensing client exit 14", error)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("client", 20)) as ask:
            status, _, error = self.unity("ready", "--", "check.sh")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("did not answer", error)
        self.assertEqual(ask.call_args.kwargs["timeout"], 20)

    def test_run_checks_the_command_s_editor_even_when_the_project_pins_a_licensed_one(self):
        other = fake_editor(self.folder / "other", "6000.5.0f1")
        link = self.folder / "Unity"
        link.symlink_to(other)
        self.enterContext(patch.object(batch, "run", lambda *a, **k: self.fail("a batch run started")))
        status, _, error = self.unity("run", "--log", str(self.folder / "run.log"), "--", str(link), "-batchmode")
        self.assertEqual(status, UNMEASURED)
        self.assertIn(str(other.parent.parent / licensing.CLIENT), error)

    def test_ready_runs_nothing_while_an_editor_has_the_project_or_its_lock_is_held(self):
        self.enterContext(patch.object(commands, "replace", lambda command: self.fail("the command ran")))
        self.editors = [self.window()]
        status, _, error = self.unity("ready", "--", "check.sh")
        self.assertEqual(status, UNMEASURED)
        self.assertIn("Unity is running on", error)
        self.editors = []
        with patch.object(project, "clear_stale_lock", side_effect=project.Held(self.project / project.LOCK, [99])):
            self.assertEqual(self.unity("ready", "--", "check.sh")[0], UNMEASURED)
        with patch.object(licensing, "repair", side_effect=licensing.Unrepaired("the helper stayed")):
            self.assertEqual(self.unity("ready", "--", "check.sh")[0], UNMEASURED)

    def test_exclusive_readiness_runs_nothing_while_an_editor_on_any_project_is_in_play_mode(self):
        became = []
        self.enterContext(patch.object(commands, "replace", became.append))
        other = (41, f"{self.binary} -projectPath /w/other/lab")
        self.editors = [other]
        states = {"/w/other/lab": unity_cli.PLAYING}
        self.enterContext(patch.object(unity_cli, "play_mode", lambda found: states.get(str(found))))
        status, _, error = self.unity("ready", "--exclusive", "--", "check.sh")
        self.assertEqual((status, became), (UNMEASURED, []))
        self.assertIn("a Unity editor is in Play mode (process 41 on /w/other/lab)", error)
        # Without --exclusive another project's editor is no concern, and one that cannot be asked is not held
        # against the run.
        self.assertIsNone(self.unity("ready", "--", "check.sh")[0])
        states.clear()
        self.assertIsNone(self.unity("ready", "--exclusive", "--", "check.sh")[0])
        states["/w/other/lab"] = unity_cli.PAUSED
        self.assertIsNone(self.unity("ready", "--exclusive", "--", "check.sh")[0])
        self.assertEqual(became, [["check.sh"]] * 3)

    def test_editor_prints_the_pinned_binary_alone_and_is_unmeasured_without_one(self):
        status, output, error = self.unity("editor")
        self.assertEqual((status, output), (0, f"{self.binary}\n"))
        self.assertIn("matches the pinned 6000.6.0f1", error)
        with patch.object(editor, "HUB", self.folder / "none"):
            status, output, _ = self.unity("editor")
        self.assertEqual((status, output), (UNMEASURED, ""))

    def test_run_bounds_a_batch_run_by_its_log_and_gives_its_status_or_124(self):
        ran = []
        def run(command, log, found, **options):
            ran.append((command, Path(log), found, options["quiet"]))
            return self.ended
        self.enterContext(patch.object(batch, "run", run))
        os.environ["PATH"] = str(self.binary.parent) + os.pathsep + os.environ["PATH"]
        os.environ[batch.VARIABLE] = "45"
        for self.ended in (0, 7, batch.HUNG):
            self.assertEqual(self.unity("run", "--log", str(self.folder / "gate.log"), "--", "Unity", "-batchmode")[0],
                             self.ended)
        self.assertEqual(ran[0], (["Unity", "-batchmode"], self.folder / "gate.log", self.project, 45))
        with self.assertRaises(SystemExit): self.unity("run", "--log", "gate.log")

    def worktree(self, linked=True):
        own = self.folder / ("git/worktrees/w" if linked else "git")
        own.mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.object(commands, "git_directories", lambda root: (own, self.folder / "git")))
        return own / commands.MARKER

    def test_open_opens_a_linked_worktree_s_editor_once_with_the_project_s_layout(self):
        # Interactive opening remains available to refresh licensing.
        self.client.unlink()
        marker = self.worktree()
        status, output, _ = self.unity("open")
        self.assertEqual((status, self.launched), (0, [(self.binary, self.project)]))
        self.assertEqual((self.project / "UserSettings/Layouts/default-6000.dwlt").read_text(), "layout")
        self.assertIn("result=launched", marker.read_text())
        status, output, _ = self.unity("open")
        self.assertEqual((status, len(self.launched)), (0, 1))
        self.assertIn("already handled", output)
        self.unity("open", "--ensure")
        self.assertEqual(len(self.launched), 2)

    def test_open_keeps_a_layout_the_worktree_already_has(self):
        self.worktree()
        own = self.project / "UserSettings/Layouts/default-6000.dwlt"
        own.parent.mkdir(parents=True)
        own.write_text("mine")
        self.unity("open")
        self.assertEqual(own.read_text(), "mine")

    def test_open_does_nothing_in_the_main_checkout_or_for_a_session_that_declines(self):
        marker = self.worktree(linked=False)
        self.assertEqual(self.unity("open")[0], 0)
        marker = self.worktree()
        os.environ[commands.OPEN_VARIABLE] = "0"
        status, output, _ = self.unity("open")
        self.assertEqual((status, self.launched, marker.exists()), (0, [], False))
        self.assertIn("QUEUEKEEPER_UNITY_OPEN=0", output)

    def test_open_finds_an_editor_already_open_and_status_only_looks(self):
        marker = self.worktree()
        self.assertEqual(self.unity("open", "--status")[0], 1)
        self.editors = [self.window()]
        self.assertEqual(self.unity("open", "--status")[0], 0)
        self.assertEqual((self.launched, marker.exists()), ([], False))
        self.assertEqual(self.unity("open")[0], 0)
        self.assertEqual(self.launched, [])
        self.assertIn("result=already-open", marker.read_text())

    def test_open_starts_no_editor_when_the_processes_cannot_be_read(self):
        self.worktree()
        with patch.object(project, "editors", side_effect=project.Unreadable("cannot inspect processes")):
            status, _, error = self.unity("open")
        self.assertEqual((status, self.launched), (UNMEASURED, []))
        self.assertIn("no editor was opened", error)

    def test_a_project_with_no_unity_project_where_it_says_is_told_the_key(self):
        (self.root / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "Project", "plugins": ["queuekeeper_unity"]}))
        status, _, error = self.unity("test")
        self.assertEqual(status, 2)
        self.assertIn('"unity": {"project": "lab"}', error)


class DoctorTests(Folder):
    def setUp(self):
        super().setUp()
        self.project = self.unity_project()
        self.config = {"unity": {"project": "lab"}, "lanes": {"gate": {"command": ["qk", "unity", "test"]}}}
        self.enterContext(patch.object(editor, "HUB", self.folder / "hub"))
        self.there = True
        self.enterContext(patch.object(doctor, "farm_macs", lambda: ("studio",)))
        self.enterContext(patch.object(doctor, "installed_there", lambda host, binary: self.there))
        self.signed_in = True
        self.enterContext(patch.object(unity_cli, "signed_in", lambda: self.signed_in))

    def warnings(self):
        return doctor.warnings(self.project.parent, self.config)

    def test_a_project_whose_pinned_editor_both_macs_have_is_warned_of_nothing(self):
        fake_editor(self.folder / "hub", "6000.6.0f1")
        self.assertEqual(self.warnings(), [])
        self.assertIn(doctor.warnings, plugins.DOCTOR)

    def test_a_mac_without_the_pinned_editor_is_named(self):
        fake_editor(self.folder / "hub", "6000.6.1f1")
        self.there = False
        here, there = self.warnings()
        self.assertIn("Unity 6000.6.0f1, which lab pins, is not installed on this Mac", here)
        self.assertIn("is not installed on studio", there)

    def test_a_farm_mac_that_could_not_be_asked_is_not_warned_of(self):
        fake_editor(self.folder / "hub", "6000.6.0f1")
        self.there = None
        self.assertEqual(self.warnings(), [])

    def test_a_hub_that_is_signed_out_is_warned_of_and_one_that_cannot_be_read_is_not(self):
        fake_editor(self.folder / "hub", "6000.6.0f1")
        self.signed_in = False
        self.assertIn("Unity Hub is not signed in on this Mac", self.warnings()[0])
        self.signed_in = None
        self.assertEqual(self.warnings(), [])

    def test_a_lane_that_runs_without_a_graphics_device_is_named(self):
        fake_editor(self.folder / "hub", "6000.6.0f1")
        self.config["lanes"]["fast"] = {"command": ["Unity", "-batchmode", "-nographics"]}
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("fast passes -nographics", self.warnings()[0])

    def test_a_missing_unity_project_or_pin_is_said(self):
        (self.project / "ProjectSettings/ProjectVersion.txt").write_text("")
        self.assertIn("pins no editor version", self.warnings()[0])
        self.config["unity"] = {"project": "elsewhere"}
        self.assertIn("there is no Unity project at", self.warnings()[0])


class DiskTests(Folder):
    NOW = 2_000_000_000

    def setUp(self):
        super().setUp()
        self.development = self.folder / "Development"
        self.main = self.development / "Game"
        self.lab = self.checkout(self.main)
        (self.main / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "Game", "plugins": ["queuekeeper_unity"], "unity": {"project": "lab"}}))

    def checkout(self, root):
        lab = root / "lab"
        for name in ("ProjectSettings", "Library", "Temp", "Logs"): (lab / name).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        # As a Unity project's .gitignore has it.
        (lab / ".gitignore").write_text("/[Ll]ibrary/\n/[Tt]emp/\n/[Ll]ogs/\n")
        for path in lab.rglob("*"): os.utime(path, (self.NOW - 10 * 86400,) * 2)
        os.utime(lab, (self.NOW - 10 * 86400,) * 2)
        return lab

    def items(self, processes=(), worktrees=()):
        host = disk.Host(home=self.folder, development=self.development, now=self.NOW, min_idle=86400,
                         processes=list(processes))
        listed = [{"worktree": str(self.main)}, *({"worktree": str(root)} for root in worktrees)]
        with patch.object(unity_disk.git_state, "worktrees", lambda checkout: listed):
            found = unity_disk.items(host, disk.Usage(host.processes), disk.Sizes(measure=False), {unity_disk.CATEGORY})
        return {item.path: item for item in found}

    def test_each_checkout_s_generated_folders_are_candidates_once_idle(self):
        other = self.folder / "worktrees/w"
        linked = self.checkout(other)
        found = self.items(worktrees=[other])
        self.assertEqual(set(found), {str(lab / name) for lab in (self.lab, linked) for name in ("Library", "Temp", "Logs")})
        library = found[str(self.lab / "Library")]
        self.assertEqual((library.status, library.command), (disk.CANDIDATE, ["rm", "-rf", "--", str(self.lab / "Library")]))
        self.assertIn("rebuilds on its next open", library.reason)

    def test_a_project_an_editor_has_open_keeps_its_folders_and_another_s_editor_does_not_count(self):
        mine = disk.Process(41, "Unity", args=f"/x/Unity.app/Contents/MacOS/Unity -projectPath {self.lab}")
        self.assertEqual({item.status for item in self.items([mine]).values()}, {disk.KEPT})
        self.assertIn("PID 41 has the project open", self.items([mine])[str(self.lab / "Library")].reason)
        theirs = disk.Process(42, "Unity", args="/x/Unity.app/Contents/MacOS/Unity -projectPath /elsewhere/lab")
        self.assertEqual({item.status for item in self.items([theirs]).values()}, {disk.CANDIDATE})

    def test_a_folder_changed_lately_is_kept(self):
        os.utime(self.lab / "Library", (self.NOW - 60,) * 2)
        found = self.items()
        self.assertEqual(found[str(self.lab / "Library")].status, disk.KEPT)
        self.assertEqual(found[str(self.lab / "Temp")].status, disk.CANDIDATE)

    def git(self, *arguments):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                           GIT_AUTHOR_EMAIL="test@example.com", GIT_COMMITTER_NAME="Test",
                           GIT_COMMITTER_EMAIL="test@example.com")
        subprocess.run(["git", "-C", str(self.main), *arguments], check=True, capture_output=True, env=environment)

    def test_a_candidate_names_its_working_tree_and_delete_removes_it_there(self):
        # vocaro/queuekeeper#291: the inventory counted Library a candidate that --delete always skipped, being in a
        # working tree. A folder git ignores and tracks nothing in is generated state, which --delete now removes.
        (self.lab / "Library/ArtifactDB").write_text("cache")
        found = self.items()
        library = found[str(self.lab / "Library")]
        self.assertEqual((library.status, library.worktree), (disk.CANDIDATE, str(self.main)))
        ledger = self.folder / "ledger.jsonl"
        with contextlib.redirect_stdout(io.StringIO()):
            removed = disk.delete([library], lambda category: list(self.items().values()), ledger)
        self.assertEqual(removed, 1)
        self.assertFalse((self.lab / "Library").exists())
        self.assertTrue((self.lab / "ProjectSettings").is_dir() and (self.lab / "Temp").is_dir())
        self.assertEqual(json.loads(ledger.read_text())["outcome"], "removed")

    def test_a_folder_git_tracks_files_in_or_does_not_ignore_is_kept_and_never_removed(self):
        (self.lab / "Logs/editor.log").write_text("log")
        self.git("add", "-f", "lab/Logs/editor.log")
        (self.lab / ".gitignore").write_text("/[Ll]ogs/\n")
        found = self.items()
        for name, why in (("Logs", "git tracks files in it"), ("Library", "git does not ignore it"),
                          ("Temp", "git does not ignore it")):
            item = found[str(self.lab / name)]
            self.assertEqual((item.status, item.command, item.worktree), (disk.KEPT, None, None), name)
            self.assertIn(why, item.reason)
        # A candidate taken before git began to track a file in it is checked again, and refused, at removal.
        stale = disk.Item(unity_disk.CATEGORY, str(self.lab / "Logs"), disk.CANDIDATE, "test",
                          command=["rm", "-rf", "--", str(self.lab / "Logs")], worktree=str(self.main))
        ledger = self.folder / "ledger.jsonl"
        with contextlib.redirect_stdout(io.StringIO()):
            disk.delete([stale], lambda category: [stale], ledger)
        self.assertTrue((self.lab / "Logs/editor.log").exists())
        self.assertIn("skipped: a generated folder in a working tree, but git tracks files in it", ledger.read_text())

    def test_a_generated_folder_reached_through_a_link_or_in_a_nested_repository_is_never_removed(self):
        elsewhere = self.folder / "elsewhere"
        elsewhere.mkdir()
        (self.lab / "Library").rmdir()
        (self.lab / "Library").symlink_to(elsewhere)
        nested = self.lab / "Temp"
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        refused = {path: disk.generated_in_worktree(path, self.main) for path in
                   (self.lab / "Library", nested, self.lab / "Logs", self.main, self.folder / "outside")}
        self.assertEqual(refused[self.lab / "Library"], "behind a link")
        self.assertIn("inside a working tree other than", refused[nested])
        self.assertIsNone(refused[self.lab / "Logs"])
        self.assertIn("not inside the working tree", refused[self.main])
        self.assertIn("not inside the working tree", refused[self.folder / "outside"])

    def test_a_project_that_does_not_switch_the_plugin_on_lists_nothing(self):
        (self.main / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Game"}))
        self.assertEqual(self.items(), {})
        self.assertEqual(unity_disk.items(None, None, None, {"simulator"}), [])
        self.assertIn(unity_disk.CATEGORY, disk.CATEGORIES)


class LaneKeyTests(unittest.TestCase):
    BASE = {"schemaVersion": 1, "name": "Project"}

    def parse(self, value=True, listed=("queuekeeper_unity",)):
        lanes = {"gate": {"command": ["./check.sh"], "resource": "heavy", "unity": value}}
        return config.parse(json.dumps({**self.BASE, "plugins": list(listed), "lanes": lanes}))["lanes"]["gate"]

    def test_a_lane_that_says_unity_runs_under_the_readiness_check_and_no_other_does(self):
        gate = self.parse()
        wrapped = plugins.lane_command(gate, gate["command"])
        self.assertEqual(wrapped[1:], [str(config.TOOLKIT_ROOT / "bin/qk"), "unity", "ready", "--", "./check.sh"])
        self.assertTrue((config.TOOLKIT_ROOT / "bin/qk").exists())
        self.assertEqual(lane.UnityLane().command({"unity": False}, ["./check.sh"]), ["./check.sh"])
        self.assertEqual(plugins.lane_command({}, ["./check.sh"]), ["./check.sh"])
        self.assertFalse(plugins.reads_screen(gate))

    def test_an_exclusive_lane_is_also_checked_for_an_editor_in_play_mode(self):
        measured = {"command": ["./measure.sh"], "resource": "exclusive", "unity": True}
        self.assertEqual(plugins.lane_command(measured, measured["command"])[2:],
                         ["unity", "ready", "--exclusive", "--", "./measure.sh"])

    def test_the_key_takes_true_or_false_and_is_refused_by_name_without_the_plugin(self):
        with self.assertRaisesRegex(ValueError, "gate.unity must be true or false"): self.parse("yes")
        with patch.dict(plugins.LANE_KEYS, {}, clear=True), patch.object(plugins, "LOADED", ["queuekeeper_unity"]), \
                self.assertRaisesRegex(ValueError, "gate.unity is the queuekeeper_unity plugin's key"):
            self.parse(listed=())


class HostReadTests(Folder):
    HUB = "/Applications/Unity/Hub/Editor/6000.6.0f1/Unity.app/Contents/MacOS/Unity"
    # project -> the Play state its editor answers with; an editor not here cannot be asked.
    play = {}

    def read(self, editors, json_output=False):
        import argparse
        lines = []
        for version in ("6000.10.0f1", "6000.6.0f1"):
            if not (self.folder / "hub" / version).exists(): fake_editor(self.folder / "hub", version)
        with patch.object(editor, "HUB", self.folder / "hub"), patch.object(project, "editors", editors), \
                patch.object(unity_cli, "play_mode", lambda found: self.play.get(str(found))):
            status = host.read(argparse.Namespace(json=json_output), out=lines.append)
        return status, lines

    def test_it_lists_each_editor_with_its_project_and_the_versions_installed(self):
        running = [(11, f"{self.HUB} -projectPath /w/one/lab"),
                   (12, f"{self.HUB} -batchMode -projectPath /w/My Game/lab -runTests -testPlatform EditMode")]
        status, lines = self.read(lambda: running)
        self.assertEqual(status, 0)
        self.assertEqual(lines, ["installed: 6000.6.0f1, 6000.10.0f1",
                                 "PID 11: editor, Unity 6000.6.0f1, on /w/one/lab",
                                 "PID 12: batch run, Unity 6000.6.0f1, on /w/My Game/lab"])
        found = json.loads(self.read(lambda: running, json_output=True)[1][0])
        self.assertEqual(found["editors"][1], {"pid": 12, "project": "/w/My Game/lab", "version": "6000.6.0f1", "batch": True})

    def test_it_says_which_editors_are_in_play_mode_and_asks_no_batch_run(self):
        running = [(11, f"{self.HUB} -projectPath /w/one/lab"), (12, f"{self.HUB} -projectPath /w/two/lab"),
                   (13, f"{self.HUB} -projectPath /w/three/lab"), (14, f"{self.HUB} -batchmode -projectPath /w/four/lab")]
        self.play = {"/w/one/lab": unity_cli.PLAYING, "/w/two/lab": unity_cli.PAUSED, "/w/four/lab": unity_cli.PLAYING}
        _, lines = self.read(lambda: running)
        self.assertEqual(lines[1:], ["PID 11: editor, Unity 6000.6.0f1, on /w/one/lab, in Play mode",
                                     "PID 12: editor, Unity 6000.6.0f1, on /w/two/lab, paused in Play mode",
                                     "PID 13: editor, Unity 6000.6.0f1, on /w/three/lab",
                                     "PID 14: batch run, Unity 6000.6.0f1, on /w/four/lab"])
        found = json.loads(self.read(lambda: running, json_output=True)[1][0])["editors"]
        self.assertEqual([entry.get("play", "not asked") for entry in found],
                         [unity_cli.PLAYING, unity_cli.PAUSED, None, "not asked"])
        with patch.object(project, "editors", lambda: running), \
                patch.object(unity_cli, "play_mode", lambda found: self.play.get(str(found))):
            self.assertEqual([entry["pid"] for entry in host.in_play()], [11])

    def test_it_says_when_none_runs_and_when_the_processes_cannot_be_read(self):
        self.assertEqual(self.read(lambda: [])[1][1], "no Unity editor is running")
        def denied(): raise project.Unreadable("cannot inspect processes")
        status, lines = self.read(denied)
        self.assertEqual((status, lines), (2, ["queuekeeper: cannot inspect processes"]))
        self.assertIs(plugins.HOST_READS["editors"][2], host.read)


class UnityCliTests(Folder):
    """Unity's own command, a stand-in here that prints the reply a test gives it."""

    def command(self, reply, status=0):
        (self.folder / "reply").write_text(reply if isinstance(reply, str) else json.dumps(reply))
        (self.folder / "words").unlink(missing_ok=True)
        stand_in = host_isolation.executable(self.folder / "unity", "#!/bin/sh\n"
            f'echo "$@" > "{self.folder}/words"\ncat "{self.folder}/reply"\nexit {status}\n')
        self.enterContext(patch.dict(os.environ, {unity_cli.VARIABLE: str(stand_in)}))

    def test_the_hub_s_sign_in_is_read_and_one_that_cannot_be_read_is_neither_answer(self):
        def auth(**found): return {"success": True, "data": {"auth": found}}
        self.command(auth(loggedIn=True, sessionState="active"))
        self.assertIs(unity_cli.signed_in(), True)
        self.assertEqual((self.folder / "words").read_text().split(), ["doctor", "--format", "json"])
        self.command(auth(loggedIn=False, sessionState="none"))
        self.assertIs(unity_cli.signed_in(), False)
        # As the command answers in a session that may not read the keychain (this Mac, 2026-11-12).
        self.command(auth(loggedIn=False, sessionState="unreadable"))
        self.assertIsNone(unity_cli.signed_in())
        for reply in ("not JSON", {"success": True, "data": {}}, []):
            self.command(reply)
            self.assertIsNone(unity_cli.signed_in())

    def test_an_editor_s_play_state_is_found_wherever_the_reply_holds_it(self):
        self.command({"success": True, "data": {"result": {"playMode": "Playing", "isCompiling": False}}})
        self.assertEqual(unity_cli.play_mode("/w/My Game/lab"), unity_cli.PLAYING)
        self.assertEqual((self.folder / "words").read_text().strip(),
                         "command editor_status --project-path /w/My Game/lab --format json")
        self.command({"success": True, "data": {"result": json.dumps({"playMode": "stopped"})}})
        self.assertEqual(unity_cli.play_mode("/w/lab"), unity_cli.STOPPED)
        self.command({"success": True, "data": [{"state": {"playMode": "paused"}}]})
        self.assertEqual(unity_cli.play_mode("/w/lab"), unity_cli.PAUSED)

    def test_an_editor_that_cannot_be_asked_has_no_play_state(self):
        self.command({"success": False, "errors": [{"code": "STATUS_NO_INSTANCES"}], "data": {"playMode": "playing"}}, 1)
        self.assertIsNone(unity_cli.play_mode("/w/lab"))
        for reply in ({"success": True, "data": {"result": "ok"}}, {"success": True, "data": {"playMode": "dreaming"}}, ""):
            self.command(reply)
            self.assertIsNone(unity_cli.play_mode("/w/lab"))
        with patch.dict(os.environ, {unity_cli.VARIABLE: ""}), patch.object(unity_cli, "INSTALLED", self.folder / "none"), \
                patch.object(unity_cli.shutil, "which", lambda name: None):
            self.assertIsNone(unity_cli.binary())
            self.assertIsNone(unity_cli.play_mode("/w/lab"))
            self.assertIsNone(unity_cli.signed_in())


TIMED = """<?xml version="1.0"?>
<test-run total="3" passed="1" failed="1" skipped="1">
  <test-suite name="Lab">
    <test-case fullname="Lab.Grid.Wraps" result="Passed" duration="0.0123"/>
    <test-case fullname="Lab.Grid.Skips" result="Skipped"><reason><message>needs a GPU</message></reason></test-case>
    <test-case fullname="Lab.Grid.Clamps" result="Failed" duration="1.5"><failure><message>  Expected: 4
  But was: 5</message></failure></test-case>
  </test-suite>
</test-run>
"""


class ResultsTests(Folder):
    def kept(self, lane, text):
        folder = self.folder / "results" / lane / results.FOLDER
        folder.mkdir(parents=True)
        (folder / results.FILE).write_text(text)
        return folder / results.FILE

    def test_a_lane_s_kept_run_is_printed_a_line_per_test_with_its_seconds_and_totals(self):
        path = self.kept("gate", TIMED)
        said = []
        results.report(self.folder / "results", out=said.append)
        self.assertEqual(said, [f"queuekeeper: per-test results in {path}:",
                                "unity: passed 0.012s Lab.Grid.Wraps",
                                "unity: skipped no time Lab.Grid.Skips (needs a GPU)",
                                "unity: failed 1.500s Lab.Grid.Clamps (Expected: 4)",
                                "unity: 1 passed, 1 failed, 1 skipped"])
        self.assertIn(results.report, plugins.REPORT_RESULTS)

    def test_a_group_s_lanes_are_each_printed_and_a_file_that_cannot_be_read_is_said(self):
        self.kept("edit", TIMED)
        broken = self.kept("play", "<test-run>")
        said = []
        results.report(self.folder / "results", out=said.append)
        self.assertEqual(len([line for line in said if "per-test results in" in line]), 1)
        self.assertIn(f"queuekeeper: {broken} could not be read", said[-1])
        results.report(self.folder / "none", out=said.append)

    def test_unity_test_keeps_its_run_where_the_report_reads_it(self):
        self.assertEqual(commands.results_folder(str(self.folder / "named")), self.folder / "named")
        with patch.dict(os.environ, {commands.RESULTS_VARIABLE: str(self.folder / "lane")}):
            self.assertEqual(commands.results_folder(None), self.folder / "lane" / results.FOLDER)


# A run's results.xml with a failed test twice, a test that erred, one that passed and one skipped.
FAILED_RESULTS = """<?xml version="1.0"?>
<test-run total="5" passed="1" failed="3" skipped="1">
  <test-suite type="TestFixture" fullname="Lab.Grid" result="Failed">
    <test-case fullname="Lab.Grid.Clamps" result="Failed"><failure><message>Expected: 4</message></failure></test-case>
    <test-case fullname="Lab.Grid.Wraps" result="Passed"/>
    <test-case fullname="Lab.Grid.Throws(2)" result="Failed" label="Error"><failure><message>boom</message></failure></test-case>
    <test-case fullname="Lab.Grid.Skips" result="Skipped"/>
    <test-case fullname="Lab.Grid.Clamps" result="Failed"/>
  </test-suite>
</test-run>
"""


class RerunTests(Folder):
    """What the Unity plugin gives the merge queue for a qk unity test lane (plugins.RERUNS): the tests a failed run
    failed, from the results.xml it kept, and the command that reruns one alone (vocaro/queuekeeper#109)."""
    LANE = {"command": ["python3", "scripts/qk", "unity", "test", "--platform", "PlayMode"], "unity": True}

    def kept(self, text):
        (self.folder / results.FOLDER).mkdir(exist_ok=True)
        (self.folder / results.FOLDER / results.FILE).write_text(text)

    def test_the_failed_and_erred_cases_are_named_by_full_name_once_each_in_order(self):
        self.kept(FAILED_RESULTS)
        self.assertEqual(results.failed(self.folder), (["Lab.Grid.Clamps", "Lab.Grid.Throws(2)"], None))

    def test_a_run_with_no_failed_case_or_no_readable_results_names_none(self):
        self.assertEqual(results.failed(self.folder), (None, "the lane kept no unity/results.xml in its results folder"))
        path = self.folder / results.FOLDER / results.FILE
        self.kept(RESULTS.format(passed=2, failed=0, result="Passed"))
        self.assertEqual(results.failed(self.folder), (None, f"{path} names no failed test"))
        self.kept("<test-run>")
        self.assertTrue(results.failed(self.folder)[1].startswith(f"{path} cannot be read: "))
        # -testFilter splits its value at ;, so such a test is not rerun alone.
        self.kept('<test-run><test-case fullname="Lab.A(&quot;x;y&quot;)" result="Failed"/></test-run>')
        self.assertIn("that -testFilter cannot run alone", results.failed(self.folder)[1])

    def test_a_qk_unity_test_lane_reruns_one_test_with_its_own_command_and_a_filter(self):
        found = plugins.lane_reruns(self.LANE)
        self.assertIsInstance(found, plugins.Reruns)
        self.assertEqual(found.rerun, [*self.LANE["command"], "--filter", "{test}"])
        self.assertIs(found.failed, results.failed)
        self.assertIsNotNone(results.reruns({"command": ["qk", "unity", "test", "--platform=EditMode", "--unadmitted"]}))

    def test_another_lane_or_an_option_a_rerun_does_not_know_gives_none(self):
        for command in (["./tools/verification/check.sh"], ["qk", "unittest", "-s", "tests"], ["qk", "unity", "open"],
                        ["qk", "unity", "test", "--results", "out"], ["qk", "unity", "test", "--platform"], "qk unity test"):
            with self.subTest(command): self.assertIsNone(plugins.lane_reruns({"command": command}))

    def parse(self, failed):
        lanes = {"gate": {**self.LANE, "failedTests": failed}, "docs": {"command": ["./docs.sh"], "failedTests": failed}}
        return config.parse(json.dumps({**LaneKeyTests.BASE, "plugins": ["queuekeeper_unity"], "lanes": lanes}))

    def test_a_qk_unity_test_lane_gives_its_paths_alone_and_another_lane_may_not(self):
        with self.assertRaisesRegex(ValueError, "docs.failedTests needs results and rerun.*paths alone"):
            self.parse({"paths": ["lab/Assets/"]})
        lanes = {"gate": {**self.LANE, "failedTests": {"paths": ["lab/Assets/"]}}}
        parsed = config.parse(json.dumps({**LaneKeyTests.BASE, "plugins": ["queuekeeper_unity"], "lanes": lanes}))
        lane_name, settings = mq.declared_failures(parsed["lanes"], "gate", [])
        self.assertEqual((lane_name, settings["paths"]), ("gate", ["lab/Assets/"]))
        self.assertEqual(settings["plugin"].rerun[-2:], ["--filter", "{test}"])
        # A lane with no failedTests is still rerun, with no paths, so its flakes are recorded before it bisects.
        self.assertEqual(mq.declared_failures({"gate": self.LANE}, "gate", [])[1].keys(), {"plugin"})


# A stand-in for `qk unity test` in a project's lane: it runs two tests, one that fails when the plan says so at its
# turn, and keeps Unity's results.xml under the lane's results folder; with --filter it runs that test alone.
UNITY_LANE = """import os, pathlib, sys

RUNS, PLAN = pathlib.Path({runs!r}), pathlib.Path({plan!r})
assert sys.argv[1:3] == ["unity", "test"], sys.argv


def sometimes():
    done = len(RUNS.read_text()) if RUNS.exists() else 0
    RUNS.write_text("x" * (done + 1))
    return (PLAN.read_text() if PLAN.exists() else "")[done:done + 1] != "F"


TESTS = {{"Lab.Grid.Sometimes": sometimes, "Lab.Grid.Steady": lambda: True}}
chosen = [sys.argv[sys.argv.index("--filter") + 1]] if "--filter" in sys.argv else list(TESTS)
passed = {{name: TESTS[name]() for name in chosen}}
for name, ok in passed.items(): print(("Passed: " if ok else "Failed: ") + name)
folder = os.environ.get("QUEUEKEEPER_RESULTS_DIR")
if folder and "--filter" not in sys.argv:
    cases = "".join(f'<test-case fullname="{{name}}" result="{{"Passed" if ok else "Failed"}}"/>' for name, ok in passed.items())
    (pathlib.Path(folder) / "unity").mkdir(parents=True, exist_ok=True)
    (pathlib.Path(folder) / "unity/results.xml").write_text(f"<test-run>{{cases}}</test-run>")
sys.exit(0 if all(passed.values()) else 1)
"""


class UnityFlakyReruns(Fixture):
    """A failed qk unity test lane's failed tests are rerun alone before a bisect, by the names the plugin reads from
    its results.xml and with its --filter, and one that passes alone is a flake, as a qk unittest lane's is
    (vocaro/queuekeeper#109). The lane's command is a stand-in for qk unity test: no Unity editor starts."""
    TEST = "Lab.Grid.Sometimes"

    def setUp(self):
        super().setUp()
        self.runs, self.plan = self.base / "runs", self.base / "plan"
        (self.repo / "tools").mkdir()
        (self.repo / "tools/qk").write_text(UNITY_LANE.format(runs=str(self.runs), plan=str(self.plan)))
        config = self.config()
        config["plugins"] = ["queuekeeper_unity"]
        config["lanes"]["gate"] = {"command": ["python3", "tools/qk", "unity", "test"], "timeout": 600,
                                   "failedTests": {"paths": ["tools/"]}}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", ".")
        run(self.repo, "git", "commit", "-qm", "Gate on qk unity test")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def worked(self):
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        return said.getvalue()

    def test_a_failed_test_that_passes_alone_is_a_flake_and_the_batch_lands(self):
        self.plan.write_text("F")
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        log = self.worked()
        self.assertIn(f": {self.TEST}; rerunning each alone up to {mq.RERUNS} times on that commit before a bisect", log)
        self.assertIn("no commit of the batch changes a path gate's tests depend on: landing the batch", log)
        self.assertEqual(len(self.runs.read_text()), 1 + mq.RERUNS)
        for identifier in ids:
            entry = self.state(identifier)
            self.assertEqual(entry["state"], "landed")
            [flake] = entry["flakes"]
            self.assertEqual(flake["test"], self.TEST)
            self.assertTrue(all(f"Passed: {self.TEST}" in Path(path).read_text() for path in flake["rerunLogs"]))
        [tracked] = self.tracked
        self.assertEqual(tracked["test"], self.TEST)

    def test_a_failed_test_that_fails_again_alone_is_no_flake(self):
        self.plan.write_text("FF")
        self.commit("a", "a")
        [identifier] = self.add("a")
        log = self.worked()
        self.assertIn(f"{self.TEST} failed again alone, on rerun 1 (exit 1), so the failure is real", log)
        self.assertEqual(len(self.runs.read_text()), 2)
        entry = self.state(identifier)
        self.assertNotEqual(entry["state"], "landed")
        self.assertNotIn("flakes", entry)
        self.assertEqual(self.tracked, [])


if __name__ == "__main__":
    unittest.main()
