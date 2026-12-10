"""queue.postflight: the lanes the merge queue starts in a project's main checkout after each landing that
followed (vocaro/queuekeeper#500)."""
import contextlib
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import postflight, config as configuration, merge_queue as mq
from host_isolation import stretched

from test_support.queue import Fixture, run

shard_by = "class"


class Setting(unittest.TestCase):
    """The key is a list of distinct configured lanes, never provision, and the schema says so."""
    LANES = {"gate": {"command": ["true"]}, "latest": {"command": ["true"]}, "docs": {"command": ["true"]},
             "provision": {"command": ["true"]}}

    def check(self, value):
        configuration.merge_queue({"postflight": value}, self.LANES)

    def test_distinct_configured_lanes_are_accepted(self):
        for value in ([], ["latest"], ["latest", "docs"], ["gate"]):
            with self.subTest(value=value): self.check(value)

    def test_anything_else_is_refused_naming_what_is_wrong(self):
        cases = {"not a list": ("latest", "lists distinct lane names"),
                 "twice": (["latest", "latest"], "lists distinct lane names"),
                 "not a string": ([1], "lists distinct lane names"),
                 "empty": ([""], "lists distinct lane names"),
                 "unknown": (["nope"], "names nope, which is no configured lane"),
                 "provision": (["provision"], "names provision")}
        for name, (value, words) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, f"queue.postflight {words}"):
                self.check(value)

    def test_a_whole_configuration_loads_with_it(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({
                "schemaVersion": 1, "name": "Example", "lanes": {"gate": {"command": ["true"]},
                                                                "latest": {"command": ["true"], "here": "it builds into this Mac's main checkout"}},
                "queue": {"postflight": ["latest"]}}))
            self.assertEqual(postflight.configured(configuration.load(Path(directory))), ["latest"])

    def test_the_schema_lists_it_beside_the_other_queue_settings(self):
        schema = json.loads((ROOT / "schemas/queuekeeper.schema.json").read_text())
        found = schema["properties"]["queue"]["properties"]["postflight"]
        self.assertEqual((found["type"], found["uniqueItems"], found["items"]["type"]), ("array", True, "string"))
        self.assertIn("Read from main", found["description"])


class Runner(unittest.TestCase):
    """The record, its coalescing and the runner, with a lane that a test plays."""
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.checkout = self.directory / "checkout"
        self.checkout.mkdir()

    def test_landings_during_a_run_coalesce_into_one_more_at_the_newest(self):
        ran, started = [], []
        def lane(checkout, name, log):
            ran.append(postflight.read(self.directory)["lanes"][name]["running"]["wanted"])
            if len(ran) == 1:
                # Two more landings while the first run goes on: the runner they start leaves the work to this one.
                for commit in ("b" * 40, "c" * 40):
                    postflight.request(self.directory, checkout, commit, ["latest"],
                                          start=lambda *_: started.append(postflight.drain(self.directory, checkout)))
            return 0
        with patch.object(postflight, "run_lane", lane):
            postflight.request(self.directory, self.checkout, "a" * 40, ["latest"],
                                  start=lambda directory, checkout, _: postflight.drain(directory, checkout))
        self.assertEqual(ran, ["a" * 40, "c" * 40])
        self.assertEqual(started, [0, 0])
        lane_record = postflight.read(self.directory)["lanes"]["latest"]
        self.assertEqual((lane_record["wanted"], lane_record["last"]["wanted"], lane_record["last"]["exit"]),
                         ("c" * 40, "c" * 40, 0))
        self.assertNotIn("running", lane_record)
        # A landing at a commit every lane has run for starts no runner.
        self.assertFalse(postflight.request(self.directory, self.checkout, "c" * 40, ["latest"],
                                               start=lambda *_: self.fail("started a runner")))

    def test_a_failed_run_is_recorded_and_said_and_not_run_again_for_the_same_commit(self):
        with patch.object(postflight, "run_lane", return_value=1) as lane:
            postflight.request(self.directory, self.checkout, "a" * 40, ["latest", "docs"],
                                  start=lambda directory, checkout, _: postflight.drain(directory, checkout))
            self.assertEqual([call.args[1] for call in lane.call_args_list], ["latest", "docs"])
            postflight.drain(self.directory, self.checkout)
            self.assertEqual(lane.call_count, 2)
        record = postflight.snapshot(self.directory, ["latest", "docs"])
        self.assertEqual(record["lanes"]["latest"]["last"]["exit"], 1)
        said = postflight.words(record)
        self.assertTrue(any(line.startswith(f"postflight: latest at {'a' * 12} failed (exit 1)") and "its log is" in line
                            for line in said), said)

    def test_a_runner_that_died_mid_run_is_shown_stopped(self):
        with postflight.changing(self.directory) as state:
            state["lanes"]["latest"] = {"wanted": "a" * 40, "running": {
                "commit": "a" * 40, "wanted": "a" * 40, "pid": 2 ** 22 + 12345, "started": time.time(), "log": "L"}}
        record = postflight.snapshot(self.directory, ["latest"])
        self.assertTrue(record["lanes"]["latest"]["running"]["stopped"])
        self.assertIn(f"postflight: latest at {'a' * 12} stopped without an exit; its log is L",
                      postflight.words(record))

    def test_the_runner_is_a_detached_process_that_runs_the_lane_by_the_checkouts_launcher(self):
        """The real spawn: a process of its own that runs `scripts/qk run --here LANE` in the checkout, and
        records its exit, while the caller goes on."""
        (self.checkout / "scripts").mkdir()
        argv = self.directory / "argv.json"
        (self.checkout / "scripts/qk").write_text(
            "import json, os, sys\n"
            f"open({str(argv)!r}, 'w').write(json.dumps([sys.argv[1:], os.getcwd()]))\n"
            "print('the lane ran')\nsys.exit(3)\n")
        started = []
        def start(directory, checkout, environment):
            started.append(postflight.spawn(directory, checkout, environment))
        self.assertTrue(postflight.request(self.directory, self.checkout, "a" * 40, ["latest"], start=start))
        [process] = started
        self.assertEqual(process.wait(timeout=stretched(60)), 0)
        words, cwd = json.loads(argv.read_text())
        self.assertEqual((words, Path(cwd).resolve()), (["run", "--here", "latest"], self.checkout.resolve()))
        last = postflight.read(self.directory)["lanes"]["latest"]["last"]
        self.assertEqual(last["exit"], 3)
        self.assertIn("the lane ran", Path(last["log"]).read_text())
        self.assertIn("latest at", (self.directory / "logs/postflight.log").read_text())


class Postflight(Fixture):
    """The worker starting them once follow has moved the main checkout, and skipping them when it has not."""
    def setUp(self):
        super().setUp()
        for patcher in (patch.object(mq, "TOOLKIT_ROOT", self.repo), patch.object(mq, "FOLLOW_LIMIT", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def configure(self, follow=True):
        config = self.config()
        config["lanes"]["latest"] = {"command": ["true"], "here": "it builds into this Mac's main checkout"}
        config["queue"]["postflight"] = ["latest"]
        config["queue"]["followLandings"] = follow
        self.publish(config, "Run latest after each landing")

    def land(self, prepare=lambda: None, lane=None):
        """Land one commit with the main checkout at the old origin/main, as prepare leaves it. The runner runs in
        this process, with lane playing `qk run --here`; returns (the lanes it ran, origin/main, what the worker said)."""
        self.landings = getattr(self, "landings", 0) + 1
        name = f"landed-{self.landings}"
        self.commit(name, name)
        [self.identifier] = self.add(name)
        run(self.repo, "git", "checkout", "-q", "-B", "main", "origin/main")
        prepare()
        ran = []
        def played(checkout, name, log):
            ran.append((Path(checkout), name, run(checkout, "git", "rev-parse", "HEAD")))
            return lane(checkout, name, log) if lane else 0
        def start(directory, checkout, environment):
            self.assertNotIn(mq.resources.TOKEN, environment)
            postflight.drain(directory, checkout)
        with patch.object(postflight, "spawn", start), patch.object(postflight, "run_lane", played), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        return ran, run(self.repo, "git", "rev-parse", "origin/main"), said.getvalue()

    def reported(self):
        with contextlib.redirect_stdout(io.StringIO()) as words: mq.status(self.repo)
        return mq.snapshot(self.repo)["postflight"], words.getvalue()

    def test_a_landing_that_follows_starts_the_lanes_in_the_main_checkout_at_the_landed_commit(self):
        self.configure()
        ran, main, said = self.land()
        self.assertEqual(ran, [(self.repo, "latest", main)])
        self.assertIn(f"starting the postflight lanes latest in {self.repo} at {main[:12]} after the landing", said)
        record, words = self.reported()
        self.assertEqual((record["lanes"]["latest"]["last"]["commit"], record["skipped"]), (main, None))
        self.assertIn(f"postflight: latest at {main[:12]} passed", words)

    def test_a_failing_lane_leaves_the_landing_landed_and_the_queue_unheld(self):
        self.configure()
        ran, main, _ = self.land(lane=lambda *_: 1)
        self.assertEqual(len(ran), 1)
        self.assertEqual(self.state(self.identifier)["state"], mq.LANDED)
        self.assertIsNone(mq.Queue(self.repo).held())
        record, words = self.reported()
        self.assertEqual(record["lanes"]["latest"]["last"]["exit"], 1)
        self.assertIn(f"postflight: latest at {main[:12]} failed (exit 1)", words)
        # A lane that cannot even start is no different, and the next landing still lands and runs it.
        def broken(*_): raise OSError("no such launcher")
        ran, main, _ = self.land(lane=broken)
        self.assertEqual(self.state(self.identifier)["state"], mq.LANDED)
        self.assertIsNone(self.reported()[0]["lanes"]["latest"]["last"]["exit"])
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_landing_that_leaves_the_checkout_where_it_was_starts_none_and_says_why(self):
        self.configure()
        def edit(): (self.repo / "AGENTS.md").write_text("a session's edit\n")
        ran, main, _ = self.land(edit)
        self.assertEqual(ran, [])
        record, words = self.reported()
        self.assertEqual(record["skipped"]["commit"], main)
        self.assertIn("changed or untracked path(s), such as AGENTS.md", record["skipped"]["reason"])
        self.assertIn(f"postflight: latest not started at {main[:12]}, since the main checkout was left as it is: ",
                      words)
        # The next landing that follows starts it, and the skip is no longer shown.
        run(self.repo, "git", "checkout", "-q", "--", "AGENTS.md")
        ran, main, _ = self.land()
        self.assertEqual([name for _, name, _ in ran], ["latest"])
        self.assertIsNone(self.reported()[0]["skipped"])

    def test_a_project_that_does_not_follow_starts_none(self):
        self.configure(follow=False)
        with patch.object(mq, "TOOLKIT_ROOT", ROOT):
            ran, main, _ = self.land()
        self.assertEqual(ran, [])
        record, words = self.reported()
        self.assertEqual((record["skipped"]["commit"], record["skipped"]["reason"]), (main, mq.UNFOLLOWED))

    def test_a_queue_without_the_setting_starts_nothing_and_shows_nothing(self):
        config = self.config()
        config["queue"]["followLandings"] = True
        self.publish(config, "Follow")
        ran, _, said = self.land()
        self.assertEqual(ran, [])
        self.assertNotIn("postflight", said)
        record, words = self.reported()
        self.assertIsNone(record)
        self.assertNotIn("postflight", words)


if __name__ == "__main__":
    unittest.main()
