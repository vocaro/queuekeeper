import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, disk, offload_host, plugins
from queuekeeper_apple import disk as apple_disk
from queuekeeper_mobile import devices
from queuekeeper_mac_desktop import reservations
import host_isolation

apple_disk.register()
LATER = time.time() + 10 * 86400  # every fixture looks idle from here

def git(cwd, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                       GIT_AUTHOR_EMAIL="test@example.com", GIT_COMMITTER_NAME="Test",
                       GIT_COMMITTER_EMAIL="test@example.com")
    return subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True,
                          env=environment).stdout.strip()


def commit(cwd, name, text):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.home = self.root / "home"
        self.development = self.home / "Development"
        self.main = self.development / "Project"
        self.main.mkdir(parents=True)
        git(self.main, "init", "-q", "-b", "main")
        commit(self.main, "README", "first\n")
        self.publish()

    def publish(self):
        """Point origin/main at the main checkout's HEAD, as a fetch would."""
        git(self.main, "update-ref", "refs/remotes/origin/main", "HEAD")

    def worktree(self, name, parent=None, branch=None):
        path = (parent or self.main / ".claude/worktrees") / name
        git(self.main, "worktree", "add", "-q", *(["-b", branch] if branch else ["--detach"]), str(path), "origin/main")
        return path

    def host(self, processes=(), now=LATER, **values):
        return apple_disk.Host(home=self.home, development=self.development, now=now, min_idle=86400,
                         processes=list(processes), **values)

    def items(self, host, categories=None):
        return {item.path: item for item in disk.inventory(host, disk.Sizes(measure=False), categories)}


def device(name, state="Shutdown", used="2026-01-01T00:00:00Z", **extra):
    return {"udid": str(uuid.uuid4()).upper(), "name": name, "state": state, "isAvailable": True,
            "lastUsedAt": used, **extra}


class SimulatorTests(Fixture):
    def simulators(self, devices, **values):
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": devices}}
        items = disk.inventory(self.host(simulators=listing, **values), disk.Sizes(measure=False), ["simulator"])
        return {item.path.split(" ")[0]: item for item in items}

    def test_an_abandoned_disposable_device_is_a_candidate_and_a_pool_device_never_is(self):
        disposable = device(f"Project-iPhone-{uuid.uuid4()}")
        pool = device("Project Duo 1")
        unavailable_pool = device("Project Duo 2", isAvailable=False, availabilityError="runtime missing")
        default = device("iPhone 17 Pro")
        items = self.simulators([disposable, pool, unavailable_pool, default],
                                default_devices=frozenset({default["udid"]}))
        self.assertEqual(items[disposable["udid"]].status, disk.CANDIDATE, items[disposable["udid"]].reason)
        self.assertEqual(items[disposable["udid"]].command, ["xcrun", "simctl", "delete", disposable["udid"]])
        self.assertEqual(items[pool["udid"]].status, disk.KEPT)
        self.assertIsNone(items[pool["udid"]].command)
        # Xcode makes its defaults again, and nothing runs on a device whose runtime is gone (the owner's
        # decision, 2026-11-03).
        self.assertEqual(items[unavailable_pool["udid"]].status, disk.CANDIDATE)
        self.assertEqual(items[default["udid"]].status, disk.CANDIDATE)
        self.assertEqual(items[default["udid"]].command, ["xcrun", "simctl", "delete", default["udid"]])

    def test_a_pool_template_is_kept_until_its_runtime_is_gone(self):
        template = device("Project Duo template (iOS-27-0)")
        gone = device("Project iPad template (iOS-27-0)", isAvailable=False, availabilityError="runtime missing")
        # The same name in another pool, or on another runtime than its name says, is no template of this pool.
        stranger = device("Other Duo template (iOS-27-0)")
        mislabeled = device("Project Duo template (iOS-26-0)")
        record = json.dumps({"devices": {"Project Duo template (iOS-27-0)": {"device": template["udid"],
                                                                             "state": "released"}}})
        items = self.simulators([template, gone, stranger, mislabeled], pools=frozenset({"Project"}),
                                records={"/record.json": record})
        self.assertEqual(items[template["udid"]].status, disk.KEPT)
        self.assertIn("the Project pool's warmed template", items[template["udid"]].reason)
        self.assertIsNone(items[template["udid"]].command)
        self.assertEqual(items[gone["udid"]].status, disk.CANDIDATE)
        self.assertIn("its runtime gone; the next new member of the kind warms another", items[gone["udid"]].reason)
        # Its deletion goes through the pool's prune, which reserves it, checks it again and records it.
        self.assertEqual(items[gone["udid"]].command[-8:],
                         ["apple", "simulator-pool", "--pool", "Project", "--owner", "qk disk", "prune", gone["udid"]])
        for other in (stranger, mislabeled):
            self.assertNotIn("warmed template", items[other["udid"]].reason)
        self.assertNotIn("out of use", items[template["udid"]].reason)

    def test_a_pool_template_whose_warm_up_failed_says_it_is_out_of_use(self):
        # vocaro/queuekeeper#203: the pool's record of failed warm-ups in a row shows beside the template.
        template, gone = device("Project Duo template (iOS-27-0)"), device("Project iPad template (iOS-27-0)", isAvailable=False)
        failures = {"count": 2, "installedBuilds": ["24A434"], "lastAt": "2026-11-27T02:23:00+00:00",
                    "why": "its warm-up failed, so it is out of use: its VoiceOver was not warmed: silent for 180 s"}
        record = json.dumps({"devices": {
            "Project Duo template (iOS-27-0)": {"device": template["udid"], "state": "released", "warmFailures": failures},
            "Project iPad template (iOS-27-0)": {"device": gone["udid"], "state": "released", "warmFailures": failures}}})
        items = self.simulators([template, gone], pools=frozenset({"Project"}), records={"/record.json": record})
        self.assertEqual(items[template["udid"]].status, disk.KEPT)
        self.assertIn("; out of use: 2 failed warm-ups in a row, the last at 2026-11-27T02:23:00+00:00: its warm-up "
                      "failed, so it is out of use: its VoiceOver was not warmed: silent for 180 s, until a take "
                      "remakes it", items[template["udid"]].reason)
        self.assertEqual(items[gone["udid"]].status, disk.CANDIDATE)
        self.assertIn("out of use: 2 failed warm-ups in a row", items[gone["udid"]].reason)

    def test_a_pool_member_is_a_candidate_only_under_the_pruning_rule(self):
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        # historical issue 259: an hour after its use and release, any member but the lowest of its kind goes.
        lowest, stale, recent, released, booted = (device("Project Duo 1", used=stamp(0)),
            device("Project Duo 2", used=stamp(3 / 24)), device("Project Duo 3", used=stamp(0.5 / 24)),
            device("Project Duo 4", used=stamp(3 / 24)), device("Project Duo 5", state="Booted", used=stamp(20)))
        other = device("Other Duo 2", used=stamp(40))
        record = json.dumps({"devices": {"Project Duo 4": {"device": released["udid"], "state": "released",
                                                           "releasedAt": stamp(0.5 / 24)}}})
        items = self.simulators([lowest, stale, recent, released, booted, other], pools=frozenset({"Project"}),
                                records={"/record.json": record})
        self.assertEqual(items[stale["udid"]].status, disk.CANDIDATE, items[stale["udid"]].reason)
        self.assertEqual(items[stale["udid"]].command[-8:],
                         ["apple", "simulator-pool", "--pool", "Project", "--owner", "qk disk", "prune", stale["udid"]])
        self.assertIn("eligible for pruning", items[stale["udid"]].reason)
        for member, reason in ((lowest, "lowest-numbered"), (recent, "within 1 hour"), (released, "was released"),
                               (booted, "Booted")):
            self.assertEqual(items[member["udid"]].status, disk.KEPT, reason)
            self.assertIn(reason, items[member["udid"]].reason)
        # A device in no configured pool is the owner's, however old.
        self.assertEqual(items[other["udid"]].status, disk.KEPT)
        self.assertIn("in no project's pool", items[other["udid"]].reason)

    def test_a_member_or_template_simctl_may_not_delete_is_its_owners(self):
        # vocaro/queuekeeper#669: each cleanup would try it again and fail.
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        lowest, refused, timed = (device("Project Duo 1", used=stamp(0)), device("Project Duo 2", used=stamp(1)),
                                  device("Project Duo 3", used=stamp(1)))
        template = device("Project iPad template (iOS-27-0)", isAvailable=False, availabilityError="runtime missing")
        entry = lambda found, refused: {"device": found["udid"], "state": "released", "releasedAt": stamp(0), "run": "Pruning failed: x", "deletionFailed": {
            "at": stamp(0.1), "count": 2, "error": "code=513", "refused": refused}}
        record = json.dumps({"devices": {refused["name"]: entry(refused, True), timed["name"]: entry(timed, False),
                                         template["name"]: entry(template, True)}})
        items = self.simulators([lowest, refused, timed, template], pools=frozenset({"Project"}),
                                records={"/record.json": record})
        for found in (refused, template):
            self.assertEqual(items[found["udid"]].status, disk.OWNER)
            self.assertIn("that simctl could not delete: deletion failed 2 times", items[found["udid"]].reason)
            self.assertEqual(items[found["udid"]].command[-2:], ["prune", found["udid"]])
        self.assertEqual(items[timed["udid"]].status, disk.CANDIDATE)

    def test_a_kind_unused_for_7_days_offers_its_last_member_and_then_its_template(self):
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        of = lambda name, kind, days: device(name, used=stamp(days), deviceTypeIdentifier=kind)
        left, template = of("Project Duo 1", "duo", 8), of("Project Duo template (iOS-27-0)", "duo", 8)
        kept, current = of("Project iPad 1", "ipad", 6), of("Project iPad template (iOS-27-0)", "ipad", 8)
        orphan, fresh = of("Project Max template (iOS-27-0)", "max", 8), of("Project Mini template (iOS-27-0)", "mini", 6)
        items = self.simulators([left, template, kept, current, orphan, fresh], pools=frozenset({"Project"}))
        self.assertEqual(items[left["udid"]].status, disk.CANDIDATE, items[left["udid"]].reason)
        self.assertIn("the last member of a kind unused as long", items[left["udid"]].reason)
        self.assertEqual(items[left["udid"]].command[-2:], ["prune", left["udid"]])
        # A template waits for its kind's last member, whose pruning deletes it; one with no member left is offered.
        for held, why in ((template, "its kind has members"), (current, "its kind has members"), (fresh, "within 7 days")):
            self.assertEqual(items[held["udid"]].status, disk.KEPT, why)
            self.assertIn(why, items[held["udid"]].reason)
        self.assertIn("within 7 days, and the lowest-numbered member", items[kept["udid"]].reason)
        self.assertEqual(items[orphan["udid"]].status, disk.CANDIDATE, items[orphan["udid"]].reason)
        self.assertIn("its kind has no member left", items[orphan["udid"]].reason)
        self.assertEqual(items[orphan["udid"]].command[-2:], ["prune", orphan["udid"]])

    def test_short_of_space_a_kind_idle_past_the_cutoff_offers_its_last_member_and_then_its_template(self):
        stamp = lambda hours: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - hours * 3600))
        of = lambda name, kind, hours: device(name, used=stamp(hours), deviceTypeIdentifier=kind)
        left, template = of("Project Duo 1", "duo", 48), of("Project Duo template (iOS-27-0)", "duo", 200)
        busy, held = of("Project iPad 1", "ipad", 48), of("Project iPad template (iOS-27-0)", "ipad", 200)
        today = of("Project Max 1", "max", 12)
        busy["state"] = "Booted"
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": [template, left, held, busy, today]}}
        host = self.host(simulators=listing, pools=frozenset({"Project"}))
        standard = {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["simulator"])}
        self.assertEqual(standard[left["udid"]].status, disk.KEPT)
        host.cutoff = 30 * 3600
        found = disk.inventory(host, disk.Sizes(measure=False), ["simulator"])
        items = {item.path.split(" ")[0]: item for item in found}
        self.assertEqual(items[left["udid"]].status, disk.CANDIDATE, items[left["udid"]].reason)
        self.assertEqual(items[left["udid"]].command[-4:], ["prune", "--kind-idle-hours", "30.00", left["udid"]])
        self.assertEqual(items[template["udid"]].status, disk.CANDIDATE, items[template["udid"]].reason)
        self.assertIn("every member of which is a candidate", items[template["udid"]].reason)
        self.assertEqual(items[template["udid"]].command[-1], template["udid"])
        # Templates come last, so --delete reaches the members first.
        order = [item.path.split(" ")[0] for item in found]
        self.assertGreater(order.index(template["udid"]), order.index(left["udid"]))
        # A kind with a member in use keeps its template, and the loosened limit stops at an hour: a pool's
        # simulators can always be remade, unlike a runtime, which keeps a day.
        self.assertEqual(items[held["udid"]].status, disk.KEPT)
        recent = of("Project Mini 1", "mini", 0.5)
        host.simulators["devices"]["com.apple.CoreSimulator.SimRuntime.iOS-27-0"].append(recent)
        host.cutoff = 0
        items = {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["simulator"])}
        self.assertEqual(items[today["udid"]].status, disk.CANDIDATE, items[today["udid"]].reason)
        self.assertEqual(items[today["udid"]].command[-4:], ["prune", "--kind-idle-hours", "1.00", today["udid"]])
        self.assertEqual(items[recent["udid"]].status, disk.KEPT, items[recent["udid"]].reason)
        self.assertEqual(apple_disk.KIND_IDLE_FLOOR, disk.IDLE_FLOOR)
        host.critical = True
        items = {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["simulator"])}
        self.assertEqual(items[recent["udid"]].command[-3:], ["--kind-idle-hours", "0.00", recent["udid"]])
        self.assertEqual(items[held["udid"]].status, disk.KEPT)

    def test_a_whole_kind_goes_before_a_lone_member_whose_template_stays(self):
        stamp = lambda hours: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - hours * 3600))
        of = lambda name, kind, hours: device(name, used=stamp(hours), deviceTypeIdentifier=kind)
        whole, whole_template = of("Project Duo 1", "duo", 10), of("Project Duo template (iOS-27-0)", "duo", 10)
        lone, lone_template = of("Project Max 1", "max", 40), of("Project Max template (iOS-27-0)", "max", 40)
        other, busy = of("Project Max 2", "max", 40), of("Project Max 3", "max", 40)
        busy["state"] = "Booted"
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0":
                               [lone, whole_template, lone_template, whole, other, busy]}}
        host = self.host(simulators=listing, pools=frozenset({"Project"}))
        host.cutoff = 0
        found = disk.inventory(host, disk.Sizes(measure=False), ["simulator"])
        items = {item.path.split(" ")[0]: item for item in found}
        for device_ in (whole, whole_template, lone, other, lone_template): self.assertIn(device_["udid"], items)
        self.assertEqual(items[whole["udid"]].status, disk.CANDIDATE)
        self.assertEqual(items[whole_template["udid"]].status, disk.CANDIDATE)
        self.assertEqual(items[other["udid"]].status, disk.CANDIDATE)  # idle past the floor, though a sibling is booted
        self.assertEqual(items[lone_template["udid"]].status, disk.KEPT)
        self.assertEqual((items[whole["udid"]].rank, items[whole_template["udid"]].rank), (0, 0))
        self.assertEqual(items[other["udid"]].rank, apple_disk.LONE_MEMBER_RANK)
        self.assertEqual(items[whole["udid"]].group, items[whole_template["udid"]].group)
        order = [item.path.split(" ")[0] for item in disk.deletion_order(found)]
        # The whole kind, though idle for less, before the older lone member; its template after its member.
        self.assertEqual(order.index(whole["udid"]) < order.index(whole_template["udid"]) < order.index(other["udid"]), True)
        self.assertEqual(apple_disk.RUNTIME_IDLE_FLOOR, 86400.0)

    def test_the_pools_are_those_the_main_checkouts_name(self):
        (self.main / "queuekeeper.json").write_text(json.dumps({"simulatorPool": "Project"}))
        (self.development / "Unconfigured").mkdir()
        self.assertEqual(apple_disk.pools(self.development), frozenset({"Project"}))
        # A main checkout that lags origin/main still names the pool origin/main names.
        lagging = self.development / "Lagging"
        lagging.mkdir()
        git(lagging, "init", "-q", "-b", "main")
        commit(lagging, "queuekeeper.json", json.dumps({"simulatorPool": "Lagging"}))
        git(lagging, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(lagging, "rm", "-q", "queuekeeper.json")
        git(lagging, "commit", "-q", "-m", "older")
        self.assertEqual(apple_disk.pools(self.development), frozenset({"Project", "Lagging"}))

    def test_the_pools_include_those_the_hold_log_names(self):
        # A pool whose project has no checkout here, as FileHandoffLib's, is still pruned by its rules.
        logs = self.root / "slots"
        logs.mkdir()
        (logs / "simulator-holds.jsonl").write_text(json.dumps({"event": "take", "pool": "Gone"}) + "\nnot json\n"
                                                    + json.dumps({"event": "take", "pool": ""}) + "\n")
        (logs / "simulator-holds.1.jsonl").write_text(json.dumps({"event": "release", "pool": "Older"}) + "\n")
        self.assertEqual(apple_disk.logged_pools(logs), frozenset({"Gone", "Older"}))
        # Negative control: no log names nothing.
        self.assertEqual(apple_disk.logged_pools(self.root / "empty"), frozenset())

    def test_booted_recent_reserved_or_referenced_disposable_devices_are_kept(self):
        booted = device(f"P-{uuid.uuid4()}", state="Booted")
        recent = device(f"P-{uuid.uuid4()}", used=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - 600)))
        by_udid = device(f"P-{uuid.uuid4()}")
        by_name = device(f"P-{uuid.uuid4()}")
        argument = device(f"P-{uuid.uuid4()}")
        record = json.dumps({"devices": {"a": {"device": by_udid["udid"].lower()}, "b": {"device": by_name["name"]}}})
        process = disk.Process(9, "xcodebuild", args=f"xcodebuild test -destination platform=iOS Simulator,id={argument['udid']}")
        items = self.simulators([booted, recent, by_udid, by_name, argument], records={"/record.json": record},
                                processes=[process])
        expected = {booted["udid"]: "Booted", recent["udid"]: "last used 10 min ago",
                    by_udid["udid"]: "device record /record.json", by_name["udid"]: "device record /record.json",
                    argument["udid"]: "arguments of PID 9"}
        for udid, reason in expected.items():
            self.assertEqual(items[udid].status, disk.KEPT, reason)
            self.assertIn(reason, items[udid].reason)

    def test_a_disposable_device_named_only_in_the_record_at_the_override_is_kept(self):
        reserved, unnamed = device(f"P-{uuid.uuid4()}"), device(f"P-{uuid.uuid4()}")
        record = self.root / "isolated-record.json"
        record.write_text(json.dumps({"devices": {"a": {"device": reserved["udid"]}}}))
        with patch.dict(os.environ, {"QUEUEKEEPER_DEVICE_RECORD": str(record)}):
            items = self.simulators([reserved, unnamed], records=apple_disk.device_records())
        self.assertEqual(items[reserved["udid"]].status, disk.KEPT)
        self.assertIn(f"named in the device record {record}", items[reserved["udid"]].reason)
        self.assertEqual(items[unnamed["udid"]].status, disk.CANDIDATE, items[unnamed["udid"]].reason)

    def test_device_records_follow_the_devices_module_and_keep_the_legacy_records(self):
        # A record moved by the devices module, as on a host without ~/Library, and a legacy one.
        moved, legacy = self.root / "moved/device-handoff.json", self.root / "old-device-handoff.json"
        moved.parent.mkdir()
        for path in [moved, legacy]: path.write_text("{}")
        environment = {key: value for key, value in os.environ.items() if key != "QUEUEKEEPER_DEVICE_RECORD"}
        with patch.dict(os.environ, environment, clear=True), patch.object(devices, "default_path", return_value=moved), \
             patch.object(reservations, "default_path", return_value=moved), \
             patch.object(devices, "LEGACY", str(self.root / "*device-handoff*.json")):
            records = apple_disk.device_records()
        self.assertEqual(set(records) & {str(moved), str(legacy)}, {str(moved), str(legacy)})

    def test_an_unreadable_device_record_keeps_every_disposable_device(self):
        disposable = device(f"P-{uuid.uuid4()}")
        items = self.simulators([disposable], records={"/record.json": None})
        self.assertEqual(items[disposable["udid"]].status, disk.KEPT)
        self.assertIn("could not be read", items[disposable["udid"]].reason)

    def test_a_runtime_no_device_uses_is_a_candidate_once_unused_for_14_days(self):
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": [device("iPhone 17")]}}
        runtime = lambda key, version, **values: {"identifier": key, "sizeBytes": 8,
            "runtimeIdentifier": f"com.apple.CoreSimulator.SimRuntime.iOS-{version}", **values}
        images = {"A": runtime("A", "27-0", lastUsedAt=stamp(40)), "B": runtime("B", "26-5"),
                  "C": runtime("C", "27-1", lastUsedAt=stamp(20)), "D": runtime("D", "27-2", lastUsedAt=stamp(3)),
                  "E": runtime("E", "27-3", deletable=False)}
        items = {item.path[0]: item for item in disk.inventory(self.host(simulators=listing, runtimes=images, now=LATER),
                                                                disk.Sizes(measure=False), ["runtime"])}
        self.assertEqual(items["A"].status, disk.KEPT)  # a device uses it, however long ago
        for key in "BC":
            self.assertEqual(items[key].status, disk.CANDIDATE, items[key].reason)
            self.assertEqual(items[key].command, ["xcrun", "simctl", "runtime", "delete", key])
        self.assertEqual(items["D"].status, disk.KEPT)
        self.assertIn("within 14 days", items["D"].reason)
        self.assertEqual(items["E"].status, disk.KEPT)

    def test_no_runtime_goes_while_a_plugin_that_may_pin_it_is_left_out(self):
        images = {"B": {"identifier": "B", "sizeBytes": 8, "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime.iOS-26-5"}}
        found = lambda: disk.inventory(self.host(simulators={"devices": {}}, runtimes=images, now=LATER),
                                       disk.Sizes(measure=False), ["runtime"])[0]
        self.assertEqual(found().status, disk.CANDIDATE)
        with patch.object(plugins, "LEFT_OUT", ["example_kit"]): item = found()
        self.assertEqual((item.status, item.command), (disk.KEPT, None))
        self.assertIn("example_kit, which may pin it", item.reason)

    def test_short_of_space_an_unused_runtime_goes_sooner_but_not_within_a_day(self):
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        listing = {"devices": {}}
        runtime = lambda key, version, days: {"identifier": key, "sizeBytes": 8, "lastUsedAt": stamp(days),
                                              "runtimeIdentifier": f"com.apple.CoreSimulator.SimRuntime.iOS-{version}"}
        images = {"A": runtime("A", "27-0", 3), "B": runtime("B", "27-1", 0.5)}
        host = self.host(simulators=listing, runtimes=images, now=LATER)
        host.cutoff = 0
        items = {item.path[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["runtime"])}
        self.assertEqual(items["A"].status, disk.CANDIDATE, items["A"].reason)
        self.assertIn("over 24 h ago or never", items["A"].reason)
        self.assertEqual(items["B"].status, disk.KEPT)
        self.assertIn("within 24 h", items["B"].reason)

    def test_a_superseded_runtime_build_is_a_candidate_unless_chosen_pinned_reserved_or_recent(self):
        # historical issue 188: devices of an identifier run on one build, so another build of it is idle.
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        ios = lambda version: f"com.apple.CoreSimulator.SimRuntime.iOS-{version}"
        listing = {"devices": {ios(version): [device("iPhone 17")] for version in ("27-0", "27-2", "27-3", "27-4")}}
        runtime = lambda key, version, build, **values: {"identifier": key, "sizeBytes": 8, "build": build,
                                                          "runtimeIdentifier": ios(version), **values}
        images = {"old": runtime("old", "27-2", "24B5000", lastUsedAt=stamp(30)),
                  "chosen": runtime("chosen", "27-2", "24B8117", lastUsedAt=stamp(40)),
                  "pinned": runtime("pinned", "27-2", "24B5110a", lastUsedAt=stamp(30)),
                  "beta": runtime("beta", "27-0", "24A5423a"),
                  "release": runtime("release", "27-0", "24A434", lastUsedAt=stamp(1)),
                  "recent": runtime("recent", "27-3", "24C10", lastUsedAt=stamp(6)),
                  "newer": runtime("newer", "27-3", "24C20", lastUsedAt=stamp(1)),
                  "reserved": runtime("reserved", "27-4", "24D10", lastUsedAt=stamp(30)),
                  "current": runtime("current", "27-4", "24D20", lastUsedAt=stamp(1)),
                  "only": runtime("only", "27-5", "24E10", lastUsedAt=stamp(30))}
        matches = {"iphoneos27.2": {"chosenRuntimeBuild": "24B8117", "sdkVersion": "27.2"}}
        pinned = {"24B5110a": "qualified for guarded VoiceOver activation", "24E10": "named by a test pin"}
        records = {"/record.json": json.dumps({"devices": {"x": {"runtimeBuild": "24D10"},
                   # A warmed template's census of installed builds names a build it does not run.
                   "y": {"template": {"runtimeBuild": "24A434", "installedBuilds": ["24A434", "24A5423a"]}}}})}
        def items(**values):
            host = self.host(simulators=listing, runtimes=images, matches=matches, pinned=pinned, records=records)
            for name, value in values.items(): setattr(host, name, value)
            return {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["runtime"])}
        found = items()
        for key in ("old", "beta"):
            self.assertEqual(found[key].status, disk.CANDIDATE, found[key].reason)
            self.assertEqual(found[key].command, ["xcrun", "simctl", "runtime", "delete", key])
        self.assertIn("superseded by 24B8117", found["old"].reason)
        self.assertIn("iphoneos27.2 SDK", found["old"].reason)
        self.assertIn("superseded by 24A434", found["beta"].reason)
        self.assertIn("CoreSimulator used last", found["beta"].reason)
        expected = {"chosen": "devices use it", "release": "devices use it", "newer": "devices use it",
                    "current": "devices use it", "pinned": "qualified for guarded VoiceOver activation",
                    "recent": "within 14 days", "reserved": "the device record /record.json names it",
                    "only": "named by a test pin"}
        for key, why in expected.items():
            self.assertEqual(found[key].status, disk.KEPT, key)
            self.assertIn(why, found[key].reason, key)
            self.assertIsNone(found[key].command, key)
        # Without the SDK's choice, two builds CoreSimulator used last at once leave the choice unknown.
        self.assertEqual(items(matches=None)["old"].status, disk.KEPT)
        self.assertIn("devices use it", items(matches=None)["old"].reason)
        # A record that cannot be read keeps every superseded build.
        self.assertIn("could not be read", items(records={"/record.json": None})["old"].reason)
        # When neither the SDK nor any use shows the choice, no build of the identifier is superseded.
        unused = {key: {**image, "lastUsedAt": None} for key, image in images.items()}
        self.assertEqual(items(runtimes=unused, matches=None)["beta"].status, disk.KEPT)


    def test_a_runtime_candidate_names_the_farm_macs_copy_and_stays_while_that_copy_would_come_back(self):
        # historical issue 188 and #123: `qk remote setup --runtimes` keeps each Mac's runtimes alike.
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        ios = lambda version: f"com.apple.CoreSimulator.SimRuntime.iOS-{version}"
        listing = {"devices": {ios("27-0"): [device("iPhone 17")]}}
        images = {"beta": {"identifier": "beta", "sizeBytes": 8, "build": "24A5423a", "runtimeIdentifier": ios("27-0")},
                  "release": {"identifier": "release", "sizeBytes": 8, "build": "24A434", "runtimeIdentifier": ios("27-0"),
                              "lastUsedAt": stamp(1)},
                  "unused": {"identifier": "unused", "sizeBytes": 8, "build": "24A100", "runtimeIdentifier": ios("26-0")}}
        def found(there, second="worker"):
            host = self.host(simulators=listing, runtimes=images, offload_host=second, remote_runtimes=there)
            return {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["runtime"])}
        copy = lambda build, users: {"build": build, "users": users}
        items = found({"images": [copy("24A434", ["A"])]})
        for key in ("beta", "unused"):
            self.assertEqual(items[key].status, disk.CANDIDATE, items[key].reason)
            self.assertIn("worker holds no copy, so removing it here also leaves the Macs alike", items[key].reason)
        items = found({"images": [copy("24A5423a", []), copy("24A100", [])]})
        for key in ("beta", "unused"):
            self.assertEqual(items[key].status, disk.CANDIDATE, items[key].reason)
            self.assertIn("worker holds a copy no simulator uses there", items[key].reason)
        # Each of the farm's Macs is weighed, by its name in the farm: a copy any of them counts as used keeps the build.
        def across(**readings):
            host = self.host(simulators=listing, runtimes=images, offload_host="worker",
                             offload_hosts=tuple(readings), remote_runtimes_by=readings)
            return {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["runtime"])}
        none, used = {"images": []}, {"images": [copy("24A5423a", ["A"])]}
        several = across(**{"worker": none, "rented": none})
        self.assertEqual(several["beta"].status, disk.CANDIDATE, several["beta"].reason)
        self.assertIn("worker holds no copy", several["beta"].reason)
        self.assertIn("rented holds no copy", several["beta"].reason)
        several = across(**{"worker": none, "rented": used})
        self.assertEqual(several["beta"].status, disk.KEPT)
        self.assertIn("rented holds a copy, which the 1 simulators on its identifier there count as used", several["beta"].reason)
        self.assertEqual(across(**{"worker": none, "rented": {"error": "asleep"}})["beta"].status, disk.KEPT)
        items = found({"images": [copy("24A5423a", ["A", "B"]), copy("24A100", None)]})
        self.assertEqual(items["beta"].status, disk.KEPT)
        self.assertIn("superseded by 24A434", items["beta"].reason)
        self.assertIn("the 2 simulators on its identifier there count as used, so `qk remote setup --runtimes` "
                      "would download it here again", items["beta"].reason)
        self.assertEqual(items["unused"].status, disk.KEPT)
        self.assertIn("could not be listed", items["unused"].reason)
        items = found({"error": "it did not answer in 180s"})
        for key in ("beta", "unused"):
            self.assertEqual(items[key].status, disk.KEPT)
            self.assertIsNone(items[key].command)
            self.assertIn("worker's runtimes could not be read (it did not answer in 180s)", items[key].reason)
        self.assertEqual(items["release"].status, disk.KEPT)  # the chosen build is untouched
        # Without another Mac the reason names none.
        items = found(None, second=None)
        self.assertEqual(items["beta"].status, disk.CANDIDATE)
        self.assertNotIn("worker", items["beta"].reason)

    def test_a_runtime_that_this_macs_settings_keep_stays_from_a_project_with_no_plugin(self):
        # vocaro/queuekeeper#729: a runtime is the whole Mac's, and only a project that listed the pinning plugin kept it.
        ios = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        images = {build: {"identifier": build, "sizeBytes": 8, "build": build, "runtimeIdentifier": f"{ios}-{build}"}
                  for build in ("24Z5110a", "24Z5111a", "24Z5112a")}
        answers = {"list": {"devices": {f"{ios}-24Z5112a": [device("Other iPhone 1")]}}, "runtime": images, "match": {}}
        deleted = []
        def run(command, **options):
            answer = ""
            if command[:4] == ["xcrun", "simctl", "runtime", "delete"]: deleted.append(command[4])
            elif command[:2] == ["xcrun", "simctl"]:
                answer = json.dumps(answers["match" if "match" in command else command[2]])
            return subprocess.CompletedProcess(command, 0, answer, "")
        def items():
            host = apple_disk.Host.current(0, self.development, run)
            host.home, host.now = self.home, LATER
            return disk.inventory(host, disk.Sizes(measure=False), ["runtime"])
        def delete(found):
            deleted.clear()
            said = []
            disk.delete(found, lambda category: items(), self.root / "ledger.jsonl", out=said.append, run=run, free=lambda: None)
            return "\n".join(said)
        def statuses(found): return {item.path.split(" ")[0]: item.status for item in found}
        settings = [Path(os.environ["HEAVY_SLOT_DIR"]) / "mac-settings.json",
                    Path(offload_host.pwd.getpwuid(os.getuid()).pw_dir) / offload_host.ADMISSION_STATE / "mac-settings.json"]
        for path in settings: self.addCleanup(path.unlink, missing_ok=True)
        with patch.object(apple_disk, "PINNED", []), patch.object(apple_disk, "device_records", return_value={}), \
                patch.object(apple_disk, "logged_pools", return_value=frozenset()), \
                patch.object(disk, "census", return_value=[]):
            before = items()
            self.assertEqual(statuses(before), {"24Z5110a": disk.CANDIDATE, "24Z5111a": disk.CANDIDATE, "24Z5112a": disk.KEPT})
            for path in settings:  # a slot directory of its own does not hide the account's settings
                path.parent.mkdir(parents=True, exist_ok=True)
                with self.subTest(path):
                    path.write_text(json.dumps({"keepRuntimes": {"24Z5110a": "Qualified for a test", "24Z5112a": "In use"}}))
                    found = items()
                    self.assertEqual(statuses(found),
                                     {"24Z5110a": disk.KEPT, "24Z5111a": disk.CANDIDATE, "24Z5112a": disk.KEPT})
                    why = {item.path.split(" ")[0]: item.reason for item in found}
                    self.assertIn("no device uses it, but this Mac's settings keep it: Qualified for a test", why["24Z5110a"])
                    self.assertIn("1 devices use it; this Mac's settings keep it: In use", why["24Z5112a"])
                    # A setting made after the inventory still holds the deletion back.
                    self.assertIn("skipped: no device uses it, but this Mac's settings keep it", delete(before))
                    self.assertEqual(deleted, ["24Z5111a"])
                    for text in ("{", "[]", '{"keepRuntimes": ["24Z5110a"]}', '{"keepRuntimes": {"iOS 27.2": "x"}}',
                                 '{"keepRuntimes": {"24Z5110a": ""}}'):
                        path.write_text(text)
                        found = items()
                        self.assertEqual(set(statuses(found).values()), {disk.KEPT}, text)
                        self.assertIn("which runtimes this Mac keeps is unknown, so every runtime stays: "
                                      f"{path}", found[0].reason + found[1].reason)
                        delete(before)
                        self.assertEqual(deleted, [], text)
                    path.unlink()
                    path.mkdir()  # there, and cannot be read
                    self.assertEqual(set(statuses(items()).values()), {disk.KEPT})
                    path.rmdir()
            # A plugin's pin still keeps its build.
            with patch.object(apple_disk, "PINNED", [lambda: {"24Z5111a": "named by a test pin"}]):
                self.assertEqual(statuses(items())["24Z5111a"], disk.KEPT)
            delete(before)
            self.assertEqual(deleted, ["24Z5110a", "24Z5111a"])

    def test_a_copy_that_another_macs_settings_keep_keeps_the_build_here(self):
        images = {"unused": {"identifier": "unused", "sizeBytes": 8, "build": "24A100", "runtimeIdentifier": "iOS-26-0"}}
        def found(image):
            host = self.host(simulators={"devices": {}}, runtimes=images, offload_host="worker",
                             remote_runtimes={"images": [{"build": "24A100", "users": [], **image}]})
            [item] = disk.inventory(host, disk.Sizes(measure=False), ["runtime"])
            return item
        self.assertEqual(found({"kept": None}).status, disk.CANDIDATE)
        item = found({"kept": "its settings keep it: Qualified"})
        self.assertEqual(item.status, disk.KEPT)
        self.assertIn("worker keeps its copy (its settings keep it: Qualified)", item.reason)

    def test_no_runtime_is_a_candidate_while_a_simulator_runs_or_is_reserved(self):
        # vocaro/queuekeeper#154: deleting two unused iOS 27.2 builds crashed the launch host every simulator
        # shares, under another project's gate on iOS 27.0.
        stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(LATER - days * 86400))
        ios = lambda version: f"com.apple.CoreSimulator.SimRuntime.iOS-{version}"
        images = {"beta": {"identifier": "beta", "sizeBytes": 8, "build": "24A5423a", "runtimeIdentifier": ios("27-0")},
                  "release": {"identifier": "release", "sizeBytes": 8, "build": "24A434", "runtimeIdentifier": ios("27-0"),
                              "lastUsedAt": stamp(1)},
                  "unused": {"identifier": "unused", "sizeBytes": 8, "build": "24B100", "runtimeIdentifier": ios("27-2")}}
        first, second = device("Other iPhone 1"), device("Other iPhone 2")
        def found(devices, **values):
            host = self.host(simulators={"devices": {ios("27-0"): devices}}, runtimes=images, **values)
            return {item.path.split(" ")[0]: item for item in disk.inventory(host, disk.Sizes(measure=False), ["runtime"])}
        def kept(items, why):
            for key in ("beta", "unused"):
                self.assertEqual(items[key].status, disk.KEPT, key)
                self.assertIsNone(items[key].command, key)
                self.assertIn(f"; but {why}, and deleting any runtime can crash the launch host every simulator "
                              "shares, so it waits until none is running or reserved", items[key].reason)
            self.assertIn("superseded by 24A434", items["beta"].reason)
            self.assertIn("no device uses it", items["unused"].reason)
        # The control: with every simulator shut down and released, both are candidates.
        released = json.dumps({"devices": {"Other iPhone 1": {"device": first["udid"], "state": "released"}}})
        items = found([first, second], records={"/record.json": released})
        for key in ("beta", "unused"):
            self.assertEqual(items[key].status, disk.CANDIDATE, items[key].reason)
        # A simulator running on another runtime keeps them, and one still booting or shutting down does too.
        kept(found([first, {**second, "state": "Booted"}]), "1 simulator is running (Other iPhone 2, Booted)")
        kept(found([{**first, "state": "Booting"}, {**second, "state": "Shutting Down"}]),
             "2 simulators are running (Other iPhone 1, Booting; Other iPhone 2, Shutting Down)")
        many = [device(f"Other iPhone {number}", state="Booted") for number in range(1, 6)]
        self.assertIn("5 simulators are running (Other iPhone 1, Booted; Other iPhone 2, Booted; Other iPhone 3, "
                      "Booted and 2 more)", found(many)["unused"].reason)
        # A reservation a run still holds on a shut-down simulator, by its name or its UDID, keeps them: the run
        # boots it next.
        for record in ({"Other iPhone 1": {"state": "reserved"}}, {"a lane": {"device": second["udid"].lower()}}):
            key = next(iter(record))
            kept(found([first, second], records={"/record.json": json.dumps({"devices": record})}),
                 f"a device record's reservation of the simulator {key} is held")
        # A reservation of anything but a listed simulator, such as a physical device, is not simulator work.
        physical = json.dumps({"devices": {"00008140-000A1B2C3D4E5F60": {"state": "reserved"}}})
        self.assertEqual(found([first, second], records={"/record.json": physical})["unused"].status, disk.CANDIDATE)
        # A runtime kept for its own reason says only that.
        self.assertNotIn("launch host", found([first, {**second, "state": "Booted"}])["release"].reason)

    def test_the_farm_macs_runtimes_are_read_as_eng_remote_reads_them(self):
        from queuekeeper import remote
        from queuekeeper_apple.simulators import runtimes as simulator_runtimes
        self.assertIsNone(apple_disk.runtimes_there(None))
        with patch.object(remote, "developer_directory", return_value="/X.app"), \
                patch.object(simulator_runtimes, "runtime_images", return_value={"images": [{"build": "B", "users": []}]}) as read:
            self.assertEqual(apple_disk.runtimes_there("worker"), {"images": [{"build": "B", "users": []}]})
        read.assert_called_once_with("worker", "worker", "/X.app")
        with patch.object(remote, "developer_directory", return_value="/X.app"), \
                patch.object(simulator_runtimes, "runtime_images", side_effect=remote.Misconfigured("unreachable", "fix")):
            self.assertIn("error", apple_disk.runtimes_there("worker"))
        with patch.object(remote, "developer_directory", return_value="/X.app"), \
                patch.object(simulator_runtimes, "runtime_images", return_value={"images": None}):
            self.assertEqual(apple_disk.runtimes_there("worker"), {"error": "simctl did not list its runtime images"})


class CacheTests(Fixture):
    def derived(self, name, workspace=None):
        directory = self.home / "Library/Developer/Xcode/DerivedData" / name
        (directory / "Build").mkdir(parents=True)
        if workspace:
            with open(directory / "info.plist", "wb") as handle: plistlib.dump({"WorkspacePath": str(workspace)}, handle)
        return directory

    def test_derived_data_is_a_candidate_only_when_its_workspace_is_gone_and_nothing_uses_it(self):
        present = self.derived("Present-" + "a" * 28, self.main)
        gone = self.derived("Gone-" + "b" * 28, self.main / ".claude/worktrees/removed/Project.xcodeproj")
        used = self.derived("Used-" + "c" * 28, self.main / ".claude/worktrees/removed/Other.xcodeproj")
        unknown = self.derived("Unknown-" + "d" * 28)
        shared = self.derived("ModuleCache.noindex")
        explicit = self.derived("SDKExplicitPrecompiledModules")
        session = self.derived("Session-" + "e" * 28, self.root / "tmp/claude-501/session/App.xcodeproj")
        process = disk.Process(5, "XCBBuildService", paths=(str(used / "Build/Products/x.o"),))
        items = self.items(self.host([process], temp_roots=[(self.root / "tmp", 6)]), ["derived-data"])
        self.assertEqual(items[str(session)].status, disk.CANDIDATE)
        self.assertEqual(items[str(gone)].status, disk.CANDIDATE)
        self.assertEqual(items[str(gone)].command, ["rm", "-rf", "--", str(gone)])
        self.assertEqual(items[str(present)].status, disk.KEPT)
        self.assertEqual(items[str(used)].status, disk.KEPT)
        self.assertEqual(items[str(unknown)].status, disk.OWNER)
        self.assertIn("holds Build", items[str(unknown)].reason)
        self.assertEqual(items[str(shared)].status, disk.KEPT)
        self.assertEqual(items[str(explicit)].status, disk.KEPT)

    def test_derived_data_recording_no_workspace_is_a_candidate_only_without_build_products(self):
        root = self.home / "Library/Developer/Xcode/DerivedData"
        def tree(name, *folders):
            directory = root / (name + "-" + "f" * 28)
            for folder in folders: (directory / folder).mkdir(parents=True)
            return directory
        resolved = tree("Resolved", "Logs", "SourcePackages", "TestResults")
        logs = tree("Logs", "Logs")
        built = tree("Built", "Logs", "SourcePackages", "Build")
        # What a test-without-building with no -derivedDataPath leaves: a test run's coverage data, no products.
        coverage = tree("Coverage", "Logs", "TestResults", "Build/ProfileData/F49BFB5B")
        (coverage / "Build/ProfileData/F49BFB5B/Coverage.profdata").write_bytes(b"profile")
        products = tree("Products", "Logs", "TestResults", "Build/ProfileData", "Build/Products")
        # What a build that stopped before its products leaves: the build system's planning cache, nothing to run.
        planned = tree("Planned", "Logs", "SourcePackages", "Build/Intermediates.noindex/XCBuildData/PIFCache")
        stopped = tree("Stopped", "Logs", "Build/Intermediates.noindex", "Build/ProfileData")
        unknown = tree("Unknown", "Logs", "Build/Intermediates.noindex", "Build/Other")
        indexed = tree("Indexed", "Logs", "Index.noindex")
        used = tree("Used", "Logs", "SourcePackages")
        recent = tree("Recent", "Logs", "SourcePackages")
        os.utime(recent / "Logs", (LATER - 3600, LATER - 3600))
        process = disk.Process(6, "xcodebuild", cwd=str(used / "SourcePackages/checkouts/Package"))
        items = self.items(self.host([process]), ["derived-data"])
        for candidate in (resolved, logs, coverage, planned, stopped):
            self.assertEqual(items[str(candidate)].status, disk.CANDIDATE, items[str(candidate)].reason)
            self.assertEqual(items[str(candidate)].command, ["rm", "-rf", "--", str(candidate)])
        self.assertIn("records no workspace; holds only Logs, SourcePackages, TestResults, no build products",
                      items[str(resolved)].reason)
        # A folder with build products, or anything else this rule does not know, stays the owner's decision.
        self.assertIn("records no workspace; holds only Build, Logs, TestResults, Build holding only coverage data",
                      items[str(coverage)].reason)
        self.assertIn("records no workspace; holds only Build, Logs, SourcePackages, Build holding only "
                      "Intermediates.noindex, no products", items[str(planned)].reason)
        self.assertIn("Build holding only Intermediates.noindex and ProfileData, no products", items[str(stopped)].reason)
        for owner in (built, indexed, products, unknown):
            self.assertEqual(items[str(owner)].status, disk.OWNER, items[str(owner)].reason)
            self.assertIn("records no workspace; holds", items[str(owner)].reason)
        self.assertEqual(items[str(used)].status, disk.KEPT)
        self.assertIn("in use: PID 6 (xcodebuild)", items[str(used)].reason)
        self.assertEqual(items[str(recent)].status, disk.KEPT)
        self.assertIn("but changed 60 min ago", items[str(recent)].reason)

    def test_derived_data_of_a_workspace_outside_the_projects_is_not_listed(self):
        mine = self.derived("Mine-" + "a" * 28, self.root / "Desktop/Personal.xcodeproj")
        gone = self.derived("Gone-" + "b" * 28, self.root / "removed/Personal.xcodeproj")
        project = self.derived("Project-" + "c" * 28, self.development / "Removed/Project.xcodeproj")
        items = self.items(self.host(temp_roots=[(self.root / "tmp", 6)]), ["derived-data"])
        self.assertNotIn(str(mine), items)
        self.assertNotIn(str(gone), items)
        self.assertEqual(items[str(project)].status, disk.CANDIDATE)

    def test_only_project_worktrees_and_app_source_folders_extend_the_inventory(self):
        (self.main / "queuekeeper.json").write_text("{}")
        codex = self.home / ".codex/worktrees"
        app = self.home / "Library/Application Support/queuekeeper/apps"
        gone = [codex / "share-sheet-108/Project/App.xcodeproj",
                codex / "4b93/Project/.build/verify-119/Project/App.xcworkspace",
                app / "Project/source/App.xcodeproj", codex / "0eaf/Project/Package.swift"]
        paths = [self.derived(f"Cache{i}-" + "abcd"[i] * 28, path) for i, path in enumerate(gone)]
        unknown = self.development / "Other"
        unknown.mkdir()
        (unknown / ".git").mkdir()
        outside = [codex / "aaaa/Other/App.xcodeproj", codex / "aaaa/Other/Project/App.xcodeproj",
                   app / "Other/source/App.xcodeproj", app / "Project/kept/App.xcodeproj",
                   codex / "abc/Project/random.txt", codex / "Project/App.xcodeproj", self.home / "Documents/App.xcodeproj",
                   codex / "aaaa/Other/../Project/App.xcodeproj", self.main / "../../../Documents/App.xcodeproj"]
        for i, path in enumerate(outside): self.derived(f"Other{i}-" + "b" * 28, path)
        items = self.items(self.host(), ["derived-data"])
        self.assertEqual(set(items), set(map(str, paths)))
        for path in paths:
            self.assertEqual(items[str(path)].status, disk.CANDIDATE)
            self.assertEqual(items[str(path)].command, ["rm", "-rf", "--", str(path)])
        gone[0].mkdir(parents=True)
        os.utime(paths[1] / "Build", (LATER - 60, LATER - 60))
        use = disk.Process(42, "xcodebuild", args=f"-derivedDataPath {paths[2]}")
        items = self.items(self.host([use]), ["derived-data"])
        for path in paths[:3]: self.assertEqual(items[str(path)].status, disk.KEPT)
        self.assertEqual(items[str(paths[3])].status, disk.CANDIDATE)

    def test_links_and_ambiguous_metadata_never_prove_absence(self):
        (self.main / "queuekeeper.json").write_text("{}")
        session = self.home / ".codex/worktrees/abcd"
        session.mkdir(parents=True)
        (session / "Project").symlink_to(self.home / "unrelated")
        linked = self.derived("Linked-" + "a" * 28, session / "Project/App.xcodeproj")
        other = self.derived("Other-" + "a" * 28)
        (other / "info.plist").symlink_to(linked / "info.plist")
        malformed = self.derived("Bad-" + "b" * 28)
        (malformed / "info.plist").write_bytes(plistlib.dumps({"WorkspacePath": ["/"]}))
        unknown = self.derived("Unknown-" + "c" * 28, self.main / "unknown/App.xcodeproj")
        original = Path.lstat
        def check(path):
            if path == self.main / "unknown": raise PermissionError()
            if "unrelated" in path.parts or path.parent == session / "Project": self.fail("followed a link")
            return original(path)
        with patch.object(Path, "lstat", check):
            items = self.items(self.host(), ["derived-data"])
        for path in (linked, other, unknown): self.assertEqual(items[str(path)].status, disk.KEPT)
        self.assertNotIn(str(malformed), items)

    def test_only_clean_dependencies_at_the_recorded_revision_can_be_discarded(self):
        cache = self.derived("Gone-" + "z" * 28, self.main / "gone/App.xcodeproj")
        packages = cache / "SourcePackages"
        checkout = packages / "checkouts/Module"
        checkout.parent.mkdir(parents=True)
        git(self.main, "clone", "-q", str(self.main), str(checkout))
        revision = git(checkout, "rev-parse", "HEAD")
        git(checkout, "checkout", "--detach", revision)
        dependency = {"subpath": checkout.name, "state": {"name": "sourceControlCheckout",
                                                        "checkoutState": {"revision": revision}}}
        record = packages / "workspace-state.json"
        record.write_text(json.dumps({"object": {"dependencies": [dependency]}}))
        def status():
            return self.items(self.host(), ["derived-data"])[str(cache)].status
        self.assertEqual(status(), disk.CANDIDATE)
        (checkout / "README").write_text("changed")
        self.assertEqual(status(), disk.KEPT)
        git(checkout, "update-index", "--assume-unchanged", "README")
        self.assertEqual(status(), disk.KEPT)
        git(checkout, "update-index", "--no-assume-unchanged", "README")
        git(checkout, "restore", "README")
        (checkout / "new").write_text("work")
        self.assertEqual(status(), disk.KEPT)
        git(checkout, "add", "new")
        self.assertEqual(status(), disk.KEPT)
        git(checkout, "commit", "-qm", "local")
        self.assertEqual(status(), disk.KEPT)
        git(checkout, "checkout", "--detach", revision)
        (checkout / ".git/objects/info/alternates").write_text("/outside/objects")
        self.assertEqual(status(), disk.KEPT)
        (checkout / ".git/objects/info/alternates").unlink()
        record.unlink()
        self.assertEqual(status(), disk.KEPT)
        stray = self.derived("Stray-" + "k" * 28, self.main / "gone/B.xcodeproj")
        (stray / "Build/local/.git").mkdir(parents=True)
        self.assertEqual(self.items(self.host(), ["derived-data"])[str(stray)].status, disk.KEPT)

    def test_each_deletion_rechecks_the_workspace_and_identity_even_after_an_earlier_removal(self):
        missing = self.main / "missing"
        folders = [self.derived(name + "-" + "a" * 28, missing / name) for name in ("A", "B", "C")]
        def fresh(category):
            return list(self.items(self.host(), [category]).values())
        def remove(command, **kwargs):
            self.assertEqual(command[-1], str(folders[0]))
            (missing / "B").mkdir(parents=True)
            folders[2].rename(self.root / "old")
            self.derived(folders[2].name, missing / "C")
            return subprocess.CompletedProcess(command, 0, "", "")
        ledger = self.root / "ledger"
        removed = disk.delete(fresh("derived-data"), fresh, ledger, run=remove, out=lambda text: None)
        self.assertEqual(removed, 1)
        reasons = [json.loads(line)["outcome"] for line in ledger.read_text().splitlines()]
        self.assertIn("exists", reasons[1])
        self.assertIn("changed since", reasons[2])

    def test_scoped_inventory_checks_only_matching_pids_and_keeps_on_failure(self):
        folder = self.derived("With Spaces-" + "a" * 28, self.main / "missing")
        def candidates(args=1, opened=None, warning=""):
            def run(command, **kwargs):
                if command[0] == "pgrep":
                    self.assertEqual(command[-1], "a" * 28)
                    return subprocess.CompletedProcess(command, args, "", "")
                self.assertEqual(command, ["lsof", "-nP", "-t", "+w", "+D", str(folder)])
                return subprocess.CompletedProcess(command, 1, str(os.getpid()) if opened is None else opened, warning)
            return self.items(self.host(scoped=True, run=run), ["derived-data"])[str(folder)].status
        self.assertEqual(candidates(), disk.CANDIDATE)
        self.assertEqual(candidates(args=0), disk.KEPT)
        self.assertEqual(candidates(args=2), disk.KEPT)
        self.assertEqual(candidates(opened=""), disk.KEPT)
        self.assertEqual(candidates(opened=f"{os.getpid()}\n1234"), disk.KEPT)
        self.assertEqual(candidates(warning="unreadable"), disk.KEPT)

    def test_only_derived_data_stays_scoped_under_pressure_and_at_removal(self):
        folder = self.derived("Cache-" + "e" * 28, self.main / "missing")
        os.utime(folder, (LATER - 7200, LATER - 7200))
        ledger = self.root / "ledger"
        with patch.object(apple_disk.Host, "local", side_effect=lambda *args: self.host()), \
                patch.object(disk, "census", side_effect=AssertionError), \
                patch.object(disk, "prime_items", side_effect=AssertionError), \
                patch.object(disk, "volume_usage", return_value=(200, 199, 1)), \
                patch.object(disk, "ledger_path", return_value=ledger), \
                patch.object(apple_disk.derived_checks, "busy", side_effect=[None, "in use"]) as busy, \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--project", str(self.main), "disk", "--only", "derived-data",
                                       "--low-free-gb", "50", "--delete"]), 0)
        self.assertEqual(busy.call_count, 2)
        self.assertTrue(folder.exists())
        self.assertEqual(json.loads(ledger.read_text())["outcome"], "skipped: in use")


class BinaryDownloads(Fixture):
    def setUp(self):
        super().setUp()
        self.cache = self.home / "Library/Caches/org.swift.swiftpm"
        self.root = self.cache / "artifacts"
        self.root.mkdir(parents=True)
        self.download = self.root / "https___github_com_owner_release_xcframework_zip"
        with zipfile.ZipFile(self.download, "w") as archive:
            archive.writestr("Example.xcframework/Info.plist", "test")

    def test_downloads_are_individual_idle_archives_only(self):
        (self.cache / "manifests").mkdir()
        (self.cache / "manifests/manifest.db").touch()
        (self.root / "unrelated.zip").touch()
        (self.root / "https___other_com_package_zip").symlink_to(self.download)
        invalid = self.root / "https___other_com_unfinished_zip"
        invalid.write_text("not a zip")
        hard = self.root / "https___other_com_hard_zip"
        hard.hardlink_to(invalid)
        items = self.items(self.host(), ["swiftpm-artifacts"])
        self.assertEqual(set(items), {str(self.download), str(invalid), str(hard)})
        self.assertEqual(items[str(hard)].status, disk.KEPT)
        hard.unlink()
        self.assertEqual(self.items(self.host(), ["swiftpm-artifacts"])[str(invalid)].status, disk.KEPT)
        self.assertEqual(items[str(self.download)].command, ["rm", "--", str(self.download)])
        self.assertEqual(items[str(self.download)].status, disk.CANDIDATE)
        use = disk.Process(5, "swift", paths=(str(self.download),))
        self.assertEqual(self.items(self.host([use]), ["swiftpm-artifacts"])[str(self.download)].status, disk.KEPT)
        os.utime(self.download, (LATER - 3600, LATER - 3600))
        self.assertEqual(self.items(self.host(), ["swiftpm-artifacts"])[str(self.download)].status, disk.KEPT)
        self.root.rename(self.cache / "elsewhere")
        self.root.symlink_to(self.cache / "elsewhere")
        self.assertEqual(self.items(self.host(), ["swiftpm-artifacts"]), {})

    def test_scoped_use_and_replacement_are_rechecked_before_removing_a_file(self):
        def run(command, **options):
            if command[0] == "pgrep":
                self.assertEqual(command[-1], self.download.name)
                return subprocess.CompletedProcess(command, 1, "", "")
            self.assertEqual(command, ["lsof", "-nP", "-t", "+w", str(self.download)])
            return subprocess.CompletedProcess(command, 0, str(os.getpid()), "")
        def collect(category="swiftpm-artifacts"):
            return list(self.items(self.host(scoped=True, run=run), [category]).values())
        ledger = self.root.parent / "ledger"
        rows = collect()
        old = self.root / "old"
        self.download.rename(old)
        shutil.copy2(old, self.download)
        self.assertEqual(disk.delete(rows, collect, ledger), 0)
        self.assertTrue(self.download.exists())
        self.assertEqual(disk.delete(collect(), collect, ledger), 1)
        self.assertTrue(old.exists())
        self.assertFalse(self.download.exists())


class DeviceSupportTests(Fixture):
    # vocaro/queuekeeper#292: 20 GiB of device symbols that neither inventory listed, one folder a beta build of a
    # device that also had the release build.
    def symbols(self, name, platform="iOS DeviceSupport"):
        directory = self.home / "Library/Developer/Xcode" / platform / name
        (directory / "Symbols").mkdir(parents=True)
        return directory

    def test_a_beta_or_superseded_build_is_a_candidate_and_the_newest_release_the_owner_s(self):
        beta = self.symbols("iPhone17,1 27.2 (24B5110a)")
        released = self.symbols("iPhone17,1 27.2 (24B119)")
        older = self.symbols("iPhone17,1 27.1 (24A335)")
        other = self.symbols("iPhone16,2 27.1 (24A335)")
        watch = self.symbols("Watch7,1 11.1 (22R335)", "watchOS DeviceSupport")
        unnamed = self.symbols("16.4 (20E247)")
        unnamed_later = self.symbols("16.4.1 (20E252)")
        odd = self.symbols("Copied by hand")
        items = self.items(self.host(), ["device-support"])
        for candidate in (beta, older, unnamed):
            self.assertEqual(items[str(candidate)].status, disk.CANDIDATE, items[str(candidate)].reason)
            self.assertEqual(items[str(candidate)].command, ["rm", "-rf", "--", str(candidate)])
        self.assertIn("on the beta build 24B5110a", items[str(beta)].reason)
        self.assertIn("superseded by the release build 24B119 (27.2)", items[str(older)].reason)
        self.assertIn("superseded by the release build 20E252 (16.4.1)", items[str(unnamed)].reason)
        # A model's newest release build, here or on another model or platform, is the owner's to judge.
        for owner in (released, other, watch, unnamed_later):
            self.assertEqual(items[str(owner)].status, disk.OWNER, items[str(owner)].reason)
            self.assertEqual(items[str(owner)].command, ["rm", "-rf", "--", str(owner)])
            self.assertIn("only the owner knows whether a device still runs it", items[str(owner)].reason)
        self.assertEqual((items[str(odd)].status, items[str(odd)].command), (disk.KEPT, None))

    def test_a_candidate_in_use_or_changed_lately_is_kept(self):
        self.symbols("iPhone17,1 27.2 (24B119)")
        used = self.symbols("iPhone17,1 27.2 (24B5110a)")
        recent = self.symbols("iPhone17,1 27.1 (24A335)")
        os.utime(recent, (LATER - 3600, LATER - 3600))
        process = disk.Process(9, "lldb", paths=(str(used / "Symbols/dyld"),))
        items = self.items(self.host([process]), ["device-support"])
        self.assertEqual(items[str(used)].status, disk.KEPT)
        self.assertIn("in use: PID 9 (lldb)", items[str(used)].reason)
        self.assertEqual(items[str(recent)].status, disk.KEPT)
        self.assertIn("but changed 60 min ago", items[str(recent)].reason)

    def test_each_platform_folder_is_measured_in_one_du_pass(self):
        self.symbols("iPhone17,1 27.2 (24B119)")
        self.symbols("Watch7,1 11.1 (22R335)", "watchOS DeviceSupport")
        roots = [root for root, depth in apple_disk.prime(self.host())]
        xcode = self.home / "Library/Developer/Xcode"
        self.assertIn(xcode / "iOS DeviceSupport", roots)
        self.assertIn(xcode / "watchOS DeviceSupport", roots)


class PythonBytecodeTests(Fixture):
    """vocaro/queuekeeper#388: `qk disk` cleans only what Queuekeeper creates, so of the system Python's bytecode
    cache it lists the folders of Queuekeeper's projects and its own checkout, and no other cache in
    ~/Library/Caches."""

    def setUp(self):
        super().setUp()
        (self.main / "queuekeeper.json").write_text("{}\n")
        self.toolkit = self.root / "toolkit"
        self.toolkit.mkdir()
        patcher = patch.object(apple_disk, "TOOLKIT_ROOT", self.toolkit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bytecode(self, checkout):
        directory = self.home / apple_disk.PYTHON_BYTECODE / Path(checkout).relative_to("/")
        (directory / "__pycache__").mkdir(parents=True)
        (directory / "__pycache__/module.cpython-39.pyc").write_bytes(b"")
        return directory

    def test_lists_queuekeeper_projects_and_its_own_checkout_and_nothing_else(self):
        project, toolkit = self.bytecode(self.main), self.bytecode(self.toolkit)
        other = self.development / "Other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        elsewhere = (self.bytecode(other), self.bytecode(self.root / "scripts"))
        for name in ("Homebrew", "com.microsoft.VSCode.ShipIt"):
            (self.home / "Library/Caches" / name / "data").mkdir(parents=True)
        items = self.items(self.host())
        for folder in (project, toolkit):
            self.assertEqual(items[str(folder)].status, disk.CANDIDATE, items[str(folder)].reason)
            self.assertEqual(items[str(folder)].command, ["rm", "-rf", "--", str(folder)])
            self.assertEqual(items[str(folder)].category, "python-bytecode")
        self.assertIn("bytecode for Project", items[str(project)].reason)
        listed = {path for path in items if "Library/Caches" in path}
        self.assertEqual(listed, {str(project), str(toolkit)})
        for folder in elsewhere: self.assertNotIn(str(folder), items)

    def test_a_folder_in_use_or_changed_lately_is_kept(self):
        project, toolkit = self.bytecode(self.main), self.bytecode(self.toolkit)
        os.utime(project / "__pycache__", (LATER - 600, LATER - 600))
        process = disk.Process(10, "python3", cwd=str(toolkit / "__pycache__"))
        items = self.items(self.host([process]), ["python-bytecode"])
        self.assertEqual((items[str(project)].status, items[str(project)].command), (disk.KEPT, None))
        self.assertEqual((items[str(toolkit)].status, items[str(toolkit)].command), (disk.KEPT, None))
        self.assertIn("in use: PID 10 (python3)", items[str(toolkit)].reason)

    def test_a_link_inside_the_cache_is_not_followed(self):
        target = self.root / "outside"
        (target / "Development/Project").mkdir(parents=True)
        cache = self.home / apple_disk.PYTHON_BYTECODE
        mirror = cache / self.home.relative_to("/")
        mirror.parent.mkdir(parents=True)
        mirror.symlink_to(target)
        self.assertEqual(self.items(self.host(), ["python-bytecode"]), {})

    def test_delete_removes_only_the_projects_bytecode(self):
        project = self.bytecode(self.main)
        other = self.bytecode(self.root / "scripts")
        ledger = self.root / "ledger.jsonl"
        collect = lambda category: disk.inventory(self.host(), disk.Sizes(measure=False), [category])
        with contextlib.redirect_stdout(StringIO()):
            removed = disk.delete(collect("python-bytecode"), collect, ledger)
        self.assertEqual(removed, 1)
        self.assertFalse(project.exists())
        self.assertTrue(other.exists())


class DeletionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.ledger = self.root / "ledger.jsonl"

    def test_simulator_deletion_names_the_exact_device(self):
        disposable, pool = device(f"P-{uuid.uuid4()}"), device("Project Duo 1")
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": [disposable, pool]}}
        collect = lambda categories=None: disk.inventory(self.host(simulators=listing), disk.Sizes(measure=False), categories)
        calls = []
        def run(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        with contextlib.redirect_stdout(StringIO()):
            disk.delete(collect(["simulator"]), lambda category: collect([category]), self.ledger, run=run)
        self.assertEqual(calls, [["xcrun", "simctl", "delete", disposable["udid"]]])

    def test_a_simulator_booted_after_the_inventory_keeps_the_runtimes_and_nothing_else(self):
        # vocaro/queuekeeper#154: the check before removal sees the simulator a gate booted meanwhile; the
        # other categories' candidates still go.
        disposable, pool = device(f"P-{uuid.uuid4()}"), device("Project Duo 1")
        listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": [disposable, pool]}}
        images = {"unused": {"identifier": "unused", "sizeBytes": 8, "build": "24B100",
                             "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-2"}}
        collect = lambda categories=None: disk.inventory(self.host(simulators=listing, runtimes=images),
                                                         disk.Sizes(measure=False), categories)
        before = collect(["simulator", "runtime"])
        self.assertEqual({item.category for item in before if item.status == disk.CANDIDATE}, {"simulator", "runtime"})
        pool["state"] = "Booted"
        calls = []
        def run(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        said = StringIO()
        with contextlib.redirect_stdout(said):
            disk.delete(before, lambda category: collect([category]), self.ledger, run=run)
        self.assertEqual(calls, [["xcrun", "simctl", "delete", disposable["udid"]]])
        skipped = [json.loads(line) for line in self.ledger.read_text().splitlines()][-1]
        self.assertEqual(skipped["category"], "runtime")
        self.assertIn("skipped: ", skipped["outcome"])
        self.assertIn("1 simulator is running (Project Duo 1, Booted), and deleting any runtime can crash the launch "
                      "host every simulator shares", skipped["outcome"])


if __name__ == "__main__":
    unittest.main()
