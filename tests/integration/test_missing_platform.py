"""A project that leaves a platform's plugin out says so of that platform's devices, rather than calling them offline
or not physical (vocaro/queuekeeper#593). Each case runs in a process of its own, as a project's command does, so that
only the plugins its queuekeeper.json lists are switched on, against a record and device listings of its own."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import host_isolation
from queuekeeper.checkout import source_paths

USES = ("queuekeeper_apple", "queuekeeper_android")
APPLE, ANDROID = USES
# An adb serial, a hardware UDID and a simulator's UUID that name no device.
SERIAL = "zzz9absent0017ab"
UDID = "00008120-0000000000000001"
SIMULATOR = "00000000-AAAA-BBBB-CCCC-000000000001"
AVD = "avd:Pixel_Test_1"
CONNECTED = f"List of devices attached\n{SERIAL} device usb:1-1 product:p model:Test_Phone device:d transport_id:1\n\n"
GONE = "List of devices attached\n\n"
# The command as a project runs it. Silencing is the base's, which does nothing: no case may reach a real adb.
COMMAND = """
import sys
from queuekeeper import cli, plugins
load = plugins.load
def loaded(*args, **kwargs):
    load(*args, **kwargs)
    from queuekeeper_mobile import platforms
    for platform in platforms.PLATFORMS: type(platform).silence = platforms.Platform.silence
plugins.load = loaded
sys.exit(cli.main(sys.argv[1:]))
"""


class MissingPlatform(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.record = self.base / "device-handoff.json"
        (self.base / "adb.txt").write_text(CONNECTED)
        (self.base / "apple.json").write_text(json.dumps({"result": {"devices": []}}))

    def write(self, entries, declarations=None, uses=None):
        value = {"vocaroDeviceHandoff": 1, "revision": 1, "devices": {
            key: {"revision": 1, "device": device, "state": "released", "activeRun": False, "ownerChatID": None,
                  **({} if device.startswith("avd:") or device == SIMULATOR else {"physicalDevice": True})}
            for key, device in entries.items()}}
        if declarations:
            value["declarations"] = {key: {"reach": ["cable"], "absent": absent, "declaredBy": "owner",
                                           "declaredAt": "2026-12-01T00:00:00+00:00"}
                                     for key, absent in declarations.items()}
        if uses:
            value["deviceUse"] = {key: {"use": use, "declaredBy": "owner", "declaredAt": "2026-12-01T00:00:00+00:00"}
                                  for key, use in uses.items()}
        self.record.write_text(json.dumps(value))

    def long_missing(self, identifier):
        """The history of a device no Mac has reached for an hour, past the settle time."""
        at = time.time() - 3600
        (self.base / "device-reach.json").write_text(json.dumps(
            {"version": 1, "devices": {identifier: {"reachedAt": None, "missingSince": at, "ways": {}}}}))

    def run_python(self, code, *arguments):
        environment = {**os.environ,
                       "PYTHONPATH": os.pathsep.join(map(str, source_paths())),
                       "QUEUEKEEPER_DEVICE_RECORD": str(self.record),
                       "QUEUEKEEPER_ADB_LISTING": str(self.base / "adb.txt"),
                       "QUEUEKEEPER_DEVICE_LISTING": str(self.base / "apple.json")}
        return subprocess.run([sys.executable, "-c", code, *arguments], cwd=self.base, env=environment,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=host_isolation.stretched(120))

    def project(self, *plugins):
        folder = self.base / "-".join(plugins)
        folder.mkdir(exist_ok=True)
        (folder / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "one", "plugins": list(plugins), "lanes": {}}))
        return str(folder)

    def devices(self, plugins, *arguments):
        return self.run_python(COMMAND, "--project", self.project(*plugins), "devices", *arguments)

    def take(self, plugins, key):
        return self.devices(plugins, "take", key, "--owner", "me", "--purpose", "p", "--release-by",
                            "2099-01-01T00:00:00Z", "--wait", "0")

    def status(self, plugins):
        done = self.devices(plugins, "status")
        self.assertEqual(done.returncode, 0, done.stderr)
        return {line.partition(": declared")[0]: line for line in done.stdout.splitlines() if ": declared" in line}

    def status_json(self, plugins):
        done = self.devices(plugins, "status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        return {item["key"]: item for item in json.loads(done.stdout)["devices"]}

    def entry(self, key):
        return json.loads(self.record.read_text())["devices"][key]

    def test_status_names_the_missing_plugin_instead_of_calling_the_device_offline(self):
        self.write({"AndroidPhone": SERIAL}, {"AndroidPhone": "offline"}, {"AndroidPhone": "ask"})
        self.long_missing(SERIAL)
        history = json.loads((self.base / "device-reach.json").read_text())
        line = self.status((APPLE,))["AndroidPhone"]
        self.assertIn(f"AndroidPhone records the physical device {SERIAL}, but the android platform's plugin, "
                      f"{ANDROID}, is missing from this project", line)
        self.assertIn("does not say it is offline", line)
        self.assertNotIn("Offline since", line)
        self.assertIn("Use: ask the owner first", line)
        item = self.status_json((APPLE,))["AndroidPhone"]
        self.assertEqual((item["unrecognized"]["platform"], item["unrecognized"]["plugin"]), ("android", ANDROID))
        self.assertEqual((item["device"], item["seen"], item["use"]), (SERIAL, [], "ask"))
        self.assertEqual((item["declaration"]["absent"], item["problems"]), ("offline", []))
        self.assertNotIn("absence", item)
        # No reading of a platform that is off counts toward the device's absence.
        self.assertEqual(json.loads((self.base / "device-reach.json").read_text()), history)

    def test_take_and_reserve_refuse_naming_the_plugin_and_reserve_nothing(self):
        self.write({"AndroidPhone": SERIAL}, {"AndroidPhone": "offline"}, {"AndroidPhone": "standing"})
        before = self.entry("AndroidPhone")
        done = self.take((APPLE,), "AndroidPhone")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn(f"{ANDROID}, is missing from this project: add \"{ANDROID}\" to \"plugins\"", done.stderr)
        self.assertIn("Nothing was changed", done.stderr)
        self.assertNotIn("does not name a physical device", done.stderr)
        self.assertIn("declared standing use", done.stderr)
        done = self.devices((APPLE,), "reserve", "AndroidPhone", "--owner", "me", "--revision", "1", "--purpose", "p",
                            "--release-by", "2099-01-01T00:00:00Z", "--device", SERIAL)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn(f"{ANDROID}, is missing", done.stderr)
        self.assertEqual(self.entry("AndroidPhone"), before)
        self.assertFalse(json.loads(self.record.read_text()).get("queues"))

    def test_an_apple_device_in_a_project_without_its_plugin_names_that_one(self):
        self.write({"iPad": UDID}, {"iPad": "error"})
        self.long_missing(UDID)
        self.assertIn(f"{APPLE}, is missing", self.status((ANDROID,))["iPad"])
        done = self.take((ANDROID,), "iPad")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn(f"{APPLE}, is missing", done.stderr)

    def test_a_physical_device_no_platform_identifies_has_an_unknown_platform(self):
        self.write({"Mystery": "??"}, {"Mystery": "offline"})
        line = self.status((APPLE,))["Mystery"]
        self.assertIn("its platform is unknown", line)
        self.assertNotIn("queuekeeper_", line)
        done = self.take((APPLE,), "Mystery")
        self.assertIn("its platform is unknown", done.stderr)
        self.assertNotIn("queuekeeper_", done.stderr)
        self.assertEqual(done.returncode, 2)

    def test_with_both_plugins_an_offline_phone_is_still_offline(self):
        self.write({"AndroidPhone": SERIAL}, {"AndroidPhone": "offline"})
        (self.base / "adb.txt").write_text(GONE)
        self.long_missing(SERIAL)
        line = self.status((APPLE, ANDROID))["AndroidPhone"]
        self.assertIn("Offline since", line)
        self.assertNotIn("missing from this project", line)
        item = self.status_json((APPLE, ANDROID))["AndroidPhone"]
        self.assertEqual(item["absence"]["state"], "unreachable")
        self.assertNotIn("unrecognized", item)

    def test_with_both_plugins_each_phone_is_recognized_and_taken_under_its_grant(self):
        for use, said in (("standing", "declared standing use"), ("ask", "declared it ask-first"),
                          (None, "has not declared its use")):
            with self.subTest(use=use):
                self.write({"AndroidPhone": SERIAL, "iPad": UDID}, {"AndroidPhone": "offline"},
                           {key: use for key in ("AndroidPhone", "iPad")} if use else None)
                self.assertIn("Read:", self.status((APPLE, ANDROID))["AndroidPhone"])
                for key in ("AndroidPhone", "iPad"):
                    done = self.take((APPLE, ANDROID), key)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn(said, done.stderr)
                    self.assertEqual(self.entry(key)["ownerChatID"], "me")

    def test_an_emulator_or_simulator_keeps_the_pool_guidance(self):
        self.write({"Emulator": AVD, "Simulator": SIMULATOR})
        for plugins, key in (((APPLE, ANDROID), "Emulator"), ((APPLE,), "Emulator"), ((ANDROID,), "Simulator")):
            with self.subTest(plugins=plugins, key=key):
                done = self.take(plugins, key)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("take simulators and emulators from their pools", done.stderr)
                self.assertNotIn("missing", done.stderr)

    def test_a_run_health_and_doctor_still_stop_at_the_device_and_say_why(self):
        code = """
import json, sys
from queuekeeper import cli, health, plugins
assert cli.main(["--project", sys.argv[1], "devices", "path"]) == 0
from queuekeeper_mobile import observations, platforms, reach
record = sys.argv[2]
placed = reach.placement(record, ["AndroidPhone"], "bench")
seen = observations.read_devices()
print(json.dumps({"placed": placed, "findings": reach.findings(record), "row": seen["devices"][0],
                  "declared": seen["declared"], "sign": health.devices(seen, {}),
                  "on": [platform.name for platform in platforms.PLATFORMS]}))
"""
        for absent, status, index in (("offline", "not run", 1), ("error", "hold", 0)):
            with self.subTest(absent=absent):
                self.write({"AndroidPhone": SERIAL}, {"AndroidPhone": absent})
                done = self.run_python(code, self.project(APPLE), str(self.record))
                self.assertEqual(done.returncode, 0, done.stderr)
                found = json.loads(done.stdout.splitlines()[-1])
                self.assertEqual(found["placed"]["status"], status)
                self.assertIn(ANDROID, found["placed"]["lines"][0])
                self.assertIn(ANDROID, found["findings"][index][0])
                self.assertEqual((found["row"]["connection"], found["row"]["absence"]), ("unknown", None))
                self.assertEqual(found["declared"][0]["state"], "unrecognized")
                self.assertIn(ANDROID, found["sign"]["text"] if "text" in found["sign"] else json.dumps(found["sign"]))
                # Asking which platform owns the device switched none on.
                self.assertEqual(found["on"], ["apple"])

    def test_a_platform_asked_about_before_it_is_switched_on_can_still_be(self):
        code = f"""
import json
from queuekeeper import plugins
from queuekeeper_mobile import platforms
plugins.load(["{APPLE}"])
asked = platforms.unrecognized("{SERIAL}", held_physical=True)["plugin"]
before = [platform.name for platform in platforms.PLATFORMS]
plugins.load(["{ANDROID}"])
print(json.dumps([asked, before, sorted(platform.name for platform in platforms.PLATFORMS),
                  platforms.unrecognized("{SERIAL}", held_physical=True)]))
"""
        done = self.run_python(code)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout.splitlines()[-1]),
                         [ANDROID, ["apple"], ["android", "apple"], None])


if __name__ == "__main__":
    unittest.main()
