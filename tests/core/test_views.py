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

