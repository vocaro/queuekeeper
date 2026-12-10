"""`qk queue activity` and `qk queue log` (queuekeeper.queue_views): the core's judgments of the queue's rounds and of a
lane's log, printed with no dashboard."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, events, merge_queue as mq, queue_views
from test_support import queue as test_merge_queue

ROUND, COMMIT = "20261210-101010", "abcdef1234567"
GATE = f"{ROUND}-{COMMIT}-gate.log"
RERUN = f"{ROUND}-{COMMIT}-rerun-1-1.log"
FAILED = ("FAIL: test_one (tests.test_a.A.test_one)\nTraceback (most recent call last):\n  File x\n"
          "AssertionError: 1 != 2\nqk unittest: 5 tests (0 skipped) FAILED\n")


class Views(test_merge_queue.Fixture):
    def setUp(self):
        super().setUp()
        self.queue = mq.Queue(self.repo)

    def emit(self, kind, **fields): events.emit(self.queue.directory, kind, **fields)

    def run_command(self, *words):
        printed, failed = io.StringIO(), io.StringIO()
        with patch("sys.stdout", printed), patch("sys.stderr", failed):
            status = cli.main(["--project", str(self.repo), "queue", *words])
        return status, printed.getvalue(), failed.getvalue()

    def journal_a_round(self):
        self.emit("entry.queued", entry="e1", subject="Add a", branch="b")
        self.emit("round.began", round=ROUND, head=COMMIT, entries=["e1"])
        self.emit("gate.began", round=ROUND, lane="gate", head=COMMIT)
        self.emit("gate.ended", round=ROUND, lane="gate", status=1, seconds=12, log=str(self.queue.logs / GATE))
        self.emit("test.flaky", commit=COMMIT, test="tests.test_a.A.test_one", issue=7)
        self.emit("entry.failed", entry="e1", why="gate failed")
        self.emit("queue.held", why="by test")

    def test_an_empty_journal_has_no_rounds(self):
        self.assertEqual(self.run_command("activity"), (0, "No round has run yet.\n", ""))
        self.assertEqual(json.loads(self.run_command("activity", "--json")[1]), {"schemaVersion": 1, "total": 0, "feed": []})

    def test_activity_prints_the_round_feed_as_json_and_in_words(self):
        self.journal_a_round()
        _, out, _ = self.run_command("activity", "--json")
        answer = json.loads(out)
        self.assertEqual(answer["total"], 1)
        notice, row = answer["feed"]
        self.assertEqual((notice["kind"], notice["notice"]), ("notice", "queue.held"))
        self.assertEqual((row["round"], row["entries"][0]["state"], row["lanes"][0]["status"]), (ROUND, "back", 1))
        self.assertEqual(row["flaky"], [{"test": "tests.test_a.A.test_one", "issue": 7}])
        _, text, _ = self.run_command("activity")
        self.assertIn(f"round {ROUND} at {COMMIT[:12]}: came back", text)
        self.assertIn("e1 back: Add a (gate failed)", text)
        self.assertIn("gate: exited 1, 12s", text)
        self.assertIn("flaky: tests.test_a.A.test_one (#7)", text)
        self.assertIn("queue.held: by test", text)

    def test_log_says_how_a_run_ended_and_what_failed(self):
        self.journal_a_round()
        (self.queue.logs / GATE).write_text(FAILED)
        (self.queue.logs / RERUN).write_text("qk unittest: 1 tests (0 skipped) OK\n")
        status, out, _ = self.run_command("log", GATE, "--json")
        answer = json.loads(out)
        self.assertEqual(status, 0)
        self.assertEqual((answer["outcome"], answer["status"], answer["lane"], answer["tests"]), ("flaky", 1, "gate", 5))
        failure, = answer["failures"]
        self.assertEqual((failure["test"], failure["line"], failure["reason"], failure["passedOnRerun"], failure["recordedFlaky"]),
                         ("tests.test_a.A.test_one", 1, "AssertionError: 1 != 2", True, True))
        self.assertEqual([one["name"] for one in answer["reruns"]], [RERUN])
        _, text, _ = self.run_command("log", GATE)
        self.assertIn(f"{GATE}: failed, then passed on rerun in 12s", text)
        self.assertIn("failed: tests.test_a.A.test_one (line 1); 1 rerun(s), all passed", text)

    def test_a_failed_run_without_reruns_is_failed(self):
        self.journal_a_round()
        (self.queue.logs / GATE).write_text(FAILED)
        self.assertEqual(json.loads(self.run_command("log", GATE, "--json")[1])["outcome"], "failed")

    def test_log_lists_recent_logs_and_refuses_an_unknown_name(self):
        self.journal_a_round()
        (self.queue.logs / GATE).write_text(FAILED)
        listed = json.loads(self.run_command("log", "--json")[1])["logs"]
        self.assertEqual([(one["name"], one["outcome"]) for one in listed], [(GATE, "failed")])
        status, out, error = self.run_command("log", "nothing.log")
        self.assertEqual((status, out), (1, ""))
        self.assertIn("no log named nothing.log", error)
        self.assertEqual(self.run_command("log", "../x")[0], 1)

    def test_the_core_does_not_import_the_dashboard(self):
        self.assertNotIn("queuekeeper_dashboard", Path(queue_views.__file__).read_text())


if __name__ == "__main__": unittest.main()
