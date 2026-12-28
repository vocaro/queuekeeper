"""The interruptible wait (processes.stoppable_sleep) and the isolated placement wait that sleeps with it, on a
fake clock."""
from pathlib import Path
import signal
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, processes, remote


class Clock:
    """Time that only sleeping moves. A stop signal arrives during the sleep that reaches stop_at."""

    def __init__(self, stop_at=None):
        self.now, self.slept, self.stop_at = 100.0, [], stop_at

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 6))
        self.now += seconds
        if self.stop_at is not None and self.now - 100 >= self.stop_at - 1e-9:
            processes.request_stop(signal.SIGTERM)


class Waits(unittest.TestCase):
    def clock(self, stop_at=None):
        clock = Clock(stop_at)
        for module, name, value in [(processes, "time", clock), (remote, "time", clock),
                                    (processes, "_stops", []), (processes, "_arrivals", [])]:
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return clock

    def interrupted(self, what, wait):
        with self.assertRaises(processes.Interrupted) as caught:
            wait()
        self.assertEqual(caught.exception.signum, signal.SIGTERM)
        self.assertEqual(str(caught.exception), f"Stopped by SIGTERM while {what}")


class StoppableSleep(Waits):
    def test_a_wait_runs_its_length_in_short_looks_for_a_stop(self):
        clock = self.clock()
        self.assertIsNone(processes.stoppable_sleep(0.5, "testing"))
        self.assertEqual(clock.slept, [0.2, 0.2, 0.1])
        self.assertIsNone(processes.stoppable_sleep(0, "testing"))
        self.assertIsNone(processes.stoppable_sleep(-3, "testing"))
        self.assertEqual(len(clock.slept), 3)

    def test_a_stop_that_has_arrived_ends_the_wait_before_it_sleeps(self):
        clock = self.clock()
        processes.request_stop(signal.SIGTERM)
        for seconds in (30, 0):
            self.interrupted("testing", lambda: processes.stoppable_sleep(seconds, "testing"))
        self.assertEqual(clock.slept, [])

    def test_a_stop_during_a_wait_ends_it_at_the_next_look(self):
        clock = self.clock(stop_at=0.4)
        self.interrupted("testing", lambda: processes.stoppable_sleep(30, "testing"))
        self.assertEqual(clock.slept, [0.2, 0.2])

    def test_the_command_layers_name_is_the_same_wait(self):
        self.assertIs(cli.stoppable_sleep, processes.stoppable_sleep)


class IsolatedPlacement(Waits):
    BUSY = SimpleNamespace(status=remote.BUSY)
    READY = SimpleNamespace(status=0)

    def surveys(self, *found):
        left = list(found)
        return lambda: left.pop(0) if len(left) > 1 else left[0]

    def test_a_busy_survey_is_repeated_after_each_poll_and_a_settled_one_returned(self):
        clock = self.clock()
        self.assertIs(remote.wait_isolated(self.surveys(self.BUSY, self.BUSY, self.READY), 90, poll=0.4), self.READY)
        self.assertEqual(clock.slept, [0.2] * 4)

    def test_the_wait_ends_at_its_timeout_with_the_last_survey(self):
        clock = self.clock()
        self.assertIs(remote.wait_isolated(self.surveys(self.BUSY), 0.5), self.BUSY)
        self.assertAlmostEqual(sum(clock.slept), 0.5)

    def test_the_wait_says_its_reason_once_and_again_when_it_changes(self):
        self.clock()
        busy = [SimpleNamespace(status=remote.BUSY, words=lambda words=words: words)
                for words in ("held 1s", "held 2s", "no free disk")]
        told = []
        self.assertIs(remote.wait_isolated(self.surveys(*busy, self.READY), 90, poll=0.4, tell=told.append), self.READY)
        self.assertEqual(told, ["held 1s", "no free disk"])
        told.clear()
        remote.wait_isolated(self.surveys(self.READY), 90, tell=told.append)
        self.assertEqual(told, [])

    def test_a_stop_before_the_first_survey_asks_no_mac(self):
        self.clock()
        processes.request_stop(signal.SIGTERM)
        asked = []
        self.interrupted("waiting for isolated placement",
                         lambda: remote.wait_isolated(lambda: asked.append(1) or self.READY, 90))
        self.assertEqual(asked, [])

    def test_a_stop_between_surveys_ends_the_poll(self):
        clock = self.clock(stop_at=0.2)
        self.interrupted("waiting for isolated placement",
                         lambda: remote.wait_isolated(self.surveys(self.BUSY), 90))
        self.assertEqual(clock.slept, [0.2])


if __name__ == "__main__":
    unittest.main()
