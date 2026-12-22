"""The dashboard's readings (queuekeeper_dashboard.sources) and its flow projection (flow): Queue and Farm each draw
without the other, one reading serves both, a saved reading stays apart from the live one, and every view draws the
flow map from the same projection."""
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import views
from queuekeeper_dashboard import command, flow as flows, sources
from queuekeeper_dashboard.panels import farm, home, queue
from test_support import dashboard


class Sources(dashboard.Fixture):
    def setUp(self):
        super().setUp()
        self.commit("one.txt", "one")
        self.add("one")
        self.asked = []
        self.release = threading.Event()
        self.release.set()
        observed = sources.read_macs
        def read():
            self.asked.append(1)
            self.release.wait(host_isolation.stretched(10))
            return observed()
        replaced = patch.object(sources, "read_macs", read)
        replaced.start()
        self.addCleanup(replaced.stop)
        self.addCleanup(self.release.set)

    def settle_reading(self):
        deadline = time.monotonic() + host_isolation.stretched(10)
        while sources.LIVE._state["busy"] and time.monotonic() < deadline: time.sleep(0.01)
        self.assertFalse(sources.LIVE._state["busy"])

    def without(self, name):
        """The panel name cannot be imported."""
        return patch.dict(sys.modules, {f"queuekeeper_dashboard.panels.{name}": None})

    def test_queue_draws_without_farm_and_says_farms_line_is_at_fault(self):
        self.read_farm()
        with self.without("farm"):
            found = queue.data(self.one, {})
            every = queue.everywhere({"project": self.one}, {})
        self.assertEqual([mac["name"] for mac in found["flow"]["macs"]], ["this Mac (desk)", "build"])
        self.assertEqual([row["name"] for row in every["repositories"]], ["project"])
        [line] = [line for line in found["overview"]["lines"] if line["panel"] == "farm"]
        self.assertIn("This panel has a fault", line["text"])

    def test_farm_draws_without_queue(self):
        self.read_farm()
        with self.without("queue"):
            one, every = farm.data(self.one, {}), farm.everywhere({"project": self.one}, {})
        self.assertEqual([queue_["name"] for queue_ in one["flow"]["queues"]], ["project"])
        self.assertEqual([queue_["name"] for queue_ in every["flow"]["queues"]], ["project"])

    def test_a_queue_that_cannot_be_read_leaves_farm_drawing_the_others(self):
        broken = type(self.one)("broken", self.base / "gone")
        with patch.object(broken, "snapshot", side_effect=RuntimeError("no queue")):
            found = farm.everywhere({"broken": broken, "project": self.one}, {})
        self.assertEqual([queue_["name"] for queue_ in found["flow"]["queues"]], ["project"])

    def test_one_reading_serves_both_panels_and_concurrent_requests_until_it_is_old(self):
        self.release.clear()
        threads = [threading.Thread(target=call) for call in
                   (lambda: queue.data(self.one, {}), lambda: farm.data(self.one, {}),
                    lambda: home.data(self.one, {}), lambda: farm.summary(self.one)) * 2]
        for thread in threads: thread.start()
        for thread in threads: thread.join(host_isolation.stretched(30))
        self.assertFalse(any(thread.is_alive() for thread in threads))  # none waits for the reading
        self.release.set()
        self.settle_reading()
        self.assertEqual(len(self.asked), 1)
        queue.data(self.one, {}), farm.data(self.one, {})
        self.assertEqual(len(self.asked), 1)
        sources.LIVE._state["at"] = time.time() - sources.FRESH - 1
        farm.data(self.one, {}), queue.data(self.one, {})
        self.settle_reading()
        self.assertEqual(len(self.asked), 2)

    def test_a_saved_reading_asks_nothing_and_leaves_the_live_one_alone(self):
        kept = {"fleet": {"at": 500.0, "detail": {"here": {"memory": "normal"}}, "devices": {"devices": []},
                          "environmentHosts": []}, "doctor": {str(self.one.root): []}}
        with patch.object(views, "kept", return_value=kept):
            saved = command.from_kept([self.one.root])
        with patch.object(sources.Live, "refresh", side_effect=AssertionError("a Mac was asked")), \
                patch.object(sources.Live, "fleet", side_effect=AssertionError("live fleet")), \
                patch.object(sources.Live, "findings", side_effect=AssertionError("live doctor")):
            found = [queue.data(self.one, {}, saved), queue.data(self.one, {"gate": "batch"}, saved),
                     queue.everywhere({"project": self.one}, {}, saved), farm.data(self.one, {}, source=saved),
                     farm.everywhere({"project": self.one}, {}, saved), home.data(self.one, {}, source=saved)]
        self.assertEqual(self.asked, [])
        # Home and everywhere answer a source's error in words, so look for them too.
        said = json.dumps(found)
        for words in ("a Mac was asked", "live fleet", "live doctor"): self.assertNotIn(words, said)
        self.assertEqual([one["name"] for one in found[4]["flow"]["queues"]], ["project"])
        self.assertEqual((found[3]["readAt"], found[3]["hosts"]), (500.0, []))
        live = sources.LIVE.fleet()
        self.assertEqual((live.at, live.detail, live.devices, sources.LIVE.unasked), (0.0, {}, None, False))
        self.settle_reading()
        self.assertEqual(len(self.asked), 1)  # the next live request reads for itself

    def test_single_combined_and_saved_views_draw_the_flow_map_from_one_projection(self):
        self.read_farm()
        kept = {"fleet": None, "doctor": {str(self.one.root): []}}
        for source in (sources.LIVE, sources.Saved(kept)):
            with self.subTest(source=type(source).__name__), patch.object(time, "time", return_value=time.time()):
                answer, part = queue.data(self.one, {}, source), flows.part(self.one, source)
                self.assertEqual(flows.model(part, "project"), flows.model(answer, "project"))
                every = queue.everywhere({"project": self.one}, {}, source)
                read = [("project", part)]
                self.assertEqual(flows.model(flows.everywhere(read, time.time())), flows.model(every))
                self.assertEqual(json.dumps(part["flow"]), json.dumps(answer["flow"]))


if __name__ == "__main__": unittest.main()
