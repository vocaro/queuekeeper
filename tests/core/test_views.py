"""The views are the core's public read API: `qk view NAME --json` prints exactly what the view returns, which every
UI reads, so the command and the UIs give one answer."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch
import host_isolation  # noqa: F401
from queuekeeper import cli, health, plugins, readings, views

OBSERVED = {"devices": [
    {"name": "iPad", "state": "released", "connection": "connected", "transport": "wired", "mac": "worker", "here": False,
     "kind": "ipad", "model": "iPad Air 13-inch (M3)", "absence": None},
    {"name": "iPhone", "state": "released", "connection": "notDetected", "transport": None, "mac": None, "here": False,
     "kind": "other", "model": None,
     "absence": {"state": "unreachable", "absent": "offline", "since": "then", "said": "Offline since then, which is no error"}},
    {"name": "spare", "state": "orphan", "connection": "connected", "transport": "localNetwork", "mac": "here", "here": True,
     "kind": "iphone", "model": None, "absence": None}],
    "deferredTo": None, "error": None, "connectionError": None, "checkedAt": 100.0, "declared": [], "declaredError": None}


class Devices(unittest.TestCase):
    def view(self):
        with patch.object(plugins.DEVICES, "observations", return_value=OBSERVED):
            return views.devices()

    def test_the_view_gives_each_device_the_cores_standing(self):
        found = self.view()
        self.assertEqual(found["schemaVersion"], views.SCHEMA)
        self.assertEqual([row["standing"] for row in found["devices"]], ["good", "offline", "warning"])
        self.assertEqual([row["standing"] for row in found["devices"]], [health.device_standing(row) for row in OBSERVED["devices"]])
        self.assertEqual(found["checkedAt"], 100.0)

    def test_the_command_prints_exactly_the_view(self):
        printed = io.StringIO()
        with patch.object(plugins.DEVICES, "observations", return_value=OBSERVED), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("devices", True), 0)
        self.assertEqual(json.loads(printed.getvalue()), self.view())

    def test_the_lines_say_the_same_facts(self):
        self.assertEqual(views.lines("devices", self.view()), [
            "iPad: connected by wired on worker; released; standing good",
            "iPhone: notDetected; released; standing offline; Offline since then, which is no error",
            "spare: connected by localNetwork; orphan; standing warning"])
        self.assertEqual(views.lines("devices", {"error": "broken record"}), ["devices could not be read: broken record"])
        self.assertEqual(views.lines("devices", {**OBSERVED, "devices": [], "deferredTo": "studio"}), ["devices are managed on studio"])

    def test_a_kept_reading_is_the_view_too(self):
        # The panes and `qk dashboard now` draw from kept readings, which must carry the view's judgments.
        with patch.object(plugins.DEVICES, "observations", return_value=OBSERVED):
            self.assertEqual(readings.read_devices(), views.devices())



HOSTS = {"schemaVersion": 1, "hosts": [
    {"name": "this Mac (desk)", "role": "here", "state": "observed", "reasons": [], "limits": {"slots": 2, "slotsMax": 4},
     "slots": [{"slot": 0, "holder": "a"}, {"slot": 1, "holder": None}], "holders": [], "waiters": []},
    {"name": "build", "role": "second", "state": "unknown", "reasons": ["ssh could not reach build"]}]}
CALM = {"cpuBusy": 20.0, "busyLimit": 75.0, "load": 1.0, "memory": "normal", "screen": "unlocked", "error": None, "health": None}


def failing(error):
    def read(): raise error
    return read


class Macs(unittest.TestCase):
    def test_each_mac_carries_the_cores_judgments_of_it(self):
        busy = {**CALM, "cpuBusy": 80.0, "screen": "locked"}
        found = views.macs(lambda: HOSTS, lambda: {"here": busy})
        here, build = found["hosts"]
        self.assertEqual((found["schemaVersion"], found["read"], found["error"]), (views.SCHEMA, True, None))
        self.assertEqual((here["standing"], here["holdingBack"], here["overLimit"], here["condition"]),
                         ("warning", ["cpu", "screen"], True, busy))
        self.assertEqual((build["standing"], build["holdingBack"], build["condition"]), ("bad", [], None))
        self.assertEqual((found["unread"], found["heldBack"]), (["build"], {"this Mac (desk)": ["cpu", "screen"]}))
        self.assertEqual(views.macs(lambda: HOSTS, lambda: {"here": CALM})["hosts"][0]["standing"], "good")

    def test_a_reading_that_fails_says_why_and_conditions_that_fail_are_not_known(self):
        found = views.macs(failing(RuntimeError("no slot directory")), lambda: {"here": CALM})
        self.assertEqual((found["read"], found["error"], found["hosts"]), (False, "no slot directory", []))
        self.assertEqual(views.lines("macs", found), ["the Macs could not be read: no slot directory"])
        unknown = views.macs(lambda: HOSTS, failing(OSError("ioreg")))
        self.assertEqual((unknown["conditions"], unknown["hosts"][0]["condition"], unknown["hosts"][0]["standing"]),
                         (None, None, "good"))

    def test_the_command_prints_exactly_the_view_and_its_lines_the_same_facts(self):
        answer = views.macs(lambda: HOSTS, lambda: {"here": {**CALM, "screen": "locked"}})
        printed = io.StringIO()
        with patch.dict(views.VIEWS, {"macs": lambda: answer}), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("macs", True), 0)
        self.assertEqual(json.loads(printed.getvalue()), answer)
        self.assertEqual(views.lines("macs", answer), [
            "this Mac (desk): observed; standing warning; 1 of 4 slots held; held back by screen",
            "build: unknown; standing bad; ssh could not reach build"])


class Queue(unittest.TestCase):
    """One repository's queue as the queue view gives it."""

    def test_the_view_carries_the_snapshot_with_the_cores_judgments_of_it(self):
        now = 10_000.0
        state = {"worker": True, "held": None, "recent": [],
                 "round": {"round": "r1", "entries": ["a"], "gates": {"newer half": {"lane": "gate", "mac": "this Mac", "entries": ["a"]},
                                                                      "batch": {"lane": "gate", "mac": "the second Mac (build)", "entries": ["a"]}}},
                 "waiting": [{"id": "a", "state": "testing", "submitted": 1, "landingEstimate": {"low": 60, "high": 120, "rounds": 1, "basis": []}},
                             {"id": "b", "state": "queued", "submitted": 3, "landingEstimate": {"unknown": "no runs"}},
                             {"id": "c", "state": "queued", "submitted": 2}]}
        runs = [{"kind": "gate.ended", "lane": "gate", "status": 0, "seconds": seconds, "time": 1} for seconds in (100, 200, 300, 400, 500)]
        found = views.queue("/nowhere", state=state, journal=runs, fleet={"at": now, "detail": {}, "devices": None},
                            findings=[], now=now, kept=False)
        self.assertEqual(found["schemaVersion"], views.SCHEMA)
        self.assertEqual([one["landing"] for one in found["waiting"]],
                         [{"from": now + 60, "to": now + 120, "rounds": 1, "basis": []}, {"unknown": "no runs"}, None])
        self.assertEqual(list(found["round"]["gates"]), ["batch", "newer half"])  # in the order they land
        self.assertEqual([gate["ssh"] for gate in found["round"]["gates"].values()], ["build", None])
        self.assertEqual((found["testing"], found["pending"]), (["a"], ["c", "b"]))
        self.assertEqual(found["usualGate"], {"low": 300, "high": 500})
        self.assertEqual(found["health"], health.assess(state, runs, now=now, readings=readings.for_health({"at": now, "detail": {}}),
                                                         record=None, findings=[]))
        self.assertEqual(found["attention"], health.attention(state, runs, now))
        self.assertEqual([block["state"] for block in found["blocks"]], ["testing", "queued", "queued"])
        # Too few runs give no usual time, as for the pace sign.
        self.assertIsNone(views.queue("/nowhere", state=state, journal=runs[:4], fleet=None, findings=None, now=now, kept=False)["usualGate"])

    def test_every_repositorys_verdict_is_the_cores(self):
        quiet = {"verdict": "quiet", "level": "idle", "label": "All quiet", "sentence": "", "signs": [], "forecast": None, "findings": []}
        found = views.everywhere([("alpha", quiet, None), ("beta", None, "no queue")])
        self.assertEqual(found, {"schemaVersion": views.SCHEMA, "health": health.everywhere([("alpha", quiet, None), ("beta", None, "no queue")])})
        self.assertEqual(found["health"]["label"], "Can't tell")
        self.assertIsNone(views.everywhere([])["health"])

    def test_the_command_reads_the_queue_of_the_project(self):
        answer = {"schemaVersion": 1, "health": {"label": "All quiet", "sentence": "Nothing is waiting.", "signs": []},
                  "usualGate": None, "testing": [], "pending": [], "attention": []}
        printed = io.StringIO()
        with patch.dict(views.VIEWS, {"queue": lambda root: {**answer, "root": str(root)}}), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("queue", True, "/project"), 0)
        self.assertEqual(json.loads(printed.getvalue())["root"], "/project")
        self.assertEqual(views.lines("queue", answer), ["All quiet: Nothing is waiting.", "too few gate runs for a usual time", "0 testing, 0 waiting"])
