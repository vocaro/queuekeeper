"""The merge queue against real Git repositories: which Queuekeeper runs the queue, its toolkit copy and the checks before queueing."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import cli, config as configuration, lane_coverage, merge_queue as mq, offload_host, packaged
import host_isolation
from host_isolation import stretched

from test_support.queue import FLAGGED, Fixture, Replaced, accepting_lane_key, run
from test_support.queue_parts import BOTH_HERE, installed_qk_refuses, launcher_process, under_launcher

shard_by = "class"


# What qk land runs before it queues, which Fixture leaves out but PreflightBeforeQueued puts back.
PREFLIGHT_BEFORE_QUEUED = mq.preflight_before_queued


class BareQueuekeeperWordRuns(Fixture):
    """qk run starts a lane whose command begins with the bare word qk by the selected toolkit's bin/qk, in a project
    with no launcher of its own, alone and in a group, and its receipt keeps the configured words
    (vocaro/queuekeeper#340)."""
    PASSING = "import unittest\n\nclass A(unittest.TestCase):\n    def test_one(self):\n        pass\n"

    def setUp(self):
        super().setUp()
        (self.repo / "scripts/qk").unlink()
        (self.repo / "scripts/tests").mkdir(parents=True)
        (self.repo / "scripts/tests/test_a.py").write_text(self.PASSING)
        installed_qk_refuses(self)

    def eng_run(self, *words):
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
            status = cli.main(["--project", str(self.repo), "run", "--here", *words])
        return status, said.getvalue()

    def lanes(self, lanes):
        config = self.config()
        config["lanes"].update(lanes)
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))

    def test_a_bare_qk_unittest_lane_runs_with_no_launcher(self):
        command = ["qk", "unittest", "-s", "scripts/tests", "-v"]
        self.lanes({"gate": {"command": command}})
        status, said = self.eng_run("gate")
        self.assertEqual(status, 0, said)
        receipt = json.loads((self.repo / ".build/queuekeeper/gate/source.json").read_text())
        self.assertEqual((receipt["outcome"], receipt["command"]), ("passed", command))
        self.assertIn("test_one", (self.repo / ".build/queuekeeper/gate/run.log").read_text())

    def test_each_start_names_the_toolkit_qk_run_selected(self):
        # The project's scripts/qk, put back, does not take the bare word; QUEUEKEEPER_ROOT names the toolkit.
        (self.repo / "scripts/qk").write_text("raise SystemExit('the project copy ran')\n")
        kit = self.base / "sent-toolkit"
        self.lanes({"gate": {"command": ["qk", "unittest", "-s", "scripts/tests"], "compileFirst": ["qk", "--version"]},
                    "member": {"command": ["qk", "docs", "check"]}, "other": {"command": ["true"]},
                    "group": {"parallel": ["member", "other"]}})
        started = []
        def run(command, **options):
            started.append(list(command))
            Path(options["log_path"]).write_text("")
            return 0
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(kit)}), patch.object(cli.processes, "run", run):
            self.eng_run("gate")
            self.eng_run("group")
        qk = [sys.executable, str(kit / "bin/qk"), "--project", str(self.repo)]
        self.assertIn([*qk, "--version"], started)
        self.assertIn([*qk, "unittest", "-s", "scripts/tests"], started)
        self.assertIn([*qk, "docs", "check"], started)
        self.assertIn(["true"], started)
        self.assertFalse(any("scripts/qk" in word for command in started for word in command), started)


class UnprovisionedWhereTheGateRuns(Fixture):
    """A queue gate provisions its own checkout, and a provision failure there is the Mac's environment (#19)."""

    def test_a_docs_only_batch_provisions_its_admitted_check_after_the_quick_checks(self):
        config = self.config()
        (self.repo / ".git/info/exclude").write_text(".build/\n")
        steps = self.base / "steps"
        config["lanes"]["check"] = {"command": ["python3", "-c", (
            "from pathlib import Path; assert not Path('.build/provisioned').exists(); "
            f"Path({str(steps)!r}).open('a').write('check\\n')")]}
        config["lanes"]["provision"] = {"command": ["python3", "-c", (
            "from pathlib import Path; Path('.build/provisioned').touch(); "
            f"Path({str(steps)!r}).open('a').write('provision\\n')")]}
        config["lanes"]["examples"] = {"command": ["python3", "-c", (
            "from pathlib import Path; assert Path('.build/provisioned').exists(); "
            f"Path({str(steps)!r}).open('a').write('examples\\n')")], "here": "test runs in the worker checkout"}
        config["queue"]["preflight"] = ["check"]
        config["queue"]["unread"]["paths"]["doc/examples.md"] = {"why": "only the example check reads it",
                                                                  "lanes": ["examples"]}
        self.publish(config, "Add a provisioned documentation check")
        self.commit("doc/examples.md", "examples", content="# Examples\n")
        [identifier] = self.add("examples")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        state = self.state(identifier)
        self.assertEqual(state["state"], "landed", said.getvalue())
        self.assertEqual(state["docsOnly"], ["check", "docs", "examples"])
        self.assertEqual(steps.read_text(), "check\nprovision\nexamples\n")
        self.assertEqual(self.gates(), 0)

    def test_a_code_batch_provisions_the_gate_checkout_only_once(self):
        config = self.config()
        (self.repo / ".git/info/exclude").write_text(".build/\n")
        steps = self.base / "steps"
        # The gate checks the input in its own checkout, and the shared trace counts provision runs.
        config["lanes"]["provision"] = {"command": ["python3", "-c", (
            "from pathlib import Path; Path('.build/provisioned').touch(); "
            f"Path({str(steps)!r}).open('a').write('provision\\n')")]}
        config["lanes"]["gate"] = {"command": ["python3", "-c", (
            "from pathlib import Path; assert Path('.build/provisioned').exists(); "
            f"Path({str(steps)!r}).open('a').write('gate\\n')")], "here": "test runs in the worker checkout"}
        self.publish(config, "Add a provision lane")
        self.commit("fix", "fix", content="a labeled point\n")
        [identifier] = self.add("fix")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        self.assertEqual(self.state(identifier)["state"], "landed", said.getvalue())
        self.assertEqual(steps.read_text(), "provision\ngate\n")

    def test_a_gate_whose_checkout_cannot_be_provisioned_comes_back_identifying_the_missing_environment(self):
        config = self.config()
        config["lanes"]["provision"] = {"command": ["python3", "-c", "print('3 required inputs missing'); exit(4)"]}
        config["queue"]["noVerdictRuns"] = 1
        self.publish(config, "Add a provision lane")
        self.commit("fix", "fix", content="a labeled point\n")
        [identifier] = self.add("fix")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        # The gate's own command never ran, and the result names the missing environment.
        self.assertEqual(self.gates(), 0, said.getvalue())
        self.assertEqual(self.state(identifier)["state"], "failed", said.getvalue())
        self.assertNotIn("fix", self.main_files())
        held = self.state(identifier)["why"]
        checkout = mq.Queue(self.repo).checkout
        self.assertIn(f"the lanes gave no verdict in 1 run in a row, the last with exit {mq.remote.MISCONFIGURED}, this Mac "
                      f"({offload_host.mac_name()}) could not provision its checkout: the provision lane exited 4 in ", held)
        self.assertIn(f"so gate did not run here; its log is {checkout / '.build/queuekeeper/provision/run.log'}", held)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("3 required inputs missing", (checkout / ".build/queuekeeper/provision/run.log").read_text())
        self.assertNotIn("fail on this commit", held)
        self.assertNotIn("a shared host's configuration", held)

    def test_an_implicit_provision_step_for_a_configuration_change_gives_no_verdict(self):
        config = self.config()
        config["lanes"]["provision"] = {"command": ["python3", "-c", "print('inputs missing'); exit(4)"]}
        config["queue"]["noVerdictRuns"] = 1
        self.publish(config, "Add a provision lane")
        self.commit("queuekeeper.json", "reformat", content=json.dumps(config, indent=2))
        [identifier] = self.add("reformat")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said.getvalue())
        self.assertEqual(self.gates(), 0, said.getvalue())
        self.assertIn("gave no verdict in 1 run in a row, the last with exit 78", entry["why"])
        self.assertIn("the standalone provision lane exited 4", entry["why"])
        self.assertNotIn("fail on this commit", entry["why"])

    def test_provision_explicitly_selected_as_a_gate_lane_keeps_its_verdict(self):
        config = self.config()
        config["lanes"]["provision"] = {"command": ["python3", "-c", "exit(4)"]}
        config["queue"]["lanes"] = ["provision", "gate"]
        self.publish(config, "Select provision as a gate lane")
        self.commit("fix", "fix")
        [identifier] = self.add("fix")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said.getvalue())
        self.assertIn("fail on this commit", entry["why"])
        self.assertNotIn("gave no verdict", entry["why"])


class PinnedFolders(Fixture):
    """historical issue 497: a round pins each folder beside the project that its plugins load from at its
    origin/main, so that every lane of the round, and each qk command nested in one, loads one commit of it, whatever
    lands in the shared checkout or a session edits there meanwhile."""
    KIT = ("import os\n"
           "VALUE = {value!r}\n"
           "if VALUE == 'unloadable': raise RuntimeError('this kit needs a newer Queuekeeper')\n"
           "def register():\n"
           "    if os.environ.get('KIT_SEEN'): open(os.environ['KIT_SEEN'], 'a').write(VALUE + '\\n')\n")

    def setUp(self):
        super().setUp()
        self.kit_origin, self.kit, self.seen = self.base / "kit.git", self.base / "kit", self.base / "seen"
        run(self.base, "git", "init", "-q", "--bare", "-b", "main", str(self.kit_origin))
        run(self.base, "git", "clone", "-q", str(self.kit_origin), str(self.kit))
        self.one = self.kit_lands("one")
        seeing = patch.dict(os.environ, {"KIT_SEEN": str(self.seen)})
        seeing.start()
        self.addCleanup(seeing.stop)
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["plugins"] = [{"module": "fixture_kit", "path": "../kit/src/python"}]
        self.publish(config, "Load a plugin from a folder beside the project")

    def kit_lands(self, value, here=True):
        """A commit of the kit that says value, on its origin's main, and with here in the shared checkout too."""
        (self.kit / "src/python").mkdir(parents=True, exist_ok=True)
        (self.kit / "src/python/fixture_kit.py").write_text(self.KIT.format(value=value))
        run(self.kit, "git", "add", ".")
        run(self.kit, "git", "commit", "-qm", value)
        commit = run(self.kit, "git", "rev-parse", "HEAD")
        run(self.kit, "git", "push", "-q", "origin", "HEAD:main")
        if not here: run(self.kit, "git", "reset", "-q", "--hard", "HEAD~1")
        return commit

    def loaded(self):
        """What each qk command since the last look loaded of the kit."""
        found = set(self.seen.read_text().split()) if self.seen.exists() else set()
        self.seen.unlink(missing_ok=True)
        return found

    def round(self, name):
        self.commit(name, name, content="a labeled point\n")
        identifier, = self.add(name)
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.work()
        return identifier, said.getvalue()

    def test_a_fetch_of_a_folder_that_loses_a_ref_race_is_tried_again(self):
        """vocaro/queuekeeper#434, with Git's own words: another fetch moves origin/main of the kit's shared checkout
        after the round's fetch read it and before that fetch locks it."""
        two = self.kit_lands("two", here=False)
        run(self.kit, "git", "update-ref", mq.MAIN, self.one)
        # A commit the kit lacks, so that the fetch asks for a pack: it then waits for upload-pack to end before it
        # locks the ref, which the wrapper has moved by then, once.
        three = run(self.kit_origin, "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit-tree", f"{two}^{{tree}}", "-p", two, "-m", "three")
        run(self.kit_origin, "git", "update-ref", "refs/heads/main", three)
        racing = self.base / "racing-upload-pack"
        racing.write_text(f'#!/bin/sh\ngit-upload-pack "$@"\nstatus=$?\n'
                          f'git -C {shlex.quote(str(self.kit))} update-ref {mq.MAIN} {two} {self.one} 2>/dev/null\n'
                          'exit $status\n')
        host_isolation.executable(racing)
        run(self.kit, "git", "config", "remote.origin.uploadpack", str(racing))
        with patch.object(mq, "pause") as slept: identifier, said = self.round("raced")
        self.assertEqual(self.state(identifier)["state"], "landed", said)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.loaded(), {"two"})
        self.assertIn(f"error: cannot lock ref '{mq.MAIN}': is at {two} but expected {self.one}", said)
        self.assertIn(f"folders beside the project: kit at {three[:12]}", said)
        self.assertEqual([call.args[0] for call in slept.call_args_list], [mq.RACE_WAITS[0]])

    def test_a_ref_a_fetch_cannot_lock_for_another_reason_holds_at_once(self):
        def stale_lock():
            self.kit_lands("two", here=False)
            run(self.kit, "git", "update-ref", mq.MAIN, self.one)
            lock = self.kit / ".git" / f"{mq.MAIN}.lock"
            lock.write_text("")
            return lock.unlink

        def directory():
            run(self.kit, "git", "update-ref", "-d", mq.MAIN)
            run(self.kit, "git", "update-ref", f"{mq.MAIN}/inside", self.one)
            return lambda: None

        for name, broken, words in (("lock", stale_lock, "main.lock': File exists"),
                                    ("directory", directory, "unable to update local ref")):
            with self.subTest(name):
                mend = broken()
                with patch.object(mq, "pause") as slept: identifier, said = self.round(name)
                self.assertEqual(self.state(identifier)["state"], "queued", said)
                self.assertEqual(slept.call_args_list, [])
                self.assertIn(words, mq.Queue(self.repo).held())
                mend()
                mq.Queue(self.repo).hold_file.unlink()
                mq.remove(mq.Queue(self.repo), identifier, quiet=True)

    def test_every_lane_loads_origin_main_not_what_the_shared_checkout_holds(self):
        # A session's edit in the shared checkout, and then a landing that the checkout has not followed.
        (self.kit / "src/python/fixture_kit.py").write_text(self.KIT.format(value="a session's edit"))
        first, said = self.round("first")
        self.assertEqual(self.state(first)["state"], "landed")
        self.assertEqual(self.loaded(), {"one"})
        self.assertIn(f"folders beside the project: kit at {self.one[:12]}", said)
        run(self.kit, "git", "checkout", "-q", "--", ".")
        two = self.kit_lands("two", here=False)
        second, said = self.round("second")
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertEqual(self.loaded(), {"two"})
        self.assertIn(f"folders beside the project: kit at {two[:12]}", said)
        self.assertEqual(json.loads((mq.Queue(self.repo).directory / mq.PINS_STARTED).read_text())["siblings"],
                         {"kit": two})

    def test_gates_the_batch_with_its_own_pin_then_keeps_it_on_main(self):
        two = self.kit_lands("two", here=False)
        # After the second release the shared checkout is still at one, and the floating ref moves again.
        run(self.kit, "git", "reset", "-q", "--hard", two)
        three = self.kit_lands("three", here=False)
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["siblings"] = {"kit": {"variable": "KIT_ROOT", "revision": self.one}}
        config["lanes"]["gate"]["command"] = ["python3", "-c", """
import json, os, subprocess
from pathlib import Path
settings = json.loads(Path('queuekeeper.json').read_text())
root = Path(os.environ['KIT_ROOT'])
declared = settings['siblings']['kit']
expected = declared['revision'] if isinstance(declared, dict) else os.environ['KIT_FLOATING']
assert subprocess.check_output(['git', '-C', root, 'rev-parse', 'HEAD'], text=True).strip() == expected
"""]
        self.publish(config, "Declare the initial kit revision")
        for branch, selected, expected in (("bump-pin", {"variable": "KIT_ROOT", "revision": two}, two),
                                           ("return-to-floating", "KIT_ROOT", three)):
            with self.subTest(branch=branch), patch.dict(os.environ, {"KIT_FLOATING": three}):
                config["siblings"]["kit"] = selected
                tip = self.commit("queuekeeper.json", branch, content=json.dumps(config))
                if isinstance(selected, dict):
                    status, printed, _ = mq.preflight_run(mq.Queue(self.repo), self.repo, tip, "gate")
                    self.assertEqual(status, 0, printed)
                [entry] = self.add(branch)
                self.loaded()
                self.assertEqual(self.work(), 0)
                self.assertEqual(self.state(entry)["state"], "landed")
                checkout = mq.Queue(self.repo).checkout
                receipt = json.loads((checkout / ".build/queuekeeper/gate/source.json").read_text())
                self.assertEqual(receipt["siblings"]["kit"]["commit"], expected)
        self.assertEqual(run(self.kit, "git", "rev-parse", "HEAD"), two)

    def test_a_candidate_whose_floating_folder_cannot_be_fetched_gates_with_the_origin_main_held(self):
        """vocaro/queuekeeper#450: never with the shared checkout as it stands, and with no verdict on the entry."""
        two = self.kit_lands("two", here=False)
        (self.kit / "src/python/fixture_kit.py").write_text(self.KIT.format(value="edited"))
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["siblings"] = {"kit": {"variable": "KIT_ROOT", "revision": self.one}}
        self.publish(config, "Declare the initial kit revision")
        config["siblings"]["kit"] = "KIT_ROOT"
        self.commit("queuekeeper.json", "float", content=json.dumps(config))
        [entry] = self.add("float")
        run(self.kit, "git", "remote", "set-url", "origin", str(self.base / "unreachable.git"))
        self.loaded()
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.work()
        receipt = json.loads((mq.Queue(self.repo).checkout / ".build/queuekeeper/gate/source.json").read_text())
        self.assertEqual(receipt["siblings"]["kit"]["commit"], two)
        self.assertNotIn("edited", self.loaded())
        self.assertIn(f"the evaluated tree loads kit at {two[:12]}, the origin/main this Mac already held, as "
                      "fetching it failed (", said.getvalue())
        self.assertEqual(self.state(entry)["state"], "landed", said.getvalue())

    def unavailable_exact_pin(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["siblings"] = {"kit": {"variable": "KIT_ROOT", "revision": self.one}}
        self.publish(config, "Declare the initial kit revision")
        two = run(self.kit_origin, "git", "commit-tree", f"{self.one}^{{tree}}", "-p", self.one, "-m", "two")
        run(self.kit_origin, "git", "update-ref", "refs/heads/two", two)
        config["siblings"]["kit"]["revision"] = two
        self.commit("queuekeeper.json", "new-pin", content=json.dumps(config))
        run(self.kit, "git", "remote", "set-url", "origin", str(self.base / "unreachable.git"))
        return two

    def assert_pin_fetch_held(self, entry, revision):
        self.assertEqual(self.state(entry)["state"], "queued")
        held = mq.Queue(self.repo).held()
        self.assertIn(f"kit could not be pinned at {revision}", held)
        self.assertIn("restore access to the sibling's origin", held)
        self.assertIn("none is sent back", held)

    def test_an_unreachable_sibling_origin_holds_until_the_candidate_pin_can_be_fetched(self):
        two = self.unavailable_exact_pin()
        [entry] = self.add("new-pin")
        self.work()
        self.assert_pin_fetch_held(entry, two)
        self.assertEqual(self.gates(), 0)

        run(self.kit, "git", "remote", "set-url", "origin", str(self.kit_origin))
        queue = mq.Queue(self.repo)
        queue.hold_file.unlink()
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "landed")
        receipt = json.loads((queue.checkout / ".build/queuekeeper/gate/source.json").read_text())
        self.assertEqual(receipt["siblings"]["kit"]["commit"], two)

    def test_an_unreachable_exact_pin_holds_an_entry_gated_alone(self):
        two = self.unavailable_exact_pin()
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            entry = mq.add(self.repo, "new-pin", alone=True)
        self.work()
        self.assert_pin_fetch_held(entry, two)
        self.assertEqual(self.gates(), 0)

    def test_an_unreachable_exact_pin_holds_an_entry_put_first_and_leaves_the_rest_queued(self):
        two = self.unavailable_exact_pin()
        self.commit("other", "other")
        [other] = self.add("other")
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            entry = mq.add(self.repo, "new-pin", front=True)
        self.work()
        self.assert_pin_fetch_held(entry, two)
        self.assertEqual(self.state(other)["state"], "queued")
        self.assertEqual(self.gates(), 0)

    def test_an_unreachable_exact_pin_holds_the_older_bisect_half(self):
        two = self.unavailable_exact_pin()
        self.commit("other", "other")
        entry, other = self.add("new-pin", "other")
        worker = mq.Worker(mq.Queue(self.repo))
        worker.limit, worker.suspects = 1, 2
        self.assertTrue(worker.round())
        self.assert_pin_fetch_held(entry, two)
        self.assertEqual(self.state(other)["state"], "queued")

    def test_an_unreachable_exact_pin_leaves_the_newer_bisect_half_queued_again(self):
        two = self.unavailable_exact_pin()
        self.commit("other", "other")
        other, entry = self.add("other", "new-pin")
        worker = mq.Worker(mq.Queue(self.repo))
        worker.limit, worker.suspects = 1, 2
        with (patch.object(mq, "apart", BOTH_HERE), patch.object(mq, "BESIDE_POLL", 0.02),
              patch.object(mq, "offerable", return_value=None), contextlib.redirect_stdout(io.StringIO()) as said):
            self.assertTrue(worker.round())
        self.assertIn(f"kit could not be pinned at {two}", said.getvalue())
        self.assertIn("queued again, behind the older half", said.getvalue())
        self.assertEqual(self.state(other)["state"], "landed", said.getvalue())
        self.assertEqual(self.state(entry)["state"], "queued", said.getvalue())

    def test_an_unreachable_exact_pin_holds_when_its_stacked_gate_is_adopted(self):
        two = self.unavailable_exact_pin()
        [entry] = self.add("new-pin")
        queue = mq.Queue(self.repo)
        worker = mq.Worker(queue)
        worker.prepare()
        worker.pin()
        base = mq.text(self.repo, "rev-parse", mq.MAIN)
        runner = mq.Beside(worker, label="stacked", settles=False)
        stack = mq.Stack(worker, runner, [self.state(entry)], base, ["gate"], (), paths=["queuekeeper.json"])
        self.assertTrue(stack.begin())
        try:
            worker.stacked = stack
            self.assertTrue(worker.round())
        finally:
            stack.wait()
        self.assert_pin_fetch_held(entry, two)
        self.assertEqual(self.gates(), 0)

    def test_a_candidate_pin_the_remote_rejects_does_not_gate_with_the_main_pin(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["siblings"] = {"kit": {"variable": "KIT_ROOT", "revision": self.one}}
        self.publish(config, "Declare the initial kit revision")
        config["siblings"]["kit"]["revision"] = "4" * 40
        self.commit("queuekeeper.json", "unavailable-pin", content=json.dumps(config))
        [entry] = self.add("unavailable-pin")
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(entry)["state"], "failed")
        self.assertEqual(self.gates(), 0)
        self.assertIsNone(mq.Queue(self.repo).held())
        log = Path(self.state(entry)["log"]).read_text()
        self.assertIn("kit could not be pinned at " + "4" * 40, log)
        self.assertIn("upload-pack: not our ref " + "4" * 40, log)

    def test_a_set_that_does_not_start_is_not_adopted_and_the_round_runs_with_the_last_that_did(self):
        first, _ = self.round("first")
        self.assertEqual(self.state(first)["state"], "landed")
        self.loaded()
        broken = self.kit_lands("unloadable")
        second, said = self.round("second")
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertIn(f"Queuekeeper does not start in the project at origin/main with kit at {broken[:12]}, each at "
                      "its origin/main", said)
        self.assertIn(f"this round runs with kit at {self.one[:12]}, which the last set that started held, and the "
                      "next round tries origin/main again", said)
        # Only the trial loaded the one that does not load, and it says nothing: every lane ran with the earlier.
        self.assertEqual(self.loaded(), {"one"})
        fixed = self.kit_lands("three")
        third, said = self.round("third")
        self.assertEqual(self.state(third)["state"], "landed")
        self.assertIn(f"folders beside the project: kit at {fixed[:12]}", said)
        self.assertEqual(self.loaded(), {"three"})

    def test_with_no_earlier_set_one_that_does_not_start_holds_for_a_session_and_sends_nothing_back(self):
        broken = self.kit_lands("unloadable")
        first, _ = self.round("first")
        self.assertEqual(self.state(first)["state"], "queued")
        self.assertEqual(self.gates(), 0)
        held = mq.Queue(self.repo).held()
        self.assertIn(f"for a session, not the owner: Queuekeeper does not start in the project at origin/main with "
                      f"kit at {broken[:12]}, each at its origin/main", held)
        self.assertIn("and no earlier set started: bring Queuekeeper and those folders to commits that work together, "
                      "which no entry of this queue can do", held)

    def test_a_worker_started_inside_a_pinned_run_makes_its_own_set(self):
        stale = json.dumps({"kit": {"commit": "4" * 40, "root": str(self.base / "gone")}})
        with patch.dict(os.environ, {mq.pins.VARIABLE: stale}):
            self.assertNotIn(mq.pins.VARIABLE, mq.environment())
            first, _ = self.round("first")
        self.assertEqual(self.state(first)["state"], "landed")
        self.assertEqual(self.loaded(), {"one"})


class QueuekeeperThatCannotStart(Fixture):
    """vocaro/queuekeeper#158: a lane in which Queuekeeper itself cannot start, as when a folder beside the project
    that one of its plugins loads from moves to a commit this Queuekeeper cannot load, tested no commit: the queue
    holds for a session with every entry waiting. On 2026-11-15 each such lane was a traceback with exit 1, and the
    queue bisected and sent back at least nine entries."""

    def setUp(self):
        super().setUp()
        # A plugin in a folder beside the project, which every lane's qk loads as it is now, whatever the commit.
        self.adapter = self.base / "adapter"
        self.adapter.mkdir()
        (self.adapter / "fixture_adapter.py").write_text(
            "from pathlib import Path\n"
            "if (Path(__file__).parent / 'moved').exists():\n"
            "    raise RuntimeError('Queuekeeper at /worker   predates standalone plugin composition')\n"
            "def register(): pass\n")
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["plugins"] = [{"module": "fixture_adapter", "path": str(self.adapter)}]
        self.publish(config, "Load a plugin from a folder beside the project")

    def qk(self, *words):
        return subprocess.run([sys.executable, "scripts/qk", *words], cwd=self.repo, capture_output=True, text=True)

    def test_a_command_whose_plugin_does_not_load_exits_70_and_says_so(self):
        (self.adapter / "moved").touch()
        ran = self.qk("run", "--here", "gate")
        self.assertEqual(ran.returncode, mq.lane_results.TOOL_NOT_STARTED, ran.stderr)
        self.assertIn("Traceback (most recent call last):", ran.stderr)
        self.assertIn("queuekeeper: could not start: RuntimeError: Queuekeeper at /worker predates standalone plugin "
                      "composition\n", ran.stderr)
        self.assertIn("says nothing of the project's commits (exit 70)", ran.stderr)
        self.assertEqual(self.gates(), 0)
        self.assertFalse((self.repo / ".build/queuekeeper/gate/source.json").exists())

    def test_the_queue_holds_and_blames_no_commit_and_the_entries_land_after_resume(self):
        (self.adapter / "moved").touch()
        self.commit("first", "first", content="a labeled point\n")
        self.commit("second", "second", content="a labeled line\n")
        ids = self.add("first", "second")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.gates(), 0)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["queued", "queued"])
        held = mq.Queue(self.repo).held()
        self.assertIn("for a session, not the owner: gate could not start: Queuekeeper itself did not start on "
                      "this Mac, before the lane's command, with exit 70: RuntimeError: Queuekeeper at /worker "
                      "predates standalone plugin composition. Its command never ran", held)
        self.assertIn("says nothing of the batch's commits and none is sent back", held)
        self.assertIn("bring Queuekeeper and the folders the project's plugins load from to commits that work "
                      "together", held)
        self.assertIn("qk queue resume", held)
        # Asked without the batch, it does not start either, so no entry is why (batch_stops_start).
        self.assertIn("none is sent back: Queuekeeper does not start on this Mac without the batch's commits either, "
                      "so no entry is why: bring Queuekeeper", held)
        self.assertNotIn("fail on this commit", held)
        # The cause gone, a resume lands them: nothing was sent back to be added again.
        (self.adapter / "moved").unlink()
        mq.Queue(self.repo).hold_file.unlink()
        with patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(identifier)["state"] for identifier in ids], ["landed", "landed"])
        self.assertLessEqual({"first", "second"}, self.main_files())
        self.assertIsNone(mq.Queue(self.repo).held())

    def breaking(self, branch):
        """A commit on branch that has the project load a plugin no folder holds, so that Queuekeeper starts on
        main and not on the commit."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["plugins"].append({"module": "absent_adapter", "path": str(self.adapter)})
        self.commit("queuekeeper.json", branch, content=json.dumps(config))

    def test_an_entry_whose_own_commit_stops_queuekeeper_is_sent_back_and_the_queue_is_not_held(self):
        # Queuekeeper starts on main alone, so the batch is why: bisected as a failed lane, with the good entry landed.
        self.breaking("breaks")
        self.commit("good", "good", content="a labeled point\n")
        breaks, good = self.add("breaks", "good")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.state(breaks)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(breaks)["why"])
        self.assertEqual(self.state(good)["state"], "landed")
        self.assertIn("good", self.main_files())
        self.assertNotIn("absent_adapter", run(self.repo, "git", "show", "origin/main:queuekeeper.json"))
        self.assertIn("without the batch, so the batch's commits stop it: a failure of theirs", said.getvalue())
        # No lane's command ran on the breaking commit: only the good entry's gate ran.
        self.assertEqual(self.gates(), 1)

    def test_only_a_start_without_the_batch_and_none_with_it_blames_the_batch(self):
        worker = mq.Worker(mq.Queue(self.repo))
        log = self.base / "round-gate.log"
        resets = []
        def asked(*answers):
            """batch_stops_start with each start answering in turn; the commits the checkout was reset to after."""
            del resets[:]
            with patch.object(mq.Worker, "starts", side_effect=list(answers)), \
                    patch.object(mq.Worker, "reset", lambda _, commit: resets.append(commit)):
                return worker.batch_stops_start("base", "head", log)
        # Here the lane itself showed that it does not start with the batch: only main is asked, and head restored.
        self.assertTrue(asked(True))
        self.assertEqual((resets, worker.probed), (["base", "head"], ""))
        self.assertFalse(asked(False))
        self.assertEqual(resets, ["base", "head"])
        self.assertIn("does not start on this Mac without the batch's commits either", worker.probed)
        # A start that says neither, as one that reached START_LIMIT, blames no entry and claims nothing.
        self.assertFalse(asked(None))
        self.assertEqual(worker.probed, "")
        # The lane ran on another Mac: a batch that starts here is not why, and main is not asked.
        worker.ran_on = "worker"
        self.assertFalse(asked(True))
        self.assertEqual(resets, [])
        self.assertIn("so the fault is in what that Mac holds", worker.probed)
        self.assertFalse(asked(None))
        self.assertEqual(worker.probed, "")
        # One that starts here at neither is the folders' fault here too; at main alone, the batch's.
        self.assertFalse(asked(False, False))
        self.assertTrue(asked(False, True))
        self.assertEqual(resets, ["base", "head"])

    def test_a_start_is_read_by_its_exit(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.repo
        log = self.base / "round-gate.log"
        self.assertIs(worker.starts(log), True)
        self.assertEqual(self.gates(), 0)
        (self.adapter / "moved").touch()
        self.assertIs(worker.starts(log), False)
        self.assertIn("queuekeeper: could not start: RuntimeError", (self.base / "round-gate-start.log").read_text())
        with patch.object(mq.processes, "run", side_effect=mq.processes.TimedOut("no end")):
            self.assertIsNone(worker.starts(log))
        with patch.object(mq.processes, "run", return_value=1): self.assertIsNone(worker.starts(log))

    def test_a_lane_whose_own_command_exits_70_still_sends_the_commit_back(self):
        # Negative control: the command ran, and qk run wrote the lane's receipt, so the status is the command's own.
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "-c", "import sys; sys.exit(70)"]}
        self.publish(config, "Change the gate")
        self.commit("fix", "fix", content="a labeled point\n")
        [identifier] = self.add("fix")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(identifier)["why"])
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_failing_lane_with_the_plugin_loaded_still_sends_the_commit_back(self):
        self.commit("bad", "bad")
        [identifier] = self.add("bad")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("the queue's lanes fail on this commit", self.state(identifier)["why"])
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_only_a_run_that_left_no_receipt_of_the_lane_is_queuekeepers_own(self):
        worker = mq.Worker(mq.Queue(self.repo))
        worker.checkout = self.base / "checkout"
        log = self.base / "round-gate.log"
        log.write_text("Traceback (most recent call last):\nqueuekeeper: could not start: ModuleNotFoundError: No "
                       "module named 'queuekeeper.apple'\n")
        said = "before the lane's command, with exit 70: ModuleNotFoundError: No module named 'queuekeeper.apple'"
        began = time.time()
        receipt = worker.checkout / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True)
        # Here: no receipt, or one an earlier run left, and the lane's command never ran.
        self.assertEqual(worker.tool_unstarted("gate", began, 70, None, log),
                         f"Queuekeeper itself did not start on this Mac, {said}")
        receipt.write_text("{}")
        os.utime(receipt, (began - 60, began - 60))
        self.assertIn("on this Mac", worker.tool_unstarted("gate", began, 70, None, log))
        # A receipt written since the lane began is of a command that ran and exited 70 itself.
        os.utime(receipt, (began + 1, began + 1))
        self.assertIsNone(worker.tool_unstarted("gate", began, 70, None, log))
        # Any other status is not Queuekeeper's.
        os.utime(receipt, (began - 60, began - 60))
        self.assertIsNone(worker.tool_unstarted("gate", began, 1, None, log))
        # On another Mac: the work stage's own exit, with no receipt of the lane come back.
        ran = self.base / "dispatch"
        ran.mkdir()
        def there(**result): (ran / "source.json").write_text(json.dumps({"host": "worker", "result": result}))
        there(stage="work", exitStatus=70, stopped=False)
        self.assertEqual(worker.tool_unstarted("gate", began, 70, ran, log),
                         f"Queuekeeper itself did not start there, {said}")
        there(stage="work", exitStatus=70, stopped=False, receipt={"outcome": "failed"})
        self.assertIsNone(worker.tool_unstarted("gate", began, 70, ran, log))
        there(stage="provision", exitStatus=70, stopped=False)
        self.assertIsNone(worker.tool_unstarted("gate", began, 70, ran, log))
        (ran / "source.json").unlink()
        self.assertIsNone(worker.tool_unstarted("gate", began, 70, ran, log))
        # The hold reads it only for that status.
        worker.tooling = "why"
        self.assertEqual(worker.unstarted(70), "why")
        self.assertIsNone(worker.unstarted(1))


class PreflightStoppedByRemoval(Fixture):
    """Withdraw an entry after its preflight lane's command has actually acquired admission (#301)."""

    def setUp(self):
        super().setUp()
        self.ready, self.release = self.base / "ready", self.base / "release"
        self.stopped = self.base / "stopped"
        self.first_done, self.next_done = self.base / "first-done", self.base / "next-done"
        config = self.config()
        command = [sys.executable, "-c", """
import os, pathlib, signal, sys, time

ready, release, stopped, first_done, next_done = map(pathlib.Path, sys.argv[1:])
assert os.environ["QUEUEKEEPER_RESOURCE_TOKEN"]

def stop(signum, frame):
    stopped.touch()
    sys.exit(128 + signum)

if pathlib.Path("hold-check").exists():
    signal.signal(signal.SIGTERM, stop)
    ready.touch()
    while not release.exists():
        time.sleep(0.02)
    first_done.touch()
else:
    next_done.touch()
""", *map(str, (self.ready, self.release, self.stopped, self.first_done, self.next_done))]
        config["lanes"]["check"] = {"command": command, "timeout": int(stretched(45))}
        config["queue"]["preflight"] = ["check"]
        self.publish(config, "Make the preflight lane wait in a chosen batch")
        self.guard = mq.resources.guard_path(os.environ)
        # The admitted run, as of a check that did not end unadmitted in time (Worker.quick, vocaro/queuekeeper#169).
        unadmitted = patch.object(mq.Worker, "quick", return_value=None)
        unadmitted.start()
        self.addCleanup(unadmitted.stop)

    def remove_during_check(self, testing, queued_branch=None):
        look, removed, polls = mq.Removal.look, [], 0

        def after_ready(removal):
            nonlocal polls
            if not self.ready.exists() or testing not in removal.ids:
                return look(removal)
            if not removed:
                self.assertTrue(mq.resources.guard_owners(os.environ), "check has no admission")
                self.assertEqual(self.state(testing)["state"], mq.TESTING)
                identifier = self.add(queued_branch)[0] if queued_branch else testing
                if queued_branch:
                    self.assertNotIn(identifier, removal.ids)
                    self.assertEqual(self.state(identifier)["state"], mq.QUEUED)
                mq.remove(mq.Queue(self.repo), identifier)
                removed.append(identifier)
            gone = look(removal)
            if queued_branch and not self.release.exists():
                self.assertFalse(gone)
                self.assertFalse(self.stopped.exists())
                polls += 1
                if polls == 3:
                    self.release.touch()
            return gone

        with patch.object(mq.Removal, "look", after_ready), patch.object(mq, "REMOVAL_POLL", 0.1), \
                patch.object(mq.Worker, "stack"), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0, said.getvalue())
        log = said.getvalue()
        self.assertEqual(len(removed), 1, log)
        self.assertEqual(self.state(removed[0])["state"], mq.REMOVED, log)
        self.assertFalse(self.guard.exists(), "check left an admission guard")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), 1, log)
        return removed[0], log

    def test_removing_a_testing_entry_stops_an_admitted_preflight_lane_and_the_survivor_lands(self):
        self.commit("hold-check", "withdrawn")
        self.commit("survives", "survivor")
        withdrawn, survivor = self.add("withdrawn", "survivor")
        _, log = self.remove_during_check(withdrawn)
        self.assertTrue(self.stopped.exists(), log)
        self.assertFalse(self.first_done.exists(), log)
        self.assertTrue(self.next_done.exists(), log)
        self.assertRegex(log, f"check: stopped[^\\n]*, as {withdrawn} left the queue")
        self.assertIn(f"{withdrawn} left the queue, which stopped the gate: gating what is left", log)
        self.assertNotIn("no verdict", log)
        self.assertEqual(self.state(survivor)["state"], mq.LANDED, log)
        self.assertNotIn("hold-check", self.main_files())
        self.assertIn("survives", self.main_files())

    def test_removing_an_entry_outside_the_batch_leaves_an_admitted_preflight_lane_running(self):
        self.commit("hold-check", "testing")
        self.commit("later", "queued")
        [testing] = self.add("testing")
        removed, log = self.remove_during_check(testing, queued_branch="queued")
        self.assertTrue(self.first_done.exists(), log)
        self.assertFalse(self.stopped.exists(), log)
        self.assertFalse(self.next_done.exists(), log)
        self.assertIn(f"removed {removed}", log)
        self.assertNotIn("check: stopped", log)
        self.assertEqual(self.state(testing)["state"], mq.LANDED, log)


class PreflightBeforeQueued(Fixture):
    """qk land and `qk queue add` run main's queue.preflight lanes, in order, on the entry's commits replayed onto
    origin/main, and refuse it on the first finding; a project that lists none has none, a
    lane named spelling among them (vocaro/queuekeeper#69)."""
    def setUp(self):
        super().setUp()
        real = patch.object(mq, "preflight_before_queued", PREFLIGHT_BEFORE_QUEUED)
        real.start()
        self.addCleanup(real.stop)

    def land(self, branch):
        """(the new entry's ID or None, what qk land said, the error it refused with or None), no worker started."""
        said, error = io.StringIO(), None
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try: mq.add(self.repo, branch)
            except mq.Refused as refused: error = str(refused)
        identifier = next((e["id"] for e in reversed(mq.Queue(self.repo).all())
                           if e["branch"] == branch and e["state"] in mq.WAITING), None)
        return identifier, said.getvalue(), error

    def preflight(self, *named, **lanes):
        """Give main the lanes, each a command, and queue.preflight naming named."""
        config = self.config()
        config["lanes"].update({name: {"command": command, "timeout": 60} for name, command in lanes.items()})
        config["queue"]["preflight"] = list(named)
        self.publish(config, "Name the preflight lanes")

    @staticmethod
    def finding(word, code=1):
        """A check that prints a finding naming word and exits code on a tree holding a file named fix, else 0."""
        return ["python3", "-c", f"import os, sys; found = os.path.exists('fix'); print('{word} ran'); "
                                 f"found and print('fix:1: {word} found it'); sys.exit({code} if found else 0)"]

    def test_a_finding_is_refused_with_its_findings_and_nothing_is_queued(self):
        self.preflight_check()
        self.commit("fix", "fix", content=FLAGGED)
        identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        self.assertEqual(run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue"), "")
        self.assertIn("is not queued: python3 check.py fails on it replayed onto origin/main", error)
        self.assertIn("fix:1: flag" + "ged", error)
        self.assertIn("Fix that and land it again", error)

    def test_an_entry_that_drops_a_lane_main_lists_is_told_to_land_that_first(self):
        """vocaro/queuekeeper#186: main's queue.preflight counts, so one commit cannot both drop a lane and what it
        reads. The refusal says so, and names the two landings."""
        config = self.preflight_check()
        self.commit("fix", "fix", content=FLAGGED)
        config["queue"]["preflight"] = []
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Drop the check")
        identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertIn("fix:1: flag" + "ged", error)
        self.assertIn("origin/main's queue.preflight lists check, and only main's list counts, so check ran as main "
                      "has it although this entry's queuekeeper.json leaves check out of its queue.preflight. Land the "
                      "change to queue.preflight and the check lane on its own first, and what check reads in a second "
                      "landing once that is on main", error)
        self.assertNotIn("Fix that and land it again", error)

    def test_an_entry_that_removes_a_lane_main_lists_is_refused_before_queueing(self):
        """vocaro/queuekeeper#473, #474, #475: the round would run main's list against the entry's lanes and fail with
        No configured lane. qk land refuses at once and names the two landings."""
        config = self.preflight_check()
        self.commit("fix", "fix")
        del config["lanes"]["check"]
        config["queue"]["preflight"] = []
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Remove the check")
        identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        self.assertIn("is not queued: it removes the check lane, which origin/main's queue.preflight lists", error)
        self.assertIn("leaves check out of its queue.preflight. Land the change to queue.preflight and the check lane "
                      "on its own first, and what check reads in a second landing once that is on main", error)

    def test_a_lane_kept_whose_listing_is_dropped_says_the_round_still_runs_it(self):
        config = self.preflight_check()
        self.commit("fix", "fix")
        config["queue"]["preflight"] = []
        config["lanes"]["check"]["command"] = ["python3", "gone.py"]
        config["lanes"]["check"]["labels"] = ["elsewhere"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Change the check")
        identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("so the round runs the check lane", said)
        self.assertIn("origin/main's queue.preflight lists check", said)

    def test_an_entry_that_changes_the_lane_is_told_the_same(self):
        config = self.preflight_check()
        self.commit("fix", "fix", content=FLAGGED)
        config["lanes"]["check"]["timeout"] = 30
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Change the check")
        _, _, error = self.land("fix")
        self.assertIn("although this entry's queuekeeper.json changes the check lane.", error)

    def test_a_clean_entry_is_queued_and_says_it_was_checked(self):
        # The positive control.
        self.preflight_check()
        self.commit("fix", "fix", content="a clean point\n")
        identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("check checked in", said)
        self.assertIn("python3 check.py passes on it", said)

    def test_an_entry_behind_main_is_checked_replayed_onto_it(self):
        self.preflight_check()
        old = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("other", "other")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("fix", "fix", content=FLAGGED, start=old)
        main = run(self.repo, "git", "rev-parse", "origin/main")
        identifier, _, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertIn(f"replayed onto origin/main at {main[:12]}", error)

    def test_the_lanes_run_in_order_and_the_first_finding_refuses(self):
        self.preflight("first", "second", first=["true"], second=self.finding("second"))
        self.commit("fix", "fix")
        identifier, said, error = self.land("fix")
        self.assertIsNone(identifier)
        self.assertIn("first checked in", said)
        self.assertIn("fix:1: second found it", error)

    def test_none_listed_checks_nothing(self):
        self.preflight()
        self.commit("fix", "fix")
        identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertNotIn("passes on it replayed onto origin/main", said)
        # qk land's trial integration says "queue: checked in"; a preflight lane names itself first.
        self.assertNotRegex(said, r"queue: \S+ checked in")

    def test_a_lane_named_spelling_that_queue_preflight_does_not_list_is_not_run(self):
        """vocaro/queuekeeper#69: the queue once ran a lane named spelling before it queued an entry, by its name alone.
        With no queue.preflight, the lane's finding refuses nothing, and nothing warns of a spelling check."""
        config = self.config()
        config["lanes"]["spelling"] = {"command": self.finding("spelling")}
        self.publish(config, "A spelling lane the queue does not list")
        self.assertNotIn("preflight", self.config()["queue"])
        self.commit("fix", "fix")
        identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertNotIn("spelling", said)
        # qk land's trial integration says "queue: checked in"; a preflight lane names itself first.
        self.assertNotRegex(said, r"queue: \S+ checked in")

    def test_a_lane_finds_the_projects_main_checkout(self):
        self.preflight("where", where=["python3", "-c", f"import os; print('at', os.environ['{mq.PROJECT_CHECKOUT_VARIABLE}']); "
                                                        "raise SystemExit(1 if os.path.exists('fix') else 0)"])
        self.commit("fix", "fix")
        _, _, error = self.land("fix")
        self.assertIn(f"at {self.repo.resolve()}", error)

    def test_a_lane_that_fails_with_no_finding_queues_the_entry(self):
        self.preflight("lint", lint=self.finding("lint", code=2))
        self.commit("fix", "fix")
        identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("exited 2 on it, which is no finding, so the round runs the lint lane", said)

    def test_a_failure_main_already_has_is_not_the_entrys(self):
        # main took a finding past the queue: an entry that adds a clean file is queued, and says why.
        self.preflight_check()
        run(self.repo, "git", "checkout", "-q", "main")
        (self.repo / "old").write_text(FLAGGED)
        run(self.repo, "git", "add", "old")
        run(self.repo, "git", "commit", "-qm", "Past the queue")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("other", "other")
        identifier, said, error = self.land("other")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("fails on origin/main at", said)

    def test_a_run_past_its_limit_queues_the_entry(self):
        self.preflight_check()
        self.commit("fix", "fix", content=FLAGGED)
        with patch.object(mq.processes, "run", side_effect=mq.processes.TimedOut("300 s")):
            identifier, said, error = self.land("fix")
        self.assertIsNone(error)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("could not check its check, so the round runs the check lane", said)


class LaggingCheckout(Fixture):
    """The main checkout's queuekeeper.json is behind origin/main, as ExampleProject's was (#96)."""
    def session(self, lagging, published=None):
        """Leave the main checkout on a commit with the configuration lagging, and in a session's worktree
        on branch fix a commit on top of origin/main, which holds the configuration published."""
        current = json.loads((self.repo / "queuekeeper.json").read_text())
        self.publish(lagging, "An older configuration")
        worktree = self.base / "session"
        run(self.repo, "git", "worktree", "add", "-q", "-b", "fix", str(worktree))
        (worktree / "queuekeeper.json").write_text(json.dumps(published or current))
        run(worktree, "git", "add", "queuekeeper.json")
        run(worktree, "git", "commit", "-q", "--allow-empty", "-m", "The newer configuration")
        run(worktree, "git", "push", "-q", "origin", "HEAD:main")
        (worktree / "fix").write_text("x")
        run(worktree, "git", "add", "fix")
        run(worktree, "git", "commit", "-qm", "Add fix")
        return worktree

    def land_from_another_project(self):
        other = self.base / "dependent"
        other.mkdir()
        (other / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "dependent"}))
        run(other, "git", "init", "-q")
        (other / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/qk", other / "scripts/qk")
        return subprocess.run(["python3", "scripts/qk", "land", "--repo", "project", "fix", "--wait",
                               "--limit", str(stretched(120))], cwd=other, capture_output=True, text=True)

    def test_a_gate_lane_only_origin_main_has_lets_the_commit_in(self):
        self.session({"schemaVersion": 1, "name": "fixture"})
        done = self.land_from_another_project()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fix", self.main_files())
        self.assertEqual(self.gates(), 1)

    def test_no_gate_lane_on_origin_main_is_refused_whatever_the_checkout_says(self):
        """The negative control: the checkout has a gate lane, and origin/main and the commit have none."""
        current = json.loads((self.repo / "queuekeeper.json").read_text())
        self.session(current, {"schemaVersion": 1, "name": "fixture"})
        done = self.land_from_another_project()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("nothing to run", done.stderr)
        self.assertEqual(mq.Queue(self.repo).all(), [])
        self.assertNotIn("fix", self.main_files())

    def test_no_gate_lane_anywhere_is_refused(self):
        lanes = {"schemaVersion": 1, "name": "fixture"}
        self.session(lanes, lanes)
        done = self.land_from_another_project()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("nothing to run", done.stderr)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_pull_request_on_origin_main_is_refused_whatever_the_checkout_says(self):
        current = json.loads((self.repo / "queuekeeper.json").read_text())
        self.session(current, {**current, "integration": "pull-request"})
        done = self.land_from_another_project()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pull request", done.stderr)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_the_worker_runs_no_lane_from_the_checkout(self):
        """The issue's open question: a gate that would fail, only in the main checkout, does not run."""
        current = json.loads((self.repo / "queuekeeper.json").read_text())
        # Either stale lane would fail, the checkout's preflight lane among them.
        failing_lanes = {lane: {"command": ["false"]} for lane in ("gate", "check")}
        self.session({**current, "lanes": failing_lanes, "queue": {**current["queue"], "preflight": ["check"]}}, current)
        done = self.land_from_another_project()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fix", self.main_files())
        self.assertEqual(self.gates(), 1)

    def test_a_checkout_behind_the_commit_that_added_its_configuration_is_still_the_project(self):
        """--repo names the project when only origin/main holds queuekeeper.json, the main checkout being on a
        commit from before it, as ExampleProject's was (#188)."""
        worktree = self.base / "session"
        run(self.repo, "git", "worktree", "add", "-q", "-b", "fix", str(worktree), "origin/main")
        (worktree / "fix").write_text("x")
        run(worktree, "git", "add", "fix")
        run(worktree, "git", "commit", "-qm", "Add fix")
        run(self.repo, "git", "checkout", "-q", "--orphan", "before")
        run(self.repo, "git", "rm", "-rqf", ".")
        run(self.repo, "git", "commit", "-q", "--allow-empty", "-m", "Before Queuekeeper")
        self.assertFalse((self.repo / "queuekeeper.json").exists())
        self.assertEqual(mq.repository(self.repo, str(self.repo)), self.repo.resolve())
        done = self.land_from_another_project()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fix", self.main_files())

    def test_project_names_a_checkout_behind_the_commit_that_added_its_configuration(self):
        """--project takes such a checkout for the queue's commands too, which read origin/main (#204)."""
        worktree = self.base / "session"
        run(self.repo, "git", "worktree", "add", "-q", "-b", "fix", str(worktree), "origin/main")
        (worktree / "fix").write_text("x")
        run(worktree, "git", "add", "fix")
        run(worktree, "git", "commit", "-qm", "Add fix")
        run(self.repo, "git", "checkout", "-q", "--orphan", "before")
        run(self.repo, "git", "rm", "-rqf", ".")
        run(self.repo, "git", "commit", "-q", "--allow-empty", "-m", "Before Queuekeeper")
        self.assertFalse((self.repo / "queuekeeper.json").exists())
        project = ["python3", str(ROOT / "scripts/qk"), "--project", str(self.repo)]
        # qk queue doctor exits 1 on any finding. It reads this Mac's memory from host_isolation's recording, not from
        # the Mac, whose swap and memory pressure a gate's own load raises (vocaro/queuekeeper#215), so it is healthy.
        for words in (["queue", "status", "--json"], ["queue", "placement", "gate", "--json"],
                      ["queue", "events", "--json"], ["queue", "doctor", "--json"]):
            done = subprocess.run([*project, *words], cwd=self.base, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{words}: {done.stdout}{done.stderr}")
        self.assertTrue(json.loads(done.stdout)["healthy"], done.stdout)
        # qk queue health answers by its exit status whether the Macs are healthy, and it reads the Mac this suite
        # runs on: at a memory pressure of warning, which a gate's own load brings, it says `slow` and exits 1
        # (vocaro/queuekeeper#221). What is checked here is that it read the project and answered, not that Mac.
        done = subprocess.run([*project, "queue", "health", "--json"], cwd=self.base, capture_output=True, text=True)
        self.assertIn(done.returncode, (0, 1), f"queue health: {done.stdout}{done.stderr}")
        self.assertEqual(json.loads(done.stdout)["exitStatus"], done.returncode, done.stdout)
        self.assertIn("verdict", json.loads(done.stdout))
        # A command that runs what the working tree holds says why it cannot, not only that the file is missing.
        for words in (["run", "gate"], ["doctor"]):
            done = subprocess.run([*project, *words], cwd=self.base, capture_output=True, text=True)
            self.assertEqual(done.returncode, 2, f"{words}: {done.stdout}{done.stderr}")
            self.assertIn("the checkout is behind the commit that added it", done.stderr)
            self.assertNotIn("Traceback", done.stderr)
        done = subprocess.run([*project, "land", "fix", "--wait", "--json", "--limit", str(stretched(120))],
                              cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fix", self.main_files())
        identifier = json.loads(done.stdout)["id"]
        for words in (["queue", "result", identifier, "--json"], ["queue", "wait", identifier, "--json"],
                      ["queue", "logs", identifier, "--json"]):
            done = subprocess.run([*project, *words], cwd=self.base, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{words}: {done.stdout}{done.stderr}")

    def test_a_checkout_too_old_for_this_toolkit_stops_no_worker(self):
        """The worker's --project is the main checkout, whose configuration must not even be checked."""
        worktree = self.session({"schemaVersion": 1, "name": "fixture", "hostedRepositories": []})
        with self.assertRaises(ValueError): configuration.load(self.repo)
        done = subprocess.run(["python3", "scripts/qk", "land", "fix", "--wait", "--limit", str(stretched(120))],
                              cwd=worktree, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fix", self.main_files())


class Changelogs(Fixture):
    """Branches that each add a line at the top of a section conflict in turn (#101)."""
    START = "# Release notes\n\n## Unreleased\n\n- old\n\n## 1.0\n\n- first\n"

    def setUp(self):
        super().setUp()
        self.commit("CHANGELOG.md", "start", self.START)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def changelog(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "show", "origin/main:CHANGELOG.md") + "\n"

    def top(self, line):
        return self.START.replace("- old\n", f"{line}\n- old\n", 1)

    def outcome(self, *contents, name="CHANGELOG.md"):
        """Land each content of name, on a branch of its own from the same commit, oldest first. Each is queued
        unchecked, so that the round decides, and qk land's trial of each against those ahead of it must agree
        with the round: refused just where the round sends it back."""
        for number, content in enumerate(contents): self.commit(name, f"b{number}", content)
        ids = self.add(*(f"b{number}" for number in range(len(contents))), checked=False)
        queue = mq.Queue(self.repo)
        entries, base = queue.all(), run(self.repo, "git", "rev-parse", "origin/main")
        refused = [mq.trial(queue, entry, entries[:index], base)["why"] is not None
                   for index, entry in enumerate(entries)]
        self.work()
        states = [self.state(identifier)["state"] for identifier in ids]
        self.assertEqual(refused, [state == "conflict" for state in states], states)
        return states

    def test_each_branch_lands_with_its_line_first_after_one_docs_pass(self):
        self.assertEqual(self.outcome(self.top("- a"), self.top("- b"), self.top("- c")), ["landed"] * 3)
        self.assertEqual(self.changelog(), self.START.replace("- old\n", "- c\n- b\n- a\n- old\n", 1))
        self.assertEqual(self.gates(), 0)
        self.assertEqual(len(list(mq.Queue(self.repo).logs.glob("*-docs.log"))), 1)
        self.assertEqual([entry["docsOnly"] for entry in mq.Queue(self.repo).all()],
                         [["docs"]] * 3)
        self.assertIsNone(mq.Queue(self.repo).held())
        # The first went in as it was; each settled one adds its very line beside other neighbors, which
        # Closeout's landed.sh proves resolved, so its branch goes unasked (#164).
        contained = lambda branch: mq.landing_proofs.contained(lambda *words: mq.git(self.repo, *words), "origin/main", branch)
        self.assertNotIn(contained("b0"), (None, mq.landing_proofs.RESOLVED))
        self.assertEqual([contained("b1"), contained("b2")], [mq.landing_proofs.RESOLVED] * 2)

    def test_a_settled_commit_keeps_its_message_and_author(self):
        for name, start in (("b0", self.top("- a")), ("b1", self.top("- b"))):
            self.commit("CHANGELOG.md", name, start)
        run(self.repo, "git", "commit", "-q", "--amend", "--author", "Other <other@example.com>", "-m",
            "Say b\n\n# Not a comment\n\nCloses #1.")
        self.add("b0", "b1")
        self.work()
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "log", "-1", "--format=%an|%B", "origin/main"),
                         "Other|Say b\n\n# Not a comment\n\nCloses #1.")

    def noted_start(self):
        """main's notes with a second list under its own heading, as this repository's changelog has."""
        start = self.START.replace("- old\n", "- old\n\n### Changes\n\n- change\n", 1)
        self.commit("CHANGELOG.md", "sections", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return start

    def test_notes_at_the_top_of_a_list_settle_with_and_without_blank_lines(self):
        """Two entries ahead add under another heading and one, with a blank line after it, at the top of the list;
        the entry behind adds there without one, and the reverse (vocaro/queuekeeper#633)."""
        start = self.noted_start()
        top = lambda added: start.replace("- old\n", added + "- old\n", 1)
        under = lambda added: start.replace("- change\n", added + "- change\n", 1)
        # A blank line both add after their notes is kept once; one only a side adds stays with it.
        for ahead, behind, kept in (("- a\n\n", "- b\n", "- b\n- a\n\n"), ("- a\n", "- b\n\n", "- b\n\n- a\n"),
                                    ("- a\n\n", "- b\n\n", "- b\n- a\n\n"), ("- a\n", "- b\n", "- b\n- a\n")):
            with self.subTest(ahead=ahead, behind=behind):
                run(self.repo, "git", "push", "-qf", "origin", "sections:main")
                shutil.rmtree(mq.Queue(self.repo).directory, ignore_errors=True)
                states = self.outcome(under("- c\n"), top(ahead), under("- d\n"), top(behind))
                self.assertEqual(states, ["landed"] * 4)
                self.assertEqual(self.changelog(), start.replace("- old\n", kept + "- old\n", 1)
                                 .replace("- change\n", "- d\n- c\n- change\n", 1))

    def test_qk_land_queues_a_note_without_a_blank_line_behind_one_with_it(self):
        start = self.noted_start()
        for name, added in (("b0", "- a\n\n"), ("b1", "- b\n"), ("b2", "- c\n")):
            self.commit("CHANGELOG.md", name, start.replace("- old\n", added + "- old\n", 1))
        ids = self.add("b0", "b1", "b2")
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 3)
        self.assertEqual(self.changelog(), start.replace("- old\n", "- c\n- b\n- a\n\n- old\n", 1))

    def test_a_reworded_line_beside_a_note_with_a_blank_line_comes_back(self):
        start = self.noted_start()
        states = self.outcome(start.replace("- old\n", "- a\n\n- old\n", 1), start.replace("- old\n", "- older\n", 1))
        self.assertEqual(states, ["landed", "conflict"])

    def test_paragraphs_set_off_by_a_blank_line_come_back(self):
        """Keeping both would run one paragraph into the other."""
        start = self.noted_start()
        for behind in ("Another paragraph.\n", "- b\n"):
            with self.subTest(behind=behind):
                run(self.repo, "git", "push", "-qf", "origin", "sections:main")
                shutil.rmtree(mq.Queue(self.repo).directory, ignore_errors=True)
                states = self.outcome(start.replace("- old\n", "A paragraph.\n\n- old\n", 1),
                                      start.replace("- old\n", behind + "- old\n", 1))
                self.assertEqual(states, ["landed", "conflict"])

    def test_a_branch_of_two_commits_settles_each(self):
        self.commit("CHANGELOG.md", "b0", self.top("- a"))
        self.commit("CHANGELOG.md", "b1", self.top("- b"))
        (self.repo / "other").write_text("x")
        run(self.repo, "git", "add", "other")
        run(self.repo, "git", "commit", "-qm", "Add other")
        (self.repo / "CHANGELOG.md").write_text(self.top("- c\n- b"))
        run(self.repo, "git", "add", "CHANGELOG.md")
        run(self.repo, "git", "commit", "-qm", "Add c")
        ids = self.add("b0", "b1")
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 2)
        self.assertEqual(self.changelog(), self.START.replace("- old\n", "- c\n- b\n- a\n- old\n", 1))

    def test_a_branch_that_rewords_its_own_line_lands_once(self):
        """ExampleLibrary's #938: its second commit changed the line its first added, which commit by commit read as
        a change to a line ahead of it (#130)."""
        self.commit("CHANGELOG.md", "b0", self.top("- a"))
        self.commit("CHANGELOG.md", "b1", self.top("- b"))
        (self.repo / "CHANGELOG.md").write_text(self.top("- b, reworded"))
        run(self.repo, "git", "commit", "-qam", "Reword b")
        ids = self.add("b0", "b1")
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 2)
        self.assertEqual(self.changelog(), self.START.replace("- old\n", "- b, reworded\n- a\n- old\n", 1))
        self.assertNotIn("kept", self.state(ids[0]))
        kept = self.state(ids[1])["kept"]
        self.assertEqual(len(kept), 2, kept)
        self.assertTrue(all("kept both sides of CHANGELOG.md" in line for line in kept), kept)
        self.assertIn("kept both sides of CHANGELOG.md", mq.describe(self.state(ids[1])))

    def test_a_branch_that_later_rewords_a_line_ahead_of_it_comes_back(self):
        self.commit("CHANGELOG.md", "b0", self.top("- a"))
        self.commit("CHANGELOG.md", "b1", self.top("- b"))
        (self.repo / "CHANGELOG.md").write_text(self.top("- b").replace("- old", "- old, reworded"))
        run(self.repo, "git", "commit", "-qam", "Reword old")
        ids = self.add("b0", "b1", checked=False)
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "conflict"])
        self.assertEqual(self.changelog(), self.top("- a"))

    def test_a_section_with_no_entries_yet(self):
        start = "# Release notes\n\n## Unreleased\n\n## 1.0\n\n- first\n"
        self.commit("CHANGELOG.md", "empty", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.outcome(*(start.replace("## 1.0", f"{line}\n\n## 1.0") for line in ("- a", "- b"))),
                         ["landed"] * 2)
        self.assertEqual(self.changelog(), start.replace("## 1.0", "- b\n- a\n\n## 1.0"))

    def test_a_real_conflict_in_the_changelog_comes_back(self):
        states = self.outcome(self.START.replace("- old", "- one"), self.START.replace("- old", "- two"))
        self.assertEqual(states, ["landed", "conflict"])
        self.assertEqual(self.changelog(), self.START.replace("- old", "- one"))

    def test_a_real_conflict_beside_an_added_line_comes_back_whole(self):
        ahead = self.top("- a").replace("- first", "- one")
        states = self.outcome(ahead, self.top("- b").replace("- first", "- two"))
        self.assertEqual(states, ["landed", "conflict"])
        self.assertEqual(self.changelog(), ahead)

    def test_entries_added_below_an_entry_land_with_the_new_first(self):
        """ExampleLibrary's #706: the entry ahead had put its line second, and so had the branch (#130)."""
        start = self.START.replace("- old\n", "- old\n- older\n", 1)
        self.commit("CHANGELOG.md", "longer", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        states = self.outcome(*(start.replace("- older", f"{line}\n- older") for line in ("- a", "- b")))
        self.assertEqual(states, ["landed"] * 2)
        self.assertEqual(self.changelog(), start.replace("- older", "- b\n- a\n- older"))

    def test_lines_added_below_what_is_no_entry_come_back(self):
        start = self.START.replace("- old\n", "Entries since 1.0.\n- old\n", 1)
        self.commit("CHANGELOG.md", "intro", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        states = self.outcome(*(start.replace("- old", f"{line}\n- old") for line in ("- a", "- b")))
        self.assertEqual(states, ["landed", "conflict"])

    def test_lines_that_start_no_entry_below_an_entry_come_back(self):
        """Keeping both would join the commit's wrapped line to the entry above it."""
        start = self.START.replace("- old\n", "- old\n- older\n", 1)
        self.commit("CHANGELOG.md", "longer", start)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        states = self.outcome(start.replace("- older", "- a\n- older"), start.replace("- older", "  more of old\n- older"))
        self.assertEqual(states, ["landed", "conflict"])

    def test_a_new_section_ahead_comes_back(self):
        """Keeping both would put the line in the section just released."""
        states = self.outcome(self.START.replace("- old", "## 1.1\n\n- old"), self.top("- b"))
        self.assertEqual(states, ["landed", "conflict"])

    def test_the_same_shape_in_another_file_comes_back(self):
        # The ordinary conflict is decided by Git, and the fixture gate runs on the survivor.
        self.commit("NOTES.md", "notes", self.START)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        states = self.outcome(self.top("- a"), self.top("- b"), name="NOTES.md")
        self.assertEqual(states, ["landed", "conflict"])
        self.assertEqual(self.gates(), 1)

    def test_a_changelog_conflict_beside_another_files_comes_back_whole(self):
        self.commit("same", "same", "start")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for number, line in enumerate(("- a", "- b")):
            self.commit("CHANGELOG.md", f"b{number}", self.top(line))
            (self.repo / "same").write_text(line)
            run(self.repo, "git", "add", "same")
            run(self.repo, "git", "commit", "-q", "--amend", "--no-edit")
        ids = self.add("b0", "b1", checked=False)
        self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "conflict"])
        self.assertIn("in CHANGELOG.md, same:", self.state(ids[1])["why"])
        self.assertEqual(self.changelog(), self.top("- a"))

    def test_a_line_on_both_sides_is_not_doubled(self):
        states = self.outcome(self.top("- shared\n- a"), self.top("- shared\n- b"))
        self.assertEqual(states, ["landed", "conflict"])
        self.assertEqual(self.changelog().count("- shared"), 1)

    def test_a_line_main_has_elsewhere_is_not_doubled(self):
        states = self.outcome(self.top("- a"), self.top("- first"))
        self.assertEqual(states, ["landed", "conflict"])
        self.assertEqual(self.changelog().count("- first"), 1)

    def test_a_line_written_twice_in_the_commit_is_not_doubled(self):
        states = self.outcome(self.top("- a"), self.top("- b\n- b"))
        self.assertEqual(states, ["landed", "conflict"])
        self.assertNotIn("- b", self.changelog())

    def test_a_branch_landed_already_is_not_doubled(self):
        self.assertEqual(self.outcome(self.top("- a"), self.top("- b")), ["landed"] * 2)
        run(self.repo, "git", "checkout", "-q", "-B", "again", "origin/main~2")
        (self.repo / "CHANGELOG.md").write_text(self.top("- a"))
        run(self.repo, "git", "add", "CHANGELOG.md")
        run(self.repo, "git", "commit", "-qm", "Add a again")
        # qk land leaves out a commit main holds as an equal patch, as a rebase does (#352), so nothing is queued.
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            self.assertIsNone(mq.add(self.repo, "again"))
        self.assertEqual([entry["state"] for entry in mq.Queue(self.repo).all()], ["landed"] * 2)
        # The round does not double it either, as when main gains its copy after it is queued.
        with patch.object(mq, "already_landed", return_value=[]):
            self.add("again")
        self.work()
        self.assertEqual(self.changelog().count("- a\n"), 1)

    def test_line_endings_stay_as_they_are(self):
        start, ahead, new = (text.encode().replace(b"\n", b"\r\n") for text in
                             (self.START, self.top("- a"), self.top("- b")))
        self.assertEqual(mq.keep_both(start, ahead, new), self.START.replace("- old\n", "- b\n- a\n- old\n", 1)
                         .encode().replace(b"\n", b"\r\n"))

    def test_keep_both_needs_a_conflict(self):
        start = self.START.encode()
        self.assertIsNone(mq.keep_both(start, start, self.top("- a").encode()))


class ToolkitCopy(Fixture):
    """Which toolkit a project's gate runs, with a toolkit repository of its own in the fixture."""
    def setUp(self):
        super().setUp()
        self.seen = self.base / "seen"
        (self.repo / "report.py").write_text(
            "import os, pathlib, subprocess, sys\n"
            "root = os.environ.get('QUEUEKEEPER_ROOT', '')\n"
            "head = subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip() if root else ''\n"
            "dirty = subprocess.run(['git', '-C', root, 'status', '--porcelain'], capture_output=True, text=True).stdout.strip() if root else ''\n"
            "pathlib.Path(sys.argv[1]).write_text('\\n'.join([root, head, dirty]))\n")
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["gate"]["command"] = ["python3", "report.py", str(self.seen)]
        run(self.repo, "git", "checkout", "-q", "-B", "start", "origin/main")
        run(self.repo, "git", "add", "report.py")
        self.publish(config, "Report the toolkit")
        self.kit_origin = self.base / "toolkit.git"
        run(self.base, "git", "init", "-q", "--bare", "-b", "main", str(self.kit_origin))
        # A push can start a detached repack. A subsequent local clone may see its temporary
        # pack index and fail to copy it when the repack renames it (#580).
        run(self.kit_origin, "git", "config", "maintenance.auto", "false")
        self.kit = self.base / "toolkit"
        self.clone_toolkit(self.kit)
        shutil.copytree(ROOT / "src/python", self.kit / "src/python", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / ".gitignore", self.kit)
        run(self.kit, "git", "add", ".")
        run(self.kit, "git", "commit", "-qm", "Toolkit")
        run(self.kit, "git", "push", "-q", "origin", "HEAD:main")
        # This Mac's queue folder, laid out as another Mac's checkouts are.
        self.checkout = self.base / "queuekeeper-workers/project/project"
        self.copy = self.base / "queuekeeper-workers/project/toolkit"
        variables = patch.dict(os.environ)
        variables.start()
        self.addCleanup(variables.stop)
        del os.environ["QUEUEKEEPER_ROOT"]
        # Let subprocesses write bytecode even if the calling shell turns it off. Apple's Python 3.9
        # defaults to a central cache rather than an adjacent __pycache__; keep both interpreters'
        # caches inside this fixture and check the copied checkout's path below (#368).
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        self.bytecode = self.base / "bytecode"
        os.environ["PYTHONPYCACHEPREFIX"] = str(self.bytecode)
        toolkit = patch.object(mq, "TOOLKIT_ROOT", self.kit)
        toolkit.start()
        self.addCleanup(toolkit.stop)
        # The worker's move to the copy, through its seam rather than a real exec, which would replace this process.
        self.moves = []
        def execute(command, env): raise Replaced(command, env)
        for patcher in (patch.object(mq, "execute", execute), patch.object(mq, "load", mq.load)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def work(self):
        """The worker, then the one that replaces it when it moves to the copy: a process of its own in use
        (merge_queue.execute), here the same module started again with the copy as its toolkit, the copy's config
        module judging main, and the environment the move carried."""
        while True:
            try: return mq.run(self.repo)
            except Replaced as moved:
                self.moves.append(moved)
                self.assertEqual(moved.command, mq.Queue(self.repo).command(self.copy))
                self.assertNotIn("QUEUEKEEPER_ROOT", moved.env)
                mq.TOOLKIT_ROOT = self.copy
                mq.load = self.code_of(self.copy).load
                os.environ[mq.PROGRESS_VARIABLE] = moved.env[mq.PROGRESS_VARIABLE]
                os.environ[mq.LOCK_VARIABLE] = moved.env[mq.LOCK_VARIABLE]

    def code_of(self, checkout):
        """A toolkit checkout's config module, loaded apart from this process's, as one of the queuekeeper package,
        whose hook points it reads (plugins.LANE_KEYS)."""
        source = checkout / "src/python/queuekeeper/config.py"
        spec = importlib.util.spec_from_file_location(f"queuekeeper.config_of_{len(self.moves)}", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def clone_toolkit(self, other):
        """Keep Git's diagnostic when cloning the synthetic toolkit fails (#580)."""
        try:
            run(self.base, "git", "clone", "-q", str(self.kit_origin), str(other))
        except subprocess.CalledProcessError as failure:
            # The fixture uses only the file protocol and a synthetic Git identity. Omit its
            # temporary path while retaining the object names and Git's explanation.
            failure.add_note(f"Git stderr: {(failure.stderr or '').replace(str(self.base), '<fixture>').strip()}")
            raise

    def advance_origin(self, name):
        """A landed toolkit commit the shared checkout has not pulled."""
        other = self.base / f"other-{name}"
        self.clone_toolkit(other)
        (other / name).write_text("x")
        run(other, "git", "add", name)
        run(other, "git", "commit", "-qm", f"Add {name}")
        run(other, "git", "push", "-q", "origin", "HEAD:main")
        return run(other, "git", "rev-parse", "HEAD")

    def gate_once(self, name):
        self.commit(name, name)
        [identifier] = self.add(name)
        status = self.work()
        return identifier, status

    def test_a_gate_runs_the_toolkit_origin_has_not_the_lagging_shared_checkout(self):
        behind = run(self.kit, "git", "rev-parse", "HEAD")
        landed = self.advance_origin("landed")
        with contextlib.redirect_stdout(io.StringIO()) as said: identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), landed, ""])
        cache = self.bytecode / self.copy.relative_to(self.copy.anchor) / "src/python/queuekeeper"
        self.assertTrue(any(cache.glob("cli.*.pyc")))
        self.assertEqual(run(self.kit, "git", "rev-parse", "HEAD"), behind)
        # And so does the worker itself, once, from the copy.
        self.assertEqual(len(self.moves), 1)
        self.assertIn(f"moving to the toolkit at {landed[:12]}, origin/main, from {behind[:12]}, which this worker was "
                      "started from: the next worker is started from the copy", said.getvalue())
        self.assertEqual(json.loads(self.moves[0].env[mq.PROGRESS_VARIABLE]), {"limit": None, "suspects": 0, "no_verdicts": 0})
        self.assertNotIn(mq.PROGRESS_VARIABLE, os.environ)

    def test_the_lock_is_never_free_between_the_worker_and_the_one_that_replaces_it(self):
        """A session that looked for a worker while the moved one's Python started found none, started its own from
        the shared checkout, and that one took the lock: the moved worker exited without a word, and the other read
        the move as one that had stopped (ExampleLibrary's and ExampleProject's, 2026-11-15, vocaro/queuekeeper#158)."""
        self.advance_origin("landed")
        self.commit("a", "a")
        [identifier] = self.add("a")
        queue = mq.Queue(self.repo)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(Replaced) as moved: mq.run(self.repo)
            kept = int(moved.exception.env[mq.LOCK_VARIABLE])
            self.assertTrue(os.get_inheritable(kept))
            # Between the two: another session finds a worker, and one it starts all the same is no worker.
            self.assertTrue(queue.working())
            self.assertEqual(mq.run(self.repo), 0)
            self.assertEqual(self.state(identifier)["state"], "queued")
            # The one that replaces it is the worker, by the lock it inherits, and lands the entry.
            mq.TOOLKIT_ROOT = self.copy
            mq.load = self.code_of(self.copy).load
            os.environ.update({name: moved.exception.env[name] for name in (mq.PROGRESS_VARIABLE, mq.LOCK_VARIABLE)})
            self.assertEqual(mq.run(self.repo), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn(mq.LOCK_VARIABLE, os.environ)
        self.assertFalse(queue.working())
        with self.assertRaises(OSError): os.fstat(kept)

    def test_a_worker_started_from_the_copy_stays(self):
        """The negative control: the toolkit at origin is the code the worker runs, so it does not move."""
        self.gate_once("a")
        self.assertEqual(self.moves, [])
        mq.TOOLKIT_ROOT = self.copy
        with contextlib.redirect_stdout(io.StringIO()) as said: identifier, status = self.gate_once("b")
        self.assertEqual((status, self.state(identifier)["state"], self.moves), (0, "landed", []))
        self.assertNotIn("moving to the toolkit", said.getvalue())
        self.assertEqual(self.seen.read_text().split("\n")[0], str(self.copy))

    def fresh(self):
        """The toolkit a session would start this queue's worker from, and what the worker log says of it."""
        log = io.StringIO()
        return mq.Queue(self.repo).fresh_toolkit(log), log.getvalue()

    def test_a_fresh_worker_starts_from_the_copy_while_the_shared_checkout_has_edits(self):
        """A session's edit in progress in the shared checkout made every fresh worker import it, or fail to
        (vocaro/queuekeeper#179): the worker starts from its own copy, at a landed commit, instead."""
        with contextlib.redirect_stdout(io.StringIO()): self.gate_once("a")
        self.assertEqual(self.fresh(), (self.kit, ""))  # the negative control: a clean shared checkout on main
        (self.kit / "src/python/queuekeeper/cli.py").write_text("raise ImportError('an edit in progress')\n")
        toolkit, said = self.fresh()
        self.assertEqual(toolkit, self.copy)
        head = run(self.copy, "git", "rev-parse", "HEAD")
        self.assertEqual(said, f"queue: starting the worker from its copy of the toolkit at {self.copy}, {head[:12]}, "
                               f"since {self.kit} has uncommitted changes\n")
        # And a session's start runs the worker from there.
        self.commit("b", "b")
        self.add("b")
        started, real = [], subprocess.Popen
        def popen(command, *arguments, **options):
            # Git and the import check still run; only the worker, in a session of its own, is not started.
            if not options.get("start_new_session"): return real(command, *arguments, **options)
            started.append(command)
            return SimpleNamespace(wait=lambda: 0)
        queue = mq.Queue(self.repo)
        with patch.object(mq.Queue, "start_with_launcher", return_value=False), \
                patch.object(mq.subprocess, "Popen", side_effect=popen):
            queue.start()
        self.assertEqual(started, [queue.command(self.copy)])
        self.assertIn(f"starting the worker from its copy of the toolkit at {self.copy}",
                      (queue.directory / "worker.log").read_text())

    def test_a_fresh_worker_starts_from_the_copy_while_the_shared_checkout_is_off_main(self):
        with contextlib.redirect_stdout(io.StringIO()): self.gate_once("a")
        run(self.kit, "git", "checkout", "-q", "-b", "work")
        toolkit, said = self.fresh()
        self.assertEqual(toolkit, self.copy)
        self.assertTrue(said.endswith(f"since {self.kit} is not on main\n"), said)

    def test_with_no_usable_copy_a_fresh_worker_starts_from_the_shared_checkout_and_says_why(self):
        (self.kit / "edit").write_text("x")
        self.assertEqual(self.fresh(), (self.kit, f"queue: starting the worker from {self.kit}, which has uncommitted "
                                                  "changes, since this queue has no copy of it yet\n"))
        with contextlib.redirect_stdout(io.StringIO()): self.gate_once("a")
        (self.copy / "edit").write_text("x")
        toolkit, said = self.fresh()
        self.assertEqual(toolkit, self.kit)
        self.assertTrue(said.endswith(f"since this queue has a copy at {self.copy} with uncommitted changes\n"), said)
        (self.copy / "edit").unlink()
        (self.copy / "src/python/queuekeeper/cli.py").write_text("raise ImportError('broken')\n")
        run(self.copy, "git", "commit", "-qam", "Break the copy")
        broken = run(self.copy, "git", "rev-parse", "HEAD")
        toolkit, said = self.fresh()
        self.assertEqual(toolkit, self.kit)
        self.assertIn(f"since this queue has a copy at {self.copy} whose commit {broken[:12]} does not start: "
                      "importing it exited 1", said)

    def test_the_signed_launcher_defaults_to_the_queues_copy_once_there(self):
        """vocaro/queuekeeper#179: the default LaunchAgent starts its worker from the copy fresh_toolkit and each round
        use, whatever the shared checkout holds, and from the shared checkout only before the queue's first round."""
        queue = mq.Queue(self.repo)
        command = queue.launcher_command()
        self.assertEqual(command[3:], [str(self.copy), str(self.kit.resolve()), str(queue.directory / "launcher-toolkit"),
                                       str(queue.main_checkout), "--if-waiting"])
        agent = {"ProgramArguments": ["QueueLauncher", *command], "EnvironmentVariables": {}}
        self.assertEqual(queue.launcher_loads(agent), {"toolkit": str(self.kit.resolve()), "how": "shared",
                                                       "why": "the queue has no copy of the toolkit yet"})
        with contextlib.redirect_stdout(io.StringIO()): self.gate_once("a")
        (self.kit / "src/python/queuekeeper/cli.py").write_text("raise ImportError('an edit in progress')\n")
        self.assertEqual(queue.launcher_loads(agent), {"toolkit": str(self.copy), "how": "copy", "why": None})

    def test_an_explicit_toolkit_root_starts_the_fresh_worker_from_the_loaded_toolkit(self):
        with contextlib.redirect_stdout(io.StringIO()): self.gate_once("a")
        (self.kit / "edit").write_text("x")
        os.environ["QUEUEKEEPER_ROOT"] = str(self.kit)
        self.assertEqual(self.fresh(), (self.kit, ""))

    def test_a_copy_the_installed_qk_chose_pins_no_worker(self):
        # It is named in QUEUEKEEPER_ROOT for what a command starts; a worker follows origin/main all the same (#179).
        landed = self.advance_origin("landed")
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(self.kit), "QUEUEKEEPER_COPY": str(self.kit)}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.gate_once("a")
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), landed, ""])
        self.assertEqual(len(self.moves), 1)

    def knowing(self, key):
        """A landed toolkit commit whose config module accepts the lane key that this toolkit's own refuses."""
        other = self.base / f"other-knows-{key}"
        self.clone_toolkit(other)
        source = other / "src/python/queuekeeper/config.py"
        edited = accepting_lane_key(source.read_text(), key)
        source.write_text(edited)
        run(other, "git", "add", "src/python/queuekeeper/config.py")
        run(other, "git", "commit", "-qm", f"Accept {key}")
        run(other, "git", "push", "-q", "origin", "HEAD:main")
        return run(other, "git", "rev-parse", "HEAD")

    def set_on_main(self, key):
        """main's gate lane with the key set, published after the entry was added, as ExampleLibrary's 41f46e94 landed it."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["gate"][key] = True
        run(self.repo, "git", "checkout", "-q", "-B", "start", "origin/main")
        self.publish(config, f"Set {key} on the gate lane")
        return config

    def test_the_worker_judges_main_with_the_toolkit_at_origin_not_its_own_older_code(self):
        """ExampleLibrary's hold of 2026-11-04: main's gate lane set a key the copy accepted and the worker's own config
        module, from an older checkout, refused."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        config = self.set_on_main("newKey")
        behind = run(self.kit, "git", "rev-parse", "HEAD")
        landed = self.knowing("newKey")
        # The control: the code this worker is started from refuses main.
        with self.assertRaisesRegex(ValueError, "Invalid lane gate"): configuration.parse(json.dumps(config))
        with contextlib.redirect_stdout(io.StringIO()) as said: status = self.work()
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("a", self.main_files())
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(len(self.moves), 1)
        self.assertIn(f"moving to the toolkit at {landed[:12]}, origin/main, from {behind[:12]}", said.getvalue())
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), landed, ""])
        self.assertEqual(self.code_of(self.copy).parse(json.dumps(config))["lanes"]["gate"]["newKey"], True)
        self.assertEqual(run(self.kit, "git", "rev-parse", "HEAD"), behind)

    def test_main_that_the_newest_toolkit_refuses_holds_for_a_session_naming_the_toolkit(self):
        """The negative control: with nothing newer at origin, the worker stays, and the hold is a session's, since
        a session lands the fix, in the toolkit or on main; it never waits for the owner."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.set_on_main("newKey")
        code = run(self.kit, "git", "rev-parse", "HEAD")
        with patch("builtins.print"): status = self.work()
        self.assertEqual(status, 1)
        self.assertEqual(self.moves, [])
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertFalse(self.seen.exists())
        held = mq.Queue(self.repo).held()
        base = run(self.repo, "git", "rev-parse", "origin/main")
        self.assertEqual(held, f"for a session, not the owner: Invalid lane gate, judging main at {base[:12]} with the "
                               f"toolkit at {code[:12]}; the session that fixes it, or any session that finds it gone, "
                               "runs `qk queue resume` itself and says so")

    def test_a_bisect_goes_on_from_where_the_worker_that_moved_left_it(self):
        """Two entries that fail together, the toolkit landing between the rounds: the worker that takes over
        tests the oldest alone, as the one it replaces was about to, costing no gate."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["gate"]["command"] = ["python3", "lane.py", str(self.counter), str(self.status)]
        # Kept on this Mac, so that the bisect gates one half at a time, which the count below follows, rather than its
        # halves at once (Beside): every lane is admitted and offerable since the owner's decision of 2026-11-07.
        config["lanes"]["gate"]["here"] = "the test counts its gates one after another"
        run(self.repo, "git", "checkout", "-q", "-B", "start", "origin/main")
        self.publish(config, "Fail on bad files")
        self.commit("a", "a"); self.commit("bad", "bad")
        ids = self.add("a", "bad")
        real = mq.Worker.gate
        def gate(worker, *arguments, **keywords):
            result = real(worker, *arguments, **keywords)
            if self.gates() == 1: self.advance_origin("between")
            return result
        with patch.object(mq.Worker, "gate", gate), patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed"])
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(json.loads(self.moves[0].env[mq.PROGRESS_VARIABLE]), {"limit": 1, "suspects": 2, "no_verdicts": 0})
        # Both together, then a alone, then bad alone, and bad on the main before a landed, where it fails too
        # (vocaro/queuekeeper#263): not both together again.
        self.assertEqual(self.gates(), 4)

    def test_a_dirty_shared_checkout_neither_reaches_a_gate_nor_is_touched(self):
        edited = self.kit / "src/python/queuekeeper/cli.py"
        edited.write_text(edited.read_text() + "\nraise SystemExit(1)  # a session's edit\n")
        (self.kit / "untracked").write_text("x")
        identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.seen.read_text().split("\n")[2], "")
        self.assertIn("a session's edit", edited.read_text())
        self.assertTrue((self.kit / "untracked").exists())

    def test_the_copy_follows_origin_and_loses_what_was_left_in_it(self):
        self.gate_once("a")
        (self.copy / "left").write_text("x")
        (self.copy / "src/python/queuekeeper/project.py").write_text("raise SystemExit(1)\n")
        landed = self.advance_origin("later")
        self.gate_once("b")
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), landed, ""])

    def test_a_toolkit_that_cannot_be_fetched_holds_and_blames_nobody(self):
        run(self.kit, "git", "remote", "set-url", "origin", str(self.base / "gone.git"))
        identifier, status = self.gate_once("a")
        self.assertEqual(status, 1)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIn("qk queue resume", mq.Queue(self.repo).held())
        self.assertFalse(self.seen.exists())

    def test_something_at_the_copys_path_holds_and_is_left_alone(self):
        self.copy.mkdir(parents=True)
        (self.copy / "kept").write_text("x")
        identifier, status = self.gate_once("a")
        self.assertEqual(status, 1)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertTrue((self.copy / "kept").exists())

    def test_a_deleted_temporary_queues_copy_is_forgotten_by_the_next_round(self):
        # As rehearsals in /private/tmp left theirs in the shared Queuekeeper checkout (vocaro/queuekeeper#356).
        gone = self.base / "rehearsal/queuekeeper-workers/project/toolkit"
        run(self.kit, "git", "worktree", "add", "-q", "--detach", "--lock", "--reason", mq.TOOLKIT_REASON, str(gone),
            "origin/main")
        admin = Path(run(gone, "git", "rev-parse", "--path-format=absolute", "--git-dir"))
        shutil.rmtree(gone.parents[2])
        then = time.time() - 2 * mq.worktree_ownership.SETTLED
        for entry in (admin, *admin.iterdir()): os.utime(entry, (then, then))
        with contextlib.redirect_stdout(io.StringIO()) as said: identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertIn(f"forgotten the registration of {gone}", said.getvalue())
        self.assertEqual(self.locks(self.kit), {str(self.copy): mq.TOOLKIT_REASON})

    def test_its_own_copy_whose_folder_went_is_made_again(self):
        self.gate_once("a")
        shutil.rmtree(self.copy)
        identifier, status = self.gate_once("b")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.seen.read_text().split("\n")[0], str(self.copy))
        self.assertEqual(self.locks(self.kit), {str(self.copy): mq.TOOLKIT_REASON})

    def test_the_checkouts_relative_path_to_the_toolkit_finds_the_queues_copy(self):
        # A project's relative sibling checkout, here ../toolkit, as a lane reads it.
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["gate"]["command"] = ["python3", "-c", "import os, pathlib, sys; "
                                              "pathlib.Path(sys.argv[1]).write_text(os.path.realpath('../toolkit'))",
                                              str(self.seen)]
        run(self.repo, "git", "checkout", "-q", "-B", "start", "origin/main")
        self.publish(config, "Read the toolkit by its relative path")
        identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.seen.read_text(), str(self.copy))
        listed = run(self.repo, "git", "worktree", "list", "--porcelain")
        self.assertIn(f"worktree {self.checkout}\n", listed)
        self.assertIn(f"worktree {self.copy}\n", run(self.kit, "git", "worktree", "list", "--porcelain"))
        # Nothing beside the main checkout, where the old layout kept them.
        self.assertFalse((self.base / "project-queue").exists())
        self.assertFalse((self.base / "project-queue-toolkit").exists())

    def old_layout(self):
        """The checkouts an earlier worker kept beside the main checkout, each locked as it locked them,
        the project's with an input a lane provisioned."""
        old, old_kit = self.base / "project-queue", self.base / "project-queue-toolkit"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", "--lock", "--reason", "the merge queue's checkout",
            str(old), "origin/main")
        run(self.kit, "git", "worktree", "add", "-q", "--detach", "--lock", "--reason",
            "the merge queue's copy of the toolkit", str(old_kit), "origin/main")
        info = Path(run(old, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info/exclude"
        info.parent.mkdir(exist_ok=True)
        info.write_text("provisioned/\n")
        (old / "provisioned").mkdir()
        (old / "provisioned/input").write_text("made by a provision lane\n")
        return old, old_kit

    def locks(self, repository):
        found, path = {}, None
        for line in run(repository, "git", "worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "): path = line[len("worktree "):]
            elif line.startswith("locked"): found[path] = line[len("locked "):]
        return found

    def test_the_old_layout_moves_once_nothing_uses_it_and_keeps_what_was_provisioned(self):
        old, old_kit = self.old_layout()
        with patch.object(mq.disk, "census", return_value=[]):
            identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertFalse(old.exists())
        self.assertFalse(old_kit.exists())
        self.assertEqual((self.checkout / "provisioned/input").read_text(), "made by a provision lane\n")
        self.assertEqual(self.seen.read_text().split("\n")[0], str(self.copy))
        # Still locked, with the reasons they had, and Git knows each only at its new place.
        self.assertEqual(self.locks(self.repo), {str(self.checkout): "the merge queue's checkout"})
        self.assertEqual(self.locks(self.kit), {str(self.copy): "the merge queue's copy of the toolkit"})
        run(self.checkout, "git", "status", "--porcelain")
        run(self.copy, "git", "status", "--porcelain")

    def test_a_moved_checkout_forgets_the_package_state_that_names_its_old_path(self):
        # As example-project's suite-root failed on 2026-11-02: its moved .build named ~/Development/example-project-queue (#114).
        old, _old_kit = self.old_layout()
        info = Path(run(old, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info/exclude"
        info.write_text(info.read_text() + ".build/\n")
        stale = {".build": "SwiftPM's", "app/.build/check-app/SourcePackages": "Xcode's",
                 ".build/DerivedData/ios-tests/SourcePackages": "Xcode's, in DerivedData"}
        for folder in stale:
            (old / folder).mkdir(parents=True)
            (old / folder / "workspace-state.json").write_text(json.dumps({"path": str(old / folder / "checkouts")}))
        for name in ("artifacts/bundle/info.json", "checkouts/tokenizers/Package.swift", "repositories/tokenizers/HEAD",
                     "debug/product", "DerivedData/ios-tests/Build/product"):
            (old / ".build" / name).parent.mkdir(parents=True, exist_ok=True)
            (old / ".build" / name).write_text("built\n")
        # A package resolved at the new path keeps its state.
        current = self.checkout / "Packages/Reader/.build"
        (old / "Packages/Reader/.build/artifacts").mkdir(parents=True)
        (old / "Packages/Reader/.build/workspace-state.json").write_text(json.dumps({"path": str(current)}))
        # Exercise cleanup after a confirmed move. The cases below cover a live user and an unavailable census.
        with patch.object(mq.disk, "census", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertFalse(old.exists())
        moved = self.checkout / ".build"
        for name in ("workspace-state.json", "artifacts", "checkouts", "repositories"):
            self.assertFalse((moved / name).exists(), name)
        for folder in list(stale)[1:]: self.assertFalse((self.checkout / folder).exists(), folder)
        # Build products stay, and so does the input a lane provisioned.
        self.assertEqual((moved / "debug/product").read_text(), "built\n")
        self.assertEqual((moved / "DerivedData/ios-tests/Build/product").read_text(), "built\n")
        self.assertEqual((self.checkout / "provisioned/input").read_text(), "made by a provision lane\n")
        self.assertTrue((current / "workspace-state.json").exists())
        self.assertTrue((current / "artifacts").exists())
        for folder in stale: self.assertIn(f"cleared {self.checkout / folder}, which named {old}", said.getvalue())
        self.assertNotIn("Packages/Reader", said.getvalue())

    def test_an_old_checkout_a_process_uses_stays_and_the_new_one_is_made_afresh(self):
        old, old_kit = self.old_layout()
        # A lane an earlier worker left running in it, found by the real process census.
        held = subprocess.Popen(["sleep", "300"], cwd=old)
        self.addCleanup(held.wait)
        self.addCleanup(held.kill)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((old / "provisioned/input").read_text(), "made by a provision lane\n")
        self.assertFalse((self.checkout / "provisioned").exists())
        locks = self.locks(self.repo)
        self.assertEqual(locks[str(self.checkout)], "the merge queue's checkout")
        self.assertEqual(locks[str(old)], f"retired by the merge queue: replaced by {self.checkout}")
        # The toolkit's copy, which nothing used, moved.
        self.assertFalse(old_kit.exists())
        self.assertEqual(self.locks(self.kit), {str(self.copy): "the merge queue's copy of the toolkit"})
        self.assertIn(f"{old} stays where it is, since PID {held.pid} (sleep)", said.getvalue())

    def test_an_old_checkout_that_cannot_be_checked_for_processes_stays(self):
        old, _old_kit = self.old_layout()
        with patch.object(mq.disk, "census", side_effect=RuntimeError("could not list processes with lsof and ps")):
            identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertTrue((old / "provisioned/input").exists())
        self.assertTrue(self.locks(self.repo)[str(old)].startswith("retired by the merge queue"))

    def test_the_toolkits_own_queue_tests_its_batch(self):
        with patch.object(mq, "TOOLKIT_ROOT", self.repo):
            worker = mq.Worker(mq.Queue(self.repo))
            worker.toolkit()
        self.assertNotIn("QUEUEKEEPER_ROOT", worker.environment)
        self.assertFalse(self.copy.exists())

    def test_the_toolkits_own_queue_puts_off_its_move_for_the_round_that_adopts_a_kept_stack(self):
        """vocaro/queuekeeper#276: the landing that made a stack adoptable moved the toolkit's own copy, and the move,
        a new worker process, threw the stack away before the next round adopted it, 30 times of 30. No lane of the
        toolkit's own reads the copy, so the worker settles the stack on the code that gated it, stacks nothing on it,
        and moves the round after."""
        head = run(self.repo, "git", "rev-parse", "origin/main")
        stacked = SimpleNamespace(base=head, drop=Mock())
        with patch.object(mq, "TOOLKIT_ROOT", self.repo), contextlib.redirect_stdout(io.StringIO()) as said:
            worker = mq.Worker(mq.Queue(self.repo))
            worker.code, worker.stacked = "0" * 40, stacked
            with patch.object(worker, "refuses", return_value=None), patch.object(worker, "move_to") as moved:
                worker.toolkit()
                moved.assert_not_called()
                stacked.drop.assert_not_called()
                self.assertIs(worker.stacked, stacked)
                self.assertEqual(worker.lagging, head)
                self.assertIn(f"moving to the toolkit at {head[:12]}, origin/main, after this round, which settles the "
                              f"gate stacked on {head[:12]} with the toolkit at {'0' * 12} that gated it", said.getvalue())
                # The adopted round gates the stack with nothing stacked on it.
                worker.stacked = SimpleNamespace(base=head, tip=head, entries=[], paths=set(), lanes=["gate"],
                                                 name="n", runner=worker, wait=None, drop=Mock(), isolating=False, members=None,
                                                 not_admitted=lambda: True, void=lambda: "no verdict")
                with patch.object(mq, "config_at", return_value={"lanes": {"gate": {}}}), \
                        patch.object(mq, "lanes_of", return_value=["gate"]), patch.object(worker, "begun"), \
                        patch.object(worker, "prune"), patch.object(worker, "after_stack"), \
                        patch.object(worker, "watched", return_value=(75, None)) as watched:
                    worker.adopted()
                self.assertIs(watched.call_args.kwargs["stacks"], False)
                # The positive control: the next round, with no stack kept, moves, and its rounds stack again.
                worker.toolkit()
                self.assertIsNone(worker.lagging)
                moved.assert_called_once()

    def test_a_toolkit_at_origin_that_does_not_start_is_not_moved_to(self):
        """A toolkit commit pushed by hand whose worker code does not import: the project's worker stays on its own
        code, and its lanes run the toolkit it was started from, rather than a gate that sends every entry back."""
        behind = run(self.kit, "git", "rev-parse", "HEAD")
        other = self.base / "other-broken"
        self.clone_toolkit(other)
        source = other / "src/python/queuekeeper/merge_queue.py"
        source.write_text(source.read_text() + "\ndef broken(:\n")
        run(other, "git", "commit", "-qam", "Break the worker")
        broken = run(other, "git", "rev-parse", "HEAD")
        run(other, "git", "push", "-q", "origin", "HEAD:main")
        with contextlib.redirect_stdout(io.StringIO()) as said: identifier, status = self.gate_once("a")
        self.assertEqual((status, self.state(identifier)["state"], self.moves), (0, "landed", []))
        self.assertIn(f"staying on the toolkit at {behind[:12]}, which this worker was started from, rather than "
                      f"moving to {broken[:12]}, origin/main: importing it exited 1: SyntaxError", said.getvalue())
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), behind, ""])

    def test_an_explicit_toolkit_stands(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(self.kit)}):
            identifier, status = self.gate_once("a")
        self.assertEqual(status, 0)
        self.assertEqual(self.seen.read_text().split("\n")[0], str(self.kit))
        self.assertFalse(self.copy.exists())

    def test_a_toolkit_installed_from_a_release_stays_on_it_until_another_is_checked_out(self):
        """A project whose Queuekeeper is a checkout of a release tag gates with that release, not with whatever
        landed on the toolkit's main since (vocaro/queuekeeper#351)."""
        released = run(self.kit, "git", "rev-parse", "HEAD")
        run(self.kit, "git", "tag", "v1.0.0")
        run(self.kit, "git", "checkout", "-q", "--detach", "v1.0.0")
        landed = self.advance_origin("landed")
        with contextlib.redirect_stdout(io.StringIO()): identifier, status = self.gate_once("a")
        self.assertEqual((status, self.state(identifier)["state"], self.moves), (0, "landed", []))
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), released, ""])
        # It did not fetch either: what origin/main holds is no concern of a release's.
        self.assertNotEqual(run(self.kit, "git", "rev-parse", "origin/main"), landed)
        # The owner updates as the install steps say, to the next release, under a worker still running the first
        # one's code, which follows it there.
        run(self.kit, "git", "fetch", "-q", "--tags", "origin")
        run(self.kit, "git", "tag", "v1.1.0", landed)
        run(self.kit, "git", "checkout", "-q", "--detach", "v1.1.0")
        started = mq.running
        def running(): return released if mq.TOOLKIT_ROOT == self.kit else started()
        with patch.object(mq, "running", running), contextlib.redirect_stdout(io.StringIO()) as said:
            identifier, status = self.gate_once("b")
        self.assertEqual((status, self.state(identifier)["state"], len(self.moves)), (0, "landed", 1))
        self.assertIn(f"moving to the toolkit at {landed[:12]}, the release v1.1.0, from {released[:12]}",
                      said.getvalue())
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), landed, ""])

    def test_a_worker_follows_an_upgrade_of_a_release_a_package_manager_installed(self):
        """With no checkout and no new command, a worker still running the release before moves to the one that replaced
        it, whose folder is another and whose predecessor's is gone (vocaro/queuekeeper#679)."""
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.base / "home")}))
        installed, opt = self.base / "cellar", self.base / "opt"
        self.copy = self.copy.with_name("queuekeeper")  # Named for the repository that keeps the release.
        def install(version):
            folder = installed / version
            shutil.copytree(self.kit, folder, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            (folder / "pyproject.toml").write_text(f'[project]\nname = "queuekeeper"\nversion = "{version}"\n')
            (folder / packaged.MARKER).write_text(json.dumps({"path": str(opt), "update": "brew upgrade queuekeeper"}))
            before = opt.resolve() if opt.is_symlink() else None
            opt.unlink(missing_ok=True)
            opt.symlink_to(folder)
            if before: shutil.rmtree(before)
        install("1.0.0")
        store = packaged.update(opt, lambda words: None)
        released, running = run(store, "git", "rev-parse", "HEAD"), self.base / "running"
        run(store, "git", "worktree", "add", "-q", "--detach", str(running), released)
        with patch.object(mq, "TOOLKIT_ROOT", running):
            with contextlib.redirect_stdout(io.StringIO()): identifier, status = self.gate_once("a")
            self.assertEqual((status, self.state(identifier)["state"], self.moves), (0, "landed", []))
            self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), released, ""])
            install("1.1.0")
            with contextlib.redirect_stdout(io.StringIO()) as said: identifier, status = self.gate_once("b")
        upgraded = run(store, "git", "rev-parse", "HEAD")
        self.assertNotEqual(upgraded, released)
        self.assertEqual((status, self.state(identifier)["state"], len(self.moves)), (0, "landed", 1))
        self.assertIn(f"moving to the toolkit at {upgraded[:12]}, the release v1.1.0, from {released[:12]}",
                      said.getvalue())
        self.assertEqual(self.seen.read_text().split("\n"), [str(self.copy), upgraded, ""])


class ToolkitsOwnWorker(Fixture):
    """The toolkit's own queue judging its main with the toolkit at origin/main, not the code its worker was started
    from. The fixture's project is the toolkit: it holds the toolkit's Python, and the
    worker starts from a checkout of it at the first commit, as from the shared checkout before follow moves it."""

    def setUp(self):
        super().setUp()
        # Its own toolkit, as the toolkit's queuekeeper.json names it. The fixture's project lists no preflight lane,
        # and the queue checks no spelling of its own, so its Python needs no exemptions (vocaro/queuekeeper#69).
        shutil.copytree(ROOT / "src/python", self.repo / "src/python", ignore=shutil.ignore_patterns("__pycache__"))
        run(self.repo, "git", "add", "src")
        run(self.repo, "git", "commit", "-qm", "Toolkit")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.started = self.base / "started"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(self.started), "origin/main")
        self.copy = self.base / "queuekeeper-workers/project/project-toolkit"
        variables = patch.dict(os.environ)
        variables.start()
        self.addCleanup(variables.stop)
        del os.environ["QUEUEKEEPER_ROOT"]
        for patcher in (patch.object(mq, "TOOLKIT_ROOT", self.started), patch.object(mq, "execute", self.execute),
                        patch.object(mq, "load", mq.load)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.moves, self.follow = [], True

    def execute(self, command, env): raise Replaced(command, env)

    def work(self):
        """The worker, then the one its move starts from the copy, with the copy's config module judging main, as
        ToolkitCopy.work; with follow False, a move ends the worker as a process that died at once would."""
        while True:
            try: return mq.run(self.repo)
            except Replaced as moved:
                self.moves.append(moved)
                self.assertEqual(moved.command, mq.Queue(self.repo).command(self.copy))
                if not self.follow:
                    os.close(int(moved.env[mq.LOCK_VARIABLE]))  # as the process's end closes the lock it inherited
                    return None
                mq.TOOLKIT_ROOT = self.copy
                mq.load = self.code_of(self.copy).load
                os.environ[mq.PROGRESS_VARIABLE] = moved.env[mq.PROGRESS_VARIABLE]
                os.environ[mq.LOCK_VARIABLE] = moved.env[mq.LOCK_VARIABLE]

    def code_of(self, checkout):
        """A toolkit checkout's config module, loaded apart from this process's, as one of the queuekeeper package,
        whose hook points it reads (plugins.LANE_KEYS)."""
        source = checkout / "src/python/queuekeeper/config.py"
        spec = importlib.util.spec_from_file_location(f"queuekeeper.own_config_{len(self.moves)}_{checkout.name}", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def toolkit_branch(self, branch, edit, key=None):
        """A toolkit commit on a new branch from origin/main: edit(text) of merge_queue.py's or, with key, config.py
        accepting key and main's gate lane setting it, in one commit."""
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", branch, "origin/main")
        name = "config.py" if key else "merge_queue.py"
        source = self.repo / "src/python/queuekeeper" / name
        original = source.read_text()
        edited = accepting_lane_key(original, key) if key else edit(original)
        self.assertNotEqual(edited, original)
        source.write_text(edited)
        if key:
            config = json.loads((self.repo / "queuekeeper.json").read_text())
            config["lanes"]["gate"][key] = True
            (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", f"Change the toolkit on {branch}")
        return run(self.repo, "git", "rev-parse", "HEAD")

    def landed(self, name, follow=True, adder=None):
        """Queue the branch name, work, and return (exit, its entry's state, what the worker said). With adder, a
        config module, `qk land` reads main with it, as a session's queuekeeper at origin/main does."""
        with patch.object(mq, "parse", adder.parse if adder else mq.parse): [identifier] = self.add(name)
        self.follow = follow
        with contextlib.redirect_stdout(io.StringIO()) as said: status = self.work()
        return status, self.state(identifier)["state"], said.getvalue()

    def test_a_batch_that_adds_a_key_and_sets_it_lands_and_the_next_round_needs_no_hold(self):
        """The case #173 left: the toolkit's own worker, started before the batch, judged the next round's main,
        which sets the key, with its own config module, which refuses it, and held."""
        code = run(self.started, "git", "rev-parse", "HEAD")
        self.toolkit_branch("knows", None, key="newKey")
        self.assertEqual(self.landed("knows")[:2], (0, "landed"))
        self.assertEqual(self.moves, [])
        knows = run(self.repo, "git", "rev-parse", "origin/main")
        # The control: the code this worker is started from refuses main as it now stands.
        main = run(self.repo, "git", "show", "origin/main:queuekeeper.json")
        with self.assertRaisesRegex(ValueError, "Invalid lane gate"): configuration.parse(main)
        self.commit("b", "b")
        status, state, said = self.landed("b", adder=self.code_of(self.repo))
        self.assertEqual((status, state), (0, "landed"))
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(len(self.moves), 1)
        self.assertIn(f"moving to the toolkit at {knows[:12]}, origin/main, from {code[:12]}", said)
        self.assertNotIn("QUEUEKEEPER_ROOT", self.moves[0].env)
        self.assertEqual(run(self.copy, "git", "rev-parse", "HEAD"), knows)
        # The worker the move started finished a round, so the move is forgotten.
        self.assertFalse((mq.Queue(self.repo).directory / mq.MOVED).exists())

    def test_a_worker_whose_code_is_origin_main_does_not_move(self):
        """The negative control: no copy, no move."""
        self.commit("a", "a")
        self.assertEqual(self.landed("a")[:2], (0, "landed"))
        self.assertEqual(self.moves, [])
        self.assertFalse(self.copy.exists())

    def test_a_main_whose_worker_does_not_start_lands_its_fix_through_the_old_worker(self):
        """A commit on main, pushed by hand, whose worker code does not import: moving there would leave the queue
        no worker, so the fix could land only by hand. The worker stays on its own code and lands the fix; then,
        main starting again, the next round moves."""
        code = run(self.started, "git", "rev-parse", "HEAD")
        broken = self.toolkit_branch("broken", lambda source: source + "\ndef broken(:\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.assertIn("SyntaxError", mq.starts(self.repo, broken))
        self.assertIsNone(mq.starts(self.repo, code))
        self.toolkit_branch("fix", lambda source: source.replace("\ndef broken(:\n", ""))
        status, state, said = self.landed("fix")
        self.assertEqual((status, state, self.moves), (0, "landed", []))
        self.assertIn(f"staying on the toolkit at {code[:12]}, which this worker was started from, rather than "
                      f"moving to {broken[:12]}, origin/main: importing it exited 1: SyntaxError", said)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.commit("c", "c")
        status, state, said = self.landed("c")
        self.assertEqual((status, state, len(self.moves)), (0, "landed", 1))
        self.assertNotIn("staying on the toolkit", said)
        self.assertEqual(run(self.copy, "git", "show", "-s", "--format=%s", "HEAD"), "Change the toolkit on fix")

    def test_a_toolkit_a_moved_worker_stopped_in_is_not_moved_to_again(self):
        """A worker that moved and then died, or held, before it finished a round: the next worker, which the next
        `qk land` starts from older code, stays on that code and lands, rather than moving into the same stop.
        Only that commit is refused: the next one on main is moved to."""
        code = run(self.started, "git", "rev-parse", "HEAD")
        later = self.toolkit_branch("later", lambda source: source + "\n# A later toolkit.\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("a", "a")
        self.assertEqual(self.landed("a", follow=False)[1], "queued")
        moved = json.loads((mq.Queue(self.repo).directory / mq.MOVED).read_text())
        self.assertEqual((moved["from"], moved["to"]), (code, later))
        status, state, said = self.landed_again()
        self.assertEqual((status, state, len(self.moves)), (0, "landed", 1))
        self.assertIn(f"staying on the toolkit at {code[:12]}, which this worker was started from, rather than "
                      f"moving to {later[:12]}, origin/main: a worker moved to it before and stopped before it "
                      "finished a round", said)
        self.assertTrue((mq.Queue(self.repo).directory / mq.MOVED).exists())
        # The positive control: main has moved past that commit, so the next worker moves, and the one it starts
        # finishes a round, which forgets the move.
        landed = run(self.repo, "git", "rev-parse", "origin/main")
        self.commit("c", "c")
        status, state, said = self.landed("c")
        self.assertEqual((status, state, len(self.moves)), (0, "landed", 2))
        self.assertIn(f"moving to the toolkit at {landed[:12]}, origin/main, from {code[:12]}", said)
        self.assertFalse((mq.Queue(self.repo).directory / mq.MOVED).exists())

    def test_a_worker_under_its_launcher_follows_after_moving_to_a_newer_toolkit(self):
        """historical issue 374, as the production worker ran on 2026-11-10: the signed launcher started the worker
        from the shared checkout, the worker moved to a toolkit copy, and the launcher, still its parent with the
        original arguments, held back the checkout the worker then meant to follow. Another queue's launcher runs
        nothing from it either (#384)."""
        queue = mq.Queue(self.repo)
        own = launcher_process(4242, queue, self.repo)
        another = launcher_process(4343, queue, self.repo)
        load = mq.load
        # One try after the landing, as SharedCheckout makes it: a held-back checkout ends the worker at once.
        limit = patch.object(mq, "FOLLOW_LIMIT", 0)
        limit.start()
        self.addCleanup(limit.stop)
        later = self.toolkit_branch("later", lambda source: source + "\n# A later toolkit.\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        for name, processes, verified in (("unsigned launcher", [own], False), ("another launcher", [own, another], True),
                                          ("own launcher", [own], True)):
            with self.subTest(name):
                self.commit(name.replace(" ", "-"), name.replace(" ", "-"))
                [identifier] = self.add(name.replace(" ", "-"))
                # The shared checkout on main, behind the landing to come.
                run(self.repo, "git", "checkout", "-q", "-B", "main", "origin/main")
                before = run(self.repo, "git", "rev-parse", "HEAD")
                moves = len(self.moves)
                with under_launcher(processes, verified), contextlib.redirect_stdout(io.StringIO()) as said:
                    self.assertEqual(self.work(), 0)
                said = said.getvalue()
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(len(self.moves), moves + 1, said)
                # The moved worker runs from the copy, while its launcher's arguments still name the shared checkout.
                self.assertIn(str(self.copy / "src/python"), self.moves[-1].command)
                self.assertNotIn(str(self.repo / "src/python"), self.moves[-1].command)
                after, main = run(self.repo, "git", "rev-parse", "HEAD"), run(self.repo, "git", "rev-parse", "origin/main")
                if verified:
                    self.assertEqual(after, main)
                    self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
                else:
                    # The negative control: a launcher that does not verify as signed still holds it back.
                    self.assertEqual(after, before)
                    self.assertIn(f"{mq.IN_USE}: PID 4242 ({mq.LAUNCHER_PROGRAM}), argument {self.repo}/src/python", said)
                # The next worker the launcher starts begins from the older toolkit again and moves.
                mq.TOOLKIT_ROOT, mq.load = self.started, load
        self.assertEqual(run(self.copy, "git", "log", "-1", "--format=%s", later), "Change the toolkit on later")

    def landed_again(self):
        """Work the entry a worker left queued: (exit, its state, what the worker said)."""
        [entry] = mq.Queue(self.repo).waiting()
        with contextlib.redirect_stdout(io.StringIO()) as said: status = self.work()
        return status, self.state(entry["id"])["state"], said.getvalue()

    def test_a_failed_exec_holds_and_forgets_the_move(self):
        """An exec that returns never ran the toolkit it named, which later workers may still move to."""
        self.toolkit_branch("later", lambda source: source + "\n# A later toolkit.\n")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.commit("a", "a")
        mq.execute = lambda command, env: None
        status, state, said = self.landed("a")
        self.assertEqual((status, state), (1, "queued"))
        self.assertIn("could not start itself again", mq.Queue(self.repo).held())
        self.assertFalse((mq.Queue(self.repo).directory / mq.MOVED).exists())


class BareQueuekeeperWord(unittest.TestCase):
    """A lane command whose first word is the bare word qk runs Queuekeeper's own command, the selected toolkit's
    bin/qk with --project, as the lane starts (config.launched), and everything that reads Queuekeeper's command by
    the name qk reads it so before and after that (vocaro/queuekeeper#340)."""
    BARE = ["qk", "unittest", "-s", "scripts/tests", "-v"]

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def started(self, command, **options):
        return configuration.launched(command, self.root, **options)

    def test_the_bare_word_becomes_the_selected_toolkits_bin_qk_with_the_project(self):
        kit = self.root / "kit"
        self.assertEqual(self.started(self.BARE, toolkit=str(kit)),
                         [sys.executable, str(kit / "bin/qk"), "--project", str(self.root), *self.BARE[1:]])
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(kit)}):
            self.assertEqual(self.started(self.BARE)[:2], [sys.executable, str(kit / "bin/qk")])
        with patch.dict(os.environ):
            os.environ.pop("QUEUEKEEPER_ROOT", None)
            self.assertEqual(self.started(self.BARE)[:2], [sys.executable, str(configuration.TOOLKIT_ROOT / "bin/qk")])

    def test_a_project_copy_of_the_launcher_does_not_take_the_bare_word(self):
        # The bare word means Queuekeeper's command, the run's toolkit, not the project's scripts/qk, which
        # toolkit_command still prefers for the queue's own words.
        (self.root / "scripts").mkdir()
        (self.root / "scripts/qk").write_text("#!/usr/bin/env python3\n")
        kit = self.root / "kit"
        self.assertEqual(self.started(["qk", "docs", "check"], toolkit=str(kit)),
                         [sys.executable, str(kit / "bin/qk"), "--project", str(self.root), "docs", "check"])
        self.assertEqual(configuration.toolkit_command(self.root, ["docs", "check"], str(kit)),
                         ["python3", "scripts/qk", "docs", "check"])

    def test_only_a_bare_first_word_is_expanded(self):
        # Negative controls: a path to qk, qk after another word, a command that is not a list.
        for command in (["python3", "scripts/qk", "unittest"], ["scripts/lane/qk", "unittest"], ["./qk", "unittest"],
                        ["env", "A=1", "qk", "unittest"], ["echo", "qk"], ["qkx", "unittest"], "qk unittest", None):
            with self.subTest(command=command):
                self.assertEqual(self.started(command), command)

    def test_what_reads_qk_unittest_reads_the_lane_before_and_after_it_starts(self):
        started = self.started(self.BARE, toolkit=str(self.root / "kit"))
        for command in (self.BARE, started):
            with self.subTest(command=command[0]):
                # The rerun keeps the suite and names one process, verbose, as it does for any qk unittest lane.
                self.assertEqual(mq.rerun_command(command + ["-j", "8"]), [*command[:-1], "-j", "1", "-v"])
                self.assertEqual(mq.suite_of(command), ("scripts/tests", None))
                self.assertEqual(mq.unittest_lanes({"lanes": {"gate": {"command": command}}, "queue": {"lanes": ["gate"]}}),
                                 {"gate": ("scripts/tests", None)})
                self.assertEqual(mq.lane_report.unittest_launcher(command), command[:command.index("unittest")])
                # Read as qk unittest's discovery, not refused as a command whose selection is unknown.
                self.assertIs(lane_coverage.read_command(self.root, command).filtered,
                              lane_coverage.read_command(self.root, self.BARE).filtered)
        self.assertEqual(mq.lane_report.unittest_launcher(self.BARE), ["qk"])
        self.assertEqual(mq.rerun_command(["qk", "--project=.", "unittest"]), ["qk", "--project=.", "unittest", "-j", "1", "-v"])
        # Negative controls: --project with another command after it, and another command's unittest.
        self.assertIsNone(mq.rerun_command(["qk", "--project", ".", "xctest", "unittest"]))
        self.assertIsNone(mq.lane_report.unittest_launcher(["tool", "unittest"]))

    def test_what_reads_docs_and_devices_reads_the_bare_word(self):
        for command in (["qk", "docs", "check"], self.started(["qk", "docs", "check"])):
            with self.subTest(command=command[0]):
                self.assertTrue(configuration.toolkit_docs({"lanes": {"docs": {"command": command}}}))
        self.assertFalse(configuration.toolkit_docs({"lanes": {"docs": {"command": ["tool", "docs", "check"]}}}))
        for command in (["qk", "device-tests", "--device", "x"], self.started(["qk", "xctest", "--device", "x"])):
            with self.subTest(command=command[0]):
                self.assertTrue(mq.budgets.takes_device(command))
        self.assertFalse(mq.budgets.takes_device(["qk", "simulator-tests", "iphone", "--device", "x"]))


if __name__ == "__main__":
    unittest.main()
