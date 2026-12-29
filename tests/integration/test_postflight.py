"""queue.postflight: lanes at confirmed landed revisions (vocaro/queuekeeper#589)."""
import contextlib
import fcntl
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
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import postflight, config as configuration, merge_queue as mq
from host_isolation import stretched

from test_support.queue import Fixture, GIT_ALONE, run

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
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        found = schema["properties"]["queue"]["properties"]["postflight"]
        self.assertEqual((found["type"], found["uniqueItems"], found["items"]["type"]), ("array", True, "string"))
        self.assertIn("landed revision", found["description"])


class Runner(unittest.TestCase):
    """The record, its coalescing and the runner, with a lane that a test plays."""
    def setUp(self):
        patcher = patch.dict(os.environ, GIT_ALONE)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.checkout = self.directory / "checkout"
        self.checkout.mkdir()
        run(self.checkout, "git", "init", "-q")
        run(self.checkout, "git", "config", "user.name", "Fixture")
        run(self.checkout, "git", "config", "user.email", "fixture@example.com")
        self.commits = []
        for letter in "abc":
            (self.checkout / "revision").write_text(letter)
            (self.checkout / "queuekeeper.json").write_text(json.dumps({"lanes": {"latest": {"command": [letter]}}}))
            run(self.checkout, "git", "add", "revision", "queuekeeper.json")
            run(self.checkout, "git", "commit", "-qm", letter)
            self.commits.append(run(self.checkout, "git", "rev-parse", "HEAD"))
        self.a, self.b, self.c = self.commits

    def test_landings_during_a_run_coalesce_into_one_more_at_the_newest(self):
        ran, started = [], []
        def lane(checkout, name, log, **kwargs):
            self.assertEqual(run(checkout, "git", "rev-parse", "HEAD"), postflight.read(self.directory)["lanes"][name]["running"]["wanted"])
            ran.append(postflight.read(self.directory)["lanes"][name]["running"]["wanted"])
            if len(ran) == 1:
                # Two more landings while the first run goes on: the runner they start leaves the work to this one.
                for commit in (self.b, self.c):
                    postflight.request(self.directory, self.checkout, commit, ["latest"],
                                          start=lambda *_: started.append(postflight.drain(self.directory, self.checkout)))
            letter = (Path(checkout) / "revision").read_text()
            self.assertEqual(letter, "a" if len(ran) == 1 else "c")
            self.assertEqual(json.loads((Path(checkout) / "queuekeeper.json").read_text())["lanes"]["latest"]["command"], [letter])
            return 0
        with patch.object(postflight, "run_lane", lane):
            postflight.request(self.directory, self.checkout, self.a, ["latest"],
                                  start=lambda directory, checkout, _: postflight.drain(directory, checkout))
        self.assertEqual(ran, [self.a, self.c])
        self.assertEqual(started, [0, 0])
        lane_record = postflight.read(self.directory)["lanes"]["latest"]
        self.assertEqual((lane_record["wanted"], lane_record["last"]["wanted"], lane_record["last"]["exit"]),
                         (self.c, self.c, 0))
        self.assertNotIn("running", lane_record)
        # A landing at a commit every lane has run for starts no runner.
        self.assertFalse(postflight.request(self.directory, self.checkout, self.c, ["latest"],
                                               start=lambda *_: self.fail("started a runner")))

    def test_a_failed_run_is_recorded_and_said_and_not_run_again_for_the_same_commit(self):
        with patch.object(postflight, "run_lane", return_value=1) as lane:
            postflight.request(self.directory, self.checkout, self.a, ["latest", "docs"],
                                  start=lambda directory, checkout, _: postflight.drain(directory, checkout))
            self.assertEqual([call.args[1] for call in lane.call_args_list], ["latest", "docs"])
            postflight.drain(self.directory, self.checkout)
            self.assertEqual(lane.call_count, 2)
        record = postflight.snapshot(self.directory, ["latest", "docs"])
        self.assertEqual(record["lanes"]["latest"]["last"]["exit"], 1)
        said = postflight.words(record)
        self.assertTrue(any(line.startswith(f"postflight: latest at {self.a[:12]} failed (exit 1)") and "its log is" in line
                            for line in said), said)

    def test_a_runner_that_died_mid_run_is_shown_stopped(self):
        with postflight.changing(self.directory) as state:
            state["lanes"]["latest"] = {"wanted": self.a, "running": {
                "commit": self.a, "wanted": self.a, "pid": 2 ** 22 + 12345, "started": time.time(), "log": "L"}}
        record = postflight.snapshot(self.directory, ["latest"])
        self.assertTrue(record["lanes"]["latest"]["running"]["stopped"])
        self.assertIn(f"postflight: latest at {self.a[:12]} stopped without an exit; its log is L",
                      postflight.words(record))

    def test_recovery_without_landing_and_explicit_retry(self):
        postflight.request(self.directory, self.checkout, self.a, ["latest"], start=lambda *_: None)
        with postflight.changing(self.directory) as state:
            state["lanes"]["latest"]["running"] = {
                "commit": self.a, "wanted": self.a, "pid": 2 ** 22 + 12345, "log": "old log"}
        with patch.object(postflight, "spawn", side_effect=lambda d, c, e: postflight.drain(d, c)), \
                patch.object(postflight, "run_lane", return_value=1) as lane:
            postflight.recover(self.directory, self.checkout)
            postflight.recover(self.directory, self.checkout)
            self.assertEqual(lane.call_count, 1)
            record = postflight.read(self.directory)["lanes"]["latest"]
            self.assertEqual(record["interrupted"]["log"], "old log")
            self.assertEqual(record["last"]["exit"], 1)
            lane.return_value = 0
            postflight.retry(self.directory, self.checkout, "latest")
            self.assertEqual(lane.call_count, 2)
            self.assertEqual(postflight.read(self.directory)["lanes"]["latest"]["last"]["exit"], 0)
            with self.assertRaises(ValueError):
                postflight.retry(self.directory, self.checkout, "latest")

    def test_killed_runner_does_not_overlap_a_surviving_child(self):
        (self.checkout / "scripts").mkdir()
        marker, release = self.directory / "started", self.directory / "release"
        (self.checkout / "scripts/qk").write_text(
            "import pathlib, time\n"
            f"marker, release = pathlib.Path({str(marker)!r}), pathlib.Path({str(release)!r})\n"
            "with marker.open('a') as output: output.write('attempt\\n')\n"
            "deadline = time.monotonic() + 60\n"
            "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n")
        run(self.checkout, "git", "add", "scripts/qk")
        run(self.checkout, "git", "commit", "-qm", "launcher")
        commit = run(self.checkout, "git", "rev-parse", "HEAD")
        processes = []
        self.addCleanup(release.touch)
        def start(directory, checkout, environment):
            processes.append(postflight.spawn(directory, checkout, environment))
        postflight.request(self.directory, self.checkout, commit, ["latest"], start=start)
        runner = processes[0]
        self.addCleanup(lambda: runner.kill() if runner.poll() is None else None)
        end = time.monotonic() + stretched(30)
        while not marker.exists() and time.monotonic() < end: time.sleep(0.02)
        self.assertTrue(marker.exists())
        runner.kill()
        runner.wait(timeout=stretched(10))
        # The admitted child is still alive, so even a new runner cannot claim the request.
        overlap = postflight.spawn(self.directory, self.checkout)
        self.assertEqual(overlap.wait(timeout=stretched(10)), 0)
        self.assertEqual(marker.read_text(), "attempt\n")
        release.touch()
        # A fresh runner can recover the request once the old child has ended.
        end = time.monotonic() + stretched(30)
        with (self.directory / postflight.RUNNER_LOCK).open("a") as lock:
            while time.monotonic() < end:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError: time.sleep(0.02)
            else: self.fail("surviving child did not release its lock")
        recovered = postflight.spawn(self.directory, self.checkout)
        self.assertEqual(recovered.wait(timeout=stretched(30)), 0)
        record = postflight.read(self.directory)["lanes"]["latest"]
        self.assertEqual(record["last"]["exit"], 0)
        self.assertEqual(record["interrupted"]["commit"], commit)
        self.assertEqual(marker.read_text(), "attempt\nattempt\n")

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
        run(self.checkout, "git", "add", "scripts/qk")
        run(self.checkout, "git", "commit", "-qm", "launcher")
        commit = run(self.checkout, "git", "rev-parse", "HEAD")
        def start(directory, checkout, environment):
            started.append(postflight.spawn(directory, checkout, environment))
        self.assertTrue(postflight.request(self.directory, self.checkout, commit, ["latest"], start=start))
        [process] = started
        self.assertEqual(process.wait(timeout=stretched(60)), 0)
        words, cwd = json.loads(argv.read_text())
        self.assertEqual(words, ["run", "--here", "latest"])
        self.assertNotEqual(Path(cwd).resolve(), self.checkout.resolve())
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
        def played(checkout, name, log, **kwargs):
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

    def test_a_landing_that_follows_starts_the_lanes_in_an_isolated_checkout_at_the_landed_commit(self):
        self.configure()
        ran, main, said = self.land()
        self.assertEqual([(name, revision) for _, name, revision in ran], [("latest", main)])
        self.assertNotEqual(ran[0][0], self.repo)
        self.assertIn(f"starting the postflight lanes latest at {main[:12]} after the landing", said)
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

    def test_dirty_checkout_still_runs_the_landed_revision(self):
        self.configure()
        def edit(): (self.repo / "AGENTS.md").write_text("a session's edit\n")
        ran, main, _ = self.land(edit)
        self.assertEqual([(name, revision) for _, name, revision in ran], [("latest", main)])
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "a session's edit\n")
        self.assertEqual(self.reported()[0]["lanes"]["latest"]["last"]["commit"], main)

    def test_a_project_that_does_not_follow_still_runs_postflight(self):
        self.configure(follow=False)
        with patch.object(mq, "TOOLKIT_ROOT", ROOT):
            ran, main, _ = self.land()
        self.assertEqual([(name, revision) for _, name, revision in ran], [("latest", main)])
        self.assertNotEqual(run(self.repo, "git", "rev-parse", "HEAD"), main)

    def test_off_main_and_in_use_still_run_postflight(self):
        self.configure()
        ran, main, _ = self.land(lambda: run(self.repo, "git", "checkout", "-qb", "elsewhere"))
        self.assertEqual(ran[0][2], main)
        with patch.object(mq.Worker, "stays", return_value=mq.IN_USE + ": fixture"):
            ran, main, _ = self.land()
        self.assertEqual(ran[0][2], main)

    def test_idle_worker_restarts_pending_work_and_cli_retries_failure(self):
        self.configure()
        commit = run(self.repo, "git", "rev-parse", "origin/main")
        queue = mq.Queue(self.repo)
        postflight.request(queue.directory, self.repo, commit, ["latest"], start=lambda *_: None)
        self.assertFalse(queue.waiting())
        with patch.object(postflight, "spawn", side_effect=lambda d, c, e: postflight.drain(d, c)), \
                patch.object(postflight, "run_lane", return_value=1) as lane:
            self.assertEqual(mq.run(self.repo, if_waiting=True), 0)
            self.assertEqual(lane.call_count, 1)
            self.assertEqual(mq.run(self.repo, if_waiting=True), 0)
            self.assertEqual(lane.call_count, 1)
            lane.return_value = 0
            self.assertEqual(mq.main(self.repo, SimpleNamespace(operation="postflight-retry", lane="latest")), 0)
            self.assertEqual(lane.call_count, 2)
            self.assertEqual(postflight.read(queue.directory)["lanes"]["latest"]["last"]["commit"], commit)

    def test_real_admitted_lane_uses_pinned_configuration_and_durable_destination(self):
        config = self.config()
        config["queue"].update(postflight=["latest"], followLandings=False)
        config["lanes"]["latest"] = {"command": ["python3", "latest.py", "landed"]}
        (self.repo / "latest.py").write_text(
            "import os, pathlib, subprocess, sys\n"
            "checkout = pathlib.Path(os.environ['QUEUEKEEPER_PROJECT_CHECKOUT'])\n"
            "revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "(checkout.parent / 'published.txt').write_text(revision + ' ' + sys.argv[1])\n")
        run(self.repo, "git", "add", "latest.py")
        self.publish(config)
        commit = run(self.repo, "git", "rev-parse", "HEAD")
        # Uncommitted changes to both the configuration and script must not reach the lane.
        (self.repo / "latest.py").write_text("raise RuntimeError('dirty script')\n")
        config["lanes"]["latest"]["command"][-1] = "dirty"
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        queue = mq.Queue(self.repo)
        postflight.request(queue.directory, self.repo, commit, ["latest"],
                           start=lambda *_: postflight.drain(queue.directory, self.repo))
        last = postflight.read(queue.directory)["lanes"]["latest"]["last"]
        self.assertEqual(last["exit"], 0, Path(last["log"]).read_text())
        self.assertEqual((self.repo.parent / "published.txt").read_text(), commit + " landed")
        self.assertEqual((self.repo / "latest.py").read_text(), "raise RuntimeError('dirty script')\n")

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
