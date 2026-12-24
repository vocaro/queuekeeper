"""A project that leaves a platform's plugin out says so of that platform's devices, rather than calling them offline
or not physical (vocaro/queuekeeper#593), and recovery and release there keep failing safe (vocaro/queuekeeper#658). Each case runs in a process of its own, as a project's command does, so that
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
# A Mac no run reaches, which every case's stubbed check answers for.
MAC = "nobody@absent.invalid"
# The command as a project runs it. Silencing is the base's, which does nothing: no case may reach a real adb, iPhone
# or Mac, or show the owner a banner. So restoring is stubbed too, and says done, and so is the check of another Mac,
# which answers what STUB_USERS holds, {"lines": [...]} or {"error": WHY}, and notes what it was asked in STUB_ASKED.
COMMAND = """
import json, os, sys
from queuekeeper import cli, plugins, remote
def users(host, udid, since):
    with open(os.environ["STUB_ASKED"], "a") as asked: asked.write(json.dumps([host, udid]) + chr(10))
    answer = json.loads(os.environ["STUB_USERS"])
    if "error" in answer: raise RuntimeError(answer["error"])
    return answer["lines"]
remote.device_users = users
load = plugins.load
def loaded(*args, **kwargs):
    load(*args, **kwargs)
    try: from queuekeeper_mobile import platforms, upkeep
    except ImportError: return
    for platform in platforms.PLATFORMS:
        type(platform).silence = platforms.Platform.silence
        type(platform).restore = lambda self, key, entry, said: {"restore": "done", "restoreDetail": "stubbed"}
    upkeep._tell = lambda title, body: "stubbed"
plugins.load = loaded
sys.exit(cli.main(sys.argv[1:]))
"""


class MissingPlatformCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.record = self.base / "device-handoff.json"
        (self.base / "adb.txt").write_text(CONNECTED)
        (self.base / "apple.json").write_text(json.dumps({"result": {"devices": []}}))
        self.users = {"lines": []}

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
                       "QUEUEKEEPER_DEVICE_LISTING": str(self.base / "apple.json"),
                       "STUB_USERS": json.dumps(self.users), "STUB_ASKED": str(self.base / "asked.jsonl")}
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



class MissingPlatform(MissingPlatformCase):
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

class Reservation(MissingPlatformCase):
    """`reserve` without --device of a released entry's physical device (vocaro/queuekeeper#664)."""

    MAC_ONLY = ("queuekeeper_mac_desktop",)

    def reserve(self, plugins, key, revision=1):
        return self.devices(plugins, "reserve", key, "--owner", "me", "--revision", str(revision), "--purpose", "p",
                            "--release-by", "2099-01-01T00:00:00Z")

    def refused(self, plugins, key, *said):
        before = self.record.read_bytes()
        done = self.reserve(plugins, key)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        for text in (*said, "Nothing was changed"): self.assertIn(text, done.stderr)
        self.assertEqual(self.record.read_bytes(), before)

    def reserved(self, plugins, key, revision=1):
        done = self.reserve(plugins, key, revision)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.entry(key)["ownerChatID"], "me")

    def test_reserve_without_a_device_refuses_naming_the_missing_plugin(self):
        for key, device, lacking, plugin in Recovery.CASES:
            with self.subTest(key=key):
                self.write({key: device})
                self.refused(lacking, key, f"{key} records the physical device {device}",
                             f"{plugin}, is missing from this project: add \"{plugin}\"")

    def test_an_older_entry_without_the_mark_is_refused_too(self):
        for key, device, lacking, plugin in Recovery.CASES:
            with self.subTest(key=key):
                self.write({key: device})
                value = json.loads(self.record.read_text())
                del value["devices"][key]["physicalDevice"]
                self.record.write_text(json.dumps(value))
                self.refused(lacking, key, f"{plugin}, is missing")

    def test_a_project_with_no_device_plugin_at_all_refuses_a_physical_device(self):
        for key, device, _lacking, _plugin in Recovery.CASES:
            with self.subTest(key=key):
                self.write({key: device})
                self.refused(self.MAC_ONLY, key, f"{key} records the physical device {device}",
                             "no plugin that can operate it", "run this from a project that has it")

    def test_with_the_plugin_on_the_device_is_reserved(self):
        for key, device, _lacking, _plugin in Recovery.CASES:
            with self.subTest(key=key):
                self.write({key: device})
                self.reserved((APPLE, ANDROID), key)

    def test_the_foreground_and_entries_without_a_physical_device_are_reserved(self):
        self.write({"Emulator": AVD, "Simulator": SIMULATOR})
        for plugins in ((APPLE,), self.MAC_ONLY):
            with self.subTest(plugins=plugins):
                self.write({"Emulator": AVD, "Simulator": SIMULATOR})
                for key, revision in (("Emulator", 1), ("Simulator", 1), ("Unrecorded", 0), ("mac-foreground", 0)):
                    self.reserved(plugins, key, revision)


class Recovery(MissingPlatformCase):
    """A held device whose platform's plugin the project leaves out, each platform's (vocaro/queuekeeper#658)."""

    # The device, the plugins the project lists without its platform's, and that plugin.
    CASES = (("iPad", UDID, (ANDROID,), APPLE), ("AndroidPhone", SERIAL, (APPLE,), ANDROID))

    def held(self, devices, *, host=None, pending=False, active=False, marked=True, release_by="2099-01-01"):
        entries = {}
        for key, device in devices.items():
            entry = {"revision": 3, "device": device, "state": "reserved", "activeRun": active,
                     "ownerChatID": "them", "purpose": "p", "reservedAt": "2026-12-01T00:00:00+00:00",
                     "expectedReleaseBy": f"{release_by}T00:00:00+00:00"}
            if marked: entry["physicalDevice"] = True
            if host: entry["run"] = {"host": host, "startedAt": "2026-12-01T00:00:00+00:00"}
            if pending: entry["notifications"] = {"silence": "requested", "restore": "pending"}
            if active: entry.update(hostProcessIdentifier=2 ** 22 + 7, hostProcessStart="Mon Jan  1 00:00:00 2024")
            entries[key] = entry
        self.record.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": entries}))

    def asked(self):
        path = self.base / "asked.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def recover(self, plugins, key, *more):
        return self.devices(plugins, "recover", key, "--by", "me", "--revision", "3", "--verified", "looked", *more)

    def release(self, plugins, key):
        return self.devices(plugins, "release", key, "--owner", "them", "--revision", "3", "--outcome", "o",
                            "--restoration", "r")

    def refused(self, done, before, *said):
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        for text in (*said, "Nothing was changed"): self.assertIn(text, done.stderr)
        self.assertEqual(self.record.read_bytes(), before)

    def released(self, done, key):
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.entry(key)["state"], "released")
        return self.entry(key)

    def test_recover_asks_the_mac_the_run_went_to_and_refuses_while_it_may_use_the_device(self):
        for key, device, plugins, _plugin in self.CASES:
            for users, said in (({"lines": ["PID 7 names it"]}, "PID 7 names it"),
                                ({"error": "it sleeps"}, "could not be checked: it sleeps")):
                with self.subTest(key=key, said=said):
                    (self.base / "asked.jsonl").unlink(missing_ok=True)
                    self.held({key: device}, host=MAC)
                    before, self.users = self.record.read_bytes(), users
                    self.refused(self.recover(plugins, key), before, MAC, said)
                    self.assertEqual(self.asked(), [[MAC, device]])

    def test_recover_goes_ahead_once_that_mac_uses_nothing_or_it_is_recorded_unchecked(self):
        for key, device, plugins, _plugin in self.CASES:
            with self.subTest(key=key, way="checked"):
                self.held({key: device}, host=MAC)
                self.users = {"lines": []}
                entry = self.released(self.recover(plugins, key), key)
                self.assertEqual(entry["recovery"]["offload"]["host"], MAC)
                self.assertIn("checkedAt", entry["recovery"]["offload"])
            with self.subTest(key=key, way="unchecked"):
                self.held({key: device}, host=MAC)
                self.users = {"lines": ["PID 7 names it"]}
                entry = self.released(self.recover(plugins, key, "--offload-unchecked", "it is gone"), key)
                self.assertEqual(entry["recovery"]["offload"], {"host": MAC, "unchecked": "it is gone"})

    def test_a_pending_restore_stays_pending_and_nothing_releases_over_it(self):
        for key, device, plugins, plugin in self.CASES:
            self.held({key: device}, host=MAC, pending=True)
            before = self.record.read_bytes()
            for done in (self.release(plugins, key), self.recover(plugins, key),
                         self.recover(plugins, key, "--offload-unchecked", "it is gone"),
                         *(self.devices(plugins, "notifications", action, key, "--owner", "them", "--revision", "3")
                           for action in ("restore", "silence"))):
                with self.subTest(key=key, command=done.args[-8:]):
                    self.refused(done, before, f"{plugin}, is missing from this project: add \"{plugin}\"",
                                 "or run this from a project that has it")

    def test_the_holder_releases_and_the_owner_of_the_way_out_restores_once_the_plugin_is_on(self):
        for key, device, lacking, _plugin in self.CASES:
            with self.subTest(key=key):
                self.held({key: device})
                self.released(self.release(lacking, key), key)
                self.held({key: device}, pending=True)
                entry = self.released(self.release((APPLE, ANDROID), key), key)
                self.assertEqual(entry["notifications"]["restore"], "done")

    def test_with_the_plugin_on_recovery_restores_and_checks_as_before(self):
        for key, device, _lacking, _plugin in self.CASES:
            with self.subTest(key=key):
                self.held({key: device}, host=MAC, pending=True)
                before, self.users = self.record.read_bytes(), {"lines": ["PID 7 names it"]}
                self.refused(self.recover((APPLE, ANDROID), key), before, MAC, "PID 7 names it")
                self.users = {"lines": []}
                entry = self.released(self.recover((APPLE, ANDROID), key), key)
                self.assertEqual(entry["notifications"]["restore"], "done")

    def test_a_project_with_no_device_plugin_at_all_checks_and_keeps_the_restore_pending(self):
        only = ("queuekeeper_mac_desktop",)
        for key, device, _lacking, _plugin in self.CASES:
            with self.subTest(key=key):
                self.held({key: device}, host=MAC)
                before, self.users = self.record.read_bytes(), {"lines": ["PID 7 names it"]}
                self.refused(self.recover(only, key), before, MAC, "PID 7 names it")
                self.held({key: device}, pending=True)
                before = self.record.read_bytes()
                for done in (self.release(only, key), self.recover(only, key)):
                    self.refused(done, before, "no plugin that can put them back",
                                 "run this from a project that has it")

    def test_status_and_doctor_give_the_overdue_notice_without_promising_a_restore(self):
        code = """
import sys
from queuekeeper import cli
assert cli.main(["--project", sys.argv[1], "devices", "path"]) == 0
from queuekeeper_mobile import doctor
print(chr(10).join(doctor.overdue_silences(None, None)))
"""
        for key, device, plugins, plugin in self.CASES:
            for active in (False, True):
                with self.subTest(key=key, orphan=active):
                    self.held({key: device}, pending=True, active=active, release_by="2026-12-02")
                    before = self.record.read_bytes()
                    status = self.devices(plugins, "status")
                    doctor = self.run_python(code, self.project(*plugins))
                    for done in (status, doctor):
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertIn("Do Not Disturb may still be on", done.stdout)
                        self.assertIn(f"This project cannot put them back: {key} records", done.stdout)
                        self.assertIn(plugin, done.stdout)
                        self.assertNotIn("by itself at", done.stdout)
                    self.assertNotIn(f"devices take {key}", status.stdout)
                    self.assertNotIn("devices notifications silence", status.stdout)
                    if active:
                        self.assertIn("not recovered by itself:", status.stdout)
                        self.assertNotIn("its recovery is due", status.stdout)
                    self.assertEqual(self.record.read_bytes(), before)

    def test_upkeep_over_two_devices_puts_right_only_the_one_whose_platform_is_on(self):
        self.held({"iPad": UDID, "AndroidPhone": SERIAL}, pending=True, release_by="2026-12-02")
        lacking = self.entry("AndroidPhone")
        done = self.devices((APPLE,), "status")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.entry("iPad")["notifications"]["restore"], "done")
        self.assertEqual(self.entry("AndroidPhone"), lacking)

    def test_an_older_entry_without_the_mark_and_a_remote_command_naming_the_device(self):
        code = """
import json, sys
from queuekeeper import cli
assert cli.main(["--project", sys.argv[1], "devices", "path"]) == 0
from queuekeeper_mobile import leases
print(json.dumps(leases.named_devices(["adb", "-s", sys.argv[2], "shell"])))
"""
        self.held({"AndroidPhone": SERIAL}, host=MAC, marked=False)
        done = self.run_python(code, self.project(APPLE), SERIAL)
        self.assertEqual(json.loads(done.stdout.splitlines()[-1]), {"AndroidPhone": SERIAL}, done.stderr)
        before, self.users = self.record.read_bytes(), {"lines": ["PID 7 names it"]}
        self.refused(self.recover((APPLE,), "AndroidPhone"), before, MAC, "PID 7 names it")
        done = self.devices((APPLE,), "defer", "bench")
        self.refused(done, before, "AndroidPhone holds a physical device")


if __name__ == "__main__":
    unittest.main()
