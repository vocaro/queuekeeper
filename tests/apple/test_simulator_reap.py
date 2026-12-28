"""`qk apple simulator-pool reap` (reap_host.reap_simulators) over fake ps, lsof and simctl listings of a Mac whose home
is a temporary directory, with its own device record, admission guard and log. No test runs simctl."""
import contextlib
from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, offload_host, remote, resources
from queuekeeper_mobile import devices
import host_isolation
from test_support import farm as farm_fixture
from test_support.devices import run_printed
from queuekeeper_apple.simulators import pool as simulator_pool, reap_host

UDID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
OTHER = "11111111-2222-4333-8444-555555555555"
NAME = "ExampleProject Duo 1"
# The pool's warmed template of the kind, on its own runtime, as simulators/pool.py names and lists one.
TEMPLATE = "ExampleProject Duo template (iOS-27-2)"
RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
# Every fake PID lies above macOS's highest, 99998, so that none is this test's own: the reap leaves out its own
# process and its ancestors, and the gate failed when the test ran as PID 7000.
LAUNCHD = 107000
HOLDER = 106000


def ago(seconds):
    return " ".join(time.strftime(offload_host.STARTED, time.localtime(time.time() - seconds)).split())


class Process:
    """What start_shutdown returns: a shutdown that ends at once with status, or never finishes."""

    def __init__(self, status=0, error="", hangs=False):
        self.returncode, self.error, self.hangs, self.killed = status, error, hangs, False

    def communicate(self, timeout=None):
        if self.hangs and not self.killed: raise subprocess.TimeoutExpired("simctl", timeout)
        return "", self.error

    def kill(self):
        self.killed = True


class ReapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.slots = base / "home", base / "slots"
        self.home.mkdir()
        self.slots.mkdir()
        self.record = base / "device-handoff.json"
        environment = patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": "/var/folders/zz/fake/T/",
                                              "HEAVY_SLOT_DIR": str(self.slots), "QUEUEKEEPER_GATE_LOCK_FILE": str(base / "gate"),
                                              "QUEUEKEEPER_DEVICE_RECORD": str(self.record)})
        environment.start()
        self.addCleanup(environment.stop)
        # Any path past these fakes fails rather than reaching this host's simulators.
        for owner, name in ((reap_host, "start_shutdown"), (offload_host, "listing")):
            guard = patch.object(owner, name, side_effect=AssertionError(f"{name} reached this host"))
            guard.start()
            self.addCleanup(guard.stop)
        self.guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        self.log = self.slots / offload_host.REAP_LOG
        self.uid = os.getuid()
        self.table, self.directories, self.names, self.runtimes = {}, {}, {UDID: NAME}, {}
        self.states, self.looks, self.between, self.stops, self.outcome = {}, 0, None, [], Process()
        self.simctl_fails, self.listed_self = False, True
        # Each process's environment, by PID, as `ps -E` appends it to its command line.
        self.environments = {os.getpid(): "PATH=/usr/bin:/bin"}
        self.simulator()

    def simulator(self, udid=UDID, pid=LAUNCHD, age=3 * 3600):
        devices_directory = self.home / offload_host.DEVICES
        self.process(pid, 1, f"launchd_sim {devices_directory}/{udid}/data/var/run/launchd_bootstrap.plist", age)
        self.process(pid + 1, pid, f"{devices_directory}/{udid}/data/Containers/Bundle/Application/X/Example.app/Example", age)

    def process(self, pid, parent, args, age=3 * 3600, start=None):
        # A fake that took this process's PID would hide it, and the reap would take the fake for its own.
        if pid == os.getpid(): self.fail(f"fake PID {pid} is this test's own")
        self.table[pid] = (parent, self.uid, start or ago(age), args)

    def listed(self, command):
        if command == list(offload_host.PS_ENVIRONMENTS):
            own = {os.getpid(): (1, self.uid, ago(60), "python3 -m unittest")} if self.listed_self else {}
            return "".join(f"{pid:>6} {parent:>6} {uid:>5} {start} {args} {self.environments.get(pid, '')}\n"
                           for pid, (parent, uid, start, args) in {**own, **self.table}.items())
        if command[0] == "ps":
            self.looks += 1
            if self.looks == 2 and self.between: self.between()
            # The reap's own process, which a real ps lists, unless a test leaves it out.
            own = {os.getpid(): (1, self.uid, ago(60), "python3 -m unittest")} if self.listed_self else {}
            return "".join(f"{pid:>6} {parent:>6} {uid:>5} {start} {args}\n"
                           for pid, (parent, uid, start, args) in {**own, **self.table}.items())
        if command[0] == "lsof":
            return f"p{os.getpid()}\nfcwd\nn{self.home}\n"
        if command[:3] == ["xcrun", "simctl", "list"]:
            if self.simctl_fails: return ""
            groups = {}
            for udid, name in self.names.items():
                groups.setdefault(self.runtimes.get(udid, "iOS"), []).append(
                    {"udid": udid, "name": name, "state": self.states.get(udid, "Booted"),
                     "dataPath": str(self.home / offload_host.DEVICES / udid / "data")})
            return json.dumps({"devices": groups})
        self.fail(f"an unexpected command: {command}")

    def begin(self, udid):
        self.stops.append(udid)
        if not self.outcome.returncode and not self.outcome.hangs: self.states[udid] = "Shutdown"
        return self.outcome

    def reap(self, **options):
        options.setdefault("scan", False)
        return reap_host.reap_simulators(remote.ROOT, ["ExampleProject"], listed=self.listed, begin=self.begin, **options)

    def reserve(self, key=NAME, **entry):
        self.record.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {key: {
            "revision": 1, "device": UDID, "ownerChatID": "session", "state": "reserved", "activeRun": False,
            "purpose": "tests", **entry}}}))

    def template(self):
        """setUp's simulator as the pool's warmed template instead of a member."""
        self.names[UDID], self.runtimes[UDID] = TEMPLATE, RUNTIME

    def assertKept(self, report, reason):
        self.assertEqual(self.stops, [], report)
        self.assertEqual(report["stopped"], [], report)
        self.assertRegex(" ".join(item["hold"] for item in report["kept"] + report["skipped"]), reason)
        self.assertFalse(self.log.exists(), "a simulator kept running is no stop to log")

    def assertStopped(self, report):
        self.assertIsNone(report["problem"], report)
        self.assertEqual(self.stops, [UDID], report)
        self.assertEqual([item["udid"] for item in report["stopped"]], [UDID])

    DUE = "2026-01-01T00:00:00+00:00"

    def held_entry(self, pid=HOLDER, start="Thu Jan  1 00:00:00 2026", due=DUE, **more):
        return {"holderProcess": {"pid": pid, "start": start}, "expectedReleaseBy": due, "revision": 7, **more}

    def assertNamed(self, report, key=NAME, hold=None):
        """The entry stays held, and is named with why and its recover command, which on another Mac runs
        there."""
        self.assertEqual([item["key"] for item in report["recoverable"]], [key], report)
        self.assertEqual(report["released"], [], report)
        if hold: self.assertRegex(report["recoverable"][0]["hold"], hold)
        command = (f"python3 {shlex.quote(str(remote.TOOLKIT_ROOT / 'bin/qk'))} "
                   f"--project {shlex.quote(str(remote.TOOLKIT_ROOT))} devices recover "
                   f"'{key}' --by SESSION --revision 7 --verified 'WHAT YOU CHECKED'")
        line = next(line for line in remote.reap_lines(remote.HERE, report) if "stays held" in line)
        self.assertIn("owner session", line)
        self.assertIn(f"due {self.DUE}", line)
        if hold: self.assertRegex(line, "reap did not release it: .*" + hold)
        self.assertIn(f"recovers it: {command}", line)
        there = next(line for line in remote.reap_lines("worker", report) if "stays held" in line)
        self.assertIn("recovers it: " + command.replace(" recover ", " recover --host worker "), there)
        return line, there

    def assertReleased(self, key=NAME, condition="held", pids=(HOLDER,)):
        """The entry released as `devices recover --by reap` records a recovery, at the next revision, and
        logged, with what reap checked."""
        entry = devices.Record(self.record).entry(key)
        self.assertEqual(devices.condition(entry), "released", entry)
        self.assertEqual((entry["revision"], entry["ownerChatID"], entry["lastOwnerChatID"], entry["state"]),
                         (8, None, "session", "released"))
        recovery = entry["recovery"]
        self.assertEqual((recovery["by"], recovery["condition"]), ("reap", condition))
        for pid in pids: self.assertIn(f"PID {pid}", recovery["verified"])
        self.assertIn(f"simctl showed {UDID} Shutdown", recovery["verified"])
        self.assertIn(f"expected release, {self.DUE}, had passed", recovery["verified"])
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        releases = [line for line in lines if line.get("key") == key]
        self.assertEqual([line["event"] for line in releases], ["releasing", "released"])
        self.assertEqual(releases[-1]["verified"], recovery["verified"])
        return entry

    def test_reap_releases_a_held_entry_whose_process_is_gone_and_whose_release_has_passed(self):
        # The regression test of historical issue 156: before it, reap stopped the simulator and left the
        # entry held for a session to recover by hand.
        self.reserve(**self.held_entry())
        report = self.reap()
        self.assertStopped(report)
        self.assertEqual(([item["key"] for item in report["released"]], report["recoverable"]), ([NAME], []))
        self.assertReleased()
        # A dispatch's reap says so too, and the next reservation of the member takes it as usual.
        said = "\n".join(remote.reap_lines("fake", report, listing=False))
        self.assertIn(f"on fake, released {NAME} ({UDID}), held for owner session: reap on this Mac found PID 106000",
                      said)
        self.assertNotIn("stays held", said)
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        devices.Record(self.record).reserve(NAME, owner="next", revision=8, purpose="tests", release_by=future,
                                            device=UDID)

    def test_a_reaped_take_is_logged_in_the_hold_log_and_a_runs_own_is_not(self):
        holds = self.slots / offload_host.HOLD_LOG
        self.reserve(**self.held_entry(takenFromPool="ExampleProject", reservedAt="2025-12-31T23:00:00+00:00"))
        self.reap()
        self.assertReleased()
        [line] = [json.loads(line) for line in holds.read_text().splitlines()]
        self.assertEqual({key: line[key] for key in ("event", "pool", "key", "udid", "owner", "reservedAt",
                                                     "expectedReleaseBefore", "expectedReleaseAfter")},
                         {"event": "reap", "pool": "ExampleProject", "key": NAME, "udid": UDID, "owner": "session",
                          "reservedAt": "2025-12-31T23:00:00+00:00", "expectedReleaseBefore": self.DUE,
                          "expectedReleaseAfter": None})
        self.assertEqual(line["ended"], "Released by reap: its release passed")
        self.assertGreater(line["heldSeconds"], 3600)
        # Negative control: an entry no take made, such as a run's own, is no session's hold to log.
        holds.unlink()
        self.log.unlink()
        self.stops.clear()
        self.states.pop(UDID)
        self.reserve(**self.held_entry())
        self.reap()
        self.assertReleased()
        self.assertFalse(holds.exists())

    def test_an_entry_that_records_no_process_is_released_once_its_release_has_passed(self):
        # ExampleProject members stayed held for weeks by takes that recorded no holder (owner's decision, 2026-11-27):
        # a pool simulator is remade at once if this is wrong.
        self.states[UDID] = "Shutdown"
        self.reserve(expectedReleaseBy=self.DUE, revision=7, takenFromPool="ExampleProject")
        report = self.reap()
        self.assertEqual(([item["key"] for item in report["released"]], report["recoverable"]), ([NAME], []), report)
        recovery = self.assertReleased(pids=())["recovery"]
        self.assertIn("it recorded no process", recovery["verified"])
        # A booted one is shut down first, in the same reap.
        self.log.unlink()
        self.states.pop(UDID)
        self.reserve(expectedReleaseBy=self.DUE, revision=7)
        self.assertStopped(self.reap())
        self.assertReleased(pids=())

    def test_an_entry_that_records_no_process_is_kept_until_its_release(self):
        # Negative control: until then its session holds it by its word, as a take's does.
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        self.reserve(expectedReleaseBy=future, revision=7)
        report = self.reap()
        self.assertKept(report, "is not due for release until")
        self.assertEqual(report["released"], [], report)
        self.assertEqual(devices.Record(self.record).entry(NAME)["state"], "reserved")

    def test_one_already_shut_down_is_released_without_a_stop(self):
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        report = self.reap()
        self.assertEqual((self.stops, report["problem"]), ([], None), report)
        self.assertReleased()
        self.assertIn(f"released {NAME}", "\n".join(remote.reap_lines("fake", report, listing=False)))

    def test_a_reaped_templates_dead_entry_is_released(self):
        self.template()
        self.reserve(TEMPLATE, **self.held_entry())
        report = self.reap()
        self.assertStopped(report)
        self.assertReleased(TEMPLATE)

    def test_a_reused_pid_with_another_start_is_a_process_that_has_gone(self):
        self.process(HOLDER, 1, "/usr/bin/other", start="Mon Feb  2 00:00:00 2026")
        self.reserve(**self.held_entry())
        self.reap()
        self.assertReleased()

    def test_an_orphaned_active_run_is_released_as_an_orphan(self):
        self.reserve(**self.held_entry(activeRun=True, hostProcessIdentifier=104242, hostProcessStart=ago(3600),
                                       ownedProcesses=[{"pid": 104243, "start": ago(3600)}]))
        self.reap()
        self.assertFalse(self.assertReleased(condition="orphan", pids=(HOLDER, 104242, 104243))["activeRun"])

    def test_a_dry_run_says_what_it_would_release_and_changes_nothing(self):
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        report = self.reap(dry_run=True)
        self.assertEqual([item["key"] for item in report["released"]], [NAME])
        self.assertIn(f"would release {NAME}", "\n".join(remote.reap_lines("fake", report)))
        self.assertEqual(self.record.read_bytes(), before)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.record.with_name(self.record.name + ".lock").exists())

    def test_a_live_holder_is_neither_named_nor_released(self):
        self.process(HOLDER, 1, "/usr/bin/holder", start="Thu Jan  1 00:00:00 2026")
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        report = self.reap()
        self.assertEqual((report["recoverable"], report["released"]), ([], []))
        self.assertNotIn("stays held", "\n".join(remote.reap_lines("fake", report)))
        self.assertEqual(self.record.read_bytes(), before)

    def test_what_may_still_be_held_is_neither_named_nor_released(self):
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        self.states[UDID] = "Shutdown"
        for name, entry in (("release not due", self.held_entry(due=future)),
                            ("no release", self.held_entry(due=None)),
                            ("unreadable release", self.held_entry(due="soon")),
                            ("no process, release not due", {"expectedReleaseBy": future, "revision": 7}),
                            ("no process, no release", {"revision": 7}),
                            ("no start for a running PID", self.held_entry(pid=LAUNCHD, start=None)),
                            ("a live owned process", self.held_entry(ownedProcesses=[
                                {"pid": LAUNCHD, "start": self.table[LAUNCHD][2]}])),
                            ("uncertain", self.held_entry(uncertain=True)),
                            ("restoration unverified", self.held_entry(state="restoration-unverified")),
                            ("released", self.held_entry(state="released", ownerChatID=None))):
            with self.subTest(name):
                self.reserve(**entry)
                before = self.record.read_bytes()
                for dry_run in (True, False):
                    report = self.reap(dry_run=dry_run)
                    # One not yet due is named in a listing, as a take's still held by its session.
                    named = [item for item in report["recoverable"] if not (name == "release not due" and
                             item.get("early") and "does not record that only its holder" in item["hold"])]
                    self.assertEqual((named, report["released"]), ([], []), report)
                self.assertEqual(self.record.read_bytes(), before)

    def test_what_reap_cannot_prove_dead_here_is_named_with_why_and_left(self):
        def unlisted(): self.names.pop(UDID)
        def renamed(): self.names[UDID] = "ExampleProject Duo 2"
        def outside(): self.names[UDID] = "Elsewhere Duo 1"
        def unlisting(): self.listed_self = False
        def booted():
            # A dead reservation's member goes however briefly it has run, so a process naming it keeps it booted.
            self.simulator(age=3600)
            self.process(105100, 1, f"xcrun simctl io {UDID.lower()} screenshot x.png")
            self.states[UDID] = "Booted"
        cases = [
            ("still booted, as a process names it", booted, {}, "simctl shows it Booted, not Shutdown"),
            ("not listed by simctl here", unlisted, {}, f"simctl here does not list {UDID}"),
            ("listed under another name", renamed, {}, "simctl lists .* as 'ExampleProject Duo 2'"),
            ("no pool's", outside, {"key": "Elsewhere Duo 1"}, "neither a member nor a warmed template"),
            ("its run went to another Mac", None, {"run": {"host": "worker", "startedAt": self.DUE}},
             "its run went to worker, whose processes this Mac cannot check"),
            ("a physical device", None, {"device": "00008110-0011223344556677"}, "records no simulator"),
            ("a listing without this reap", unlisting, {}, "does not show this reap's own process"),
        ]
        for name, arrange, more, hold in cases:
            with self.subTest(name):
                self.setUp()
                self.table.clear()
                self.process(105000, 1, "/usr/bin/other")
                self.states[UDID] = "Shutdown"
                if arrange: arrange()
                key = more.pop("key", NAME)
                self.reserve(key, **self.held_entry(**more))
                before = self.record.read_bytes()
                report = self.reap()
                self.assertNamed(report, key=key, hold=hold)
                self.assertEqual(self.record.read_bytes(), before)

    def deleted(self):
        """setUp's simulator deleted while held: simctl here lists only another device, CoreSimulator keeps no
        folder for it, and no process of it runs (vocaro/queuekeeper#195)."""
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.names.pop(UDID)
        self.names[OTHER], self.states[OTHER] = "Elsewhere Phone", "Shutdown"

    def assertReleasedAbsent(self, report, key=NAME):
        self.assertEqual(([item["key"] for item in report["released"]], report["recoverable"]), ([key], []), report)
        entry = devices.Record(self.record).entry(key)
        self.assertEqual((entry["revision"], entry["ownerChatID"], entry["lastOwnerChatID"], entry["state"]),
                         (8, None, "session", "released"))
        recovery = entry["recovery"]
        self.assertEqual((recovery["by"], recovery["condition"]), ("reap", "held"))
        self.assertEqual(recovery["qualified"], "its release passed, and its simulator no longer exists")
        self.assertIn(f"PID {HOLDER}", recovery["verified"])
        self.assertIn(f"expected release, {self.DUE}, had passed", recovery["verified"])
        self.assertIn(f"simctl listed 1 other devices but not {UDID}, and CoreSimulator kept no folder "
                      f"{self.home / offload_host.DEVICES / UDID}", recovery["verified"])
        releases = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([line["event"] for line in releases if line.get("key") == key], ["releasing", "released"])
        self.assertEqual(releases[-1]["verified"], recovery["verified"])
        self.assertIn(f"released {key} ({UDID})", "\n".join(remote.reap_lines("fake", report, listing=False)))

    def test_a_held_entry_whose_simulator_no_longer_exists_is_released(self):
        # vocaro/queuekeeper#195: ExampleApp iPhone 17 Pro 3 stayed held after its process went and its release
        # passed, because simctl no longer listed its simulator, and only a hand recovery released it.
        self.deleted()
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        dry = self.reap(dry_run=True)
        self.assertEqual([item["key"] for item in dry["released"]], [NAME], dry)
        self.assertEqual(self.record.read_bytes(), before)
        self.assertReleasedAbsent(self.reap())
        self.assertEqual(self.stops, [])

    def test_a_deleted_templates_entry_is_released(self):
        self.deleted()
        self.reserve(TEMPLATE, **self.held_entry())
        self.assertReleasedAbsent(self.reap(), key=TEMPLATE)

    def test_a_reused_pid_of_a_deleted_simulators_holder_is_a_process_that_has_gone(self):
        self.deleted()
        self.process(HOLDER, 1, "/usr/bin/other", start="Mon Feb  2 00:00:00 2026")
        self.reserve(**self.held_entry())
        self.assertReleasedAbsent(self.reap())

    def test_a_deleted_simulators_live_holder_keeps_its_entry(self):
        self.deleted()
        self.process(HOLDER, 1, "/usr/bin/holder", start="Thu Jan  1 00:00:00 2026")
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        report = self.reap()
        self.assertEqual((report["recoverable"], report["released"]), ([], []), report)
        self.assertEqual(self.record.read_bytes(), before)

    def test_an_unlisted_simulator_without_proof_that_it_is_gone_stays_held(self):
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        def folder(): (self.home / offload_host.DEVICES / UDID).mkdir(parents=True)
        def unreadable(): self.simctl_fails = True
        def garbled():
            self.listed = lambda command, listed=self.listed: (
                '{"devices": "none"}' if command[:3] == ["xcrun", "simctl", "list"] else listed(command))
        def nothing(): self.names.clear()
        def unlisting(): self.listed_self = False
        def held_too():
            self.record.write_text(json.dumps({**json.loads(self.record.read_text()), "devices": {
                **json.loads(self.record.read_text())["devices"],
                "another key": {"device": UDID, "ownerChatID": "other", "state": "reserved", "revision": 3}}}))
        cases = [
            ("its folder remains", folder, {}, f"simctl here does not list {UDID}, but its folder .* remains"),
            ("simctl's output cannot be read", unreadable, {}, "simctl did not list its devices"),
            ("simctl's output is no listing", garbled, {}, "simctl did not list its devices"),
            ("simctl lists no device", nothing, {}, "lists no device at all"),
            ("no pool's name", None, {"key": "Elsewhere Duo 1"}, "neither a member's nor a warmed template's"),
            ("its release not due", None, {"due": future, offload_host.ALONE: True},
             "its release is not due until"),
            ("a listing without this reap", unlisting, {}, "does not show this reap's own process"),
            ("another entry holds it", held_too, {}, "its device is also held as another key"),
            ("its run went to another Mac", None, {"run": {"host": "worker", "startedAt": self.DUE}},
             "its run went to worker"),
        ]
        for name, arrange, more, hold in cases:
            with self.subTest(name):
                self.setUp()
                # setUp leaves an instance's own listing, such as garbled's, in place.
                vars(self).pop("listed", None)
                self.deleted()
                key = more.pop("key", NAME)
                self.reserve(key, **self.held_entry(**more))
                if arrange: arrange()
                before = self.record.read_bytes()
                report = self.reap()
                self.assertEqual(report["released"], [], report)
                held = [item for item in report["recoverable"] if item["key"] == key]
                self.assertEqual(len(held), 1, report)
                self.assertRegex(held[0]["hold"], hold)
                self.assertEqual(self.record.read_bytes(), before)
                self.assertFalse(self.log.exists())

    def test_another_entry_holding_the_device_leaves_both(self):
        self.states[UDID] = "Shutdown"
        self.record.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {
            NAME: {"device": UDID, "ownerChatID": "session", "state": "reserved", "activeRun": False,
                   **self.held_entry()},
            "another key": {"device": UDID, "ownerChatID": "other", "state": "reserved", "revision": 3}}}))
        before = self.record.read_bytes()
        report = self.reap()
        self.assertNamed(report, hold="its device is also held as another key")
        self.assertEqual(self.record.read_bytes(), before)

    def test_simctl_that_cannot_list_releases_nothing(self):
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.simctl_fails = True
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        # The emitting checkout is outside the home convention, with whitespace in its path.
        toolkit = self.home / "a Queuekeeper checkout"
        toolkit.symlink_to(remote.TOOLKIT_ROOT, target_is_directory=True)
        with patch.object(remote, "TOOLKIT_ROOT", toolkit):
            named = self.assertNamed(self.reap(), hold="simctl did not list its devices")
        self.assertEqual(self.record.read_bytes(), before)
        # Each command runs as printed, where no import path names the plugins: on 2026-11-15 no Mac found the
        # module the line named, and four reservations had no recovery (vocaro/queuekeeper#167). Here, its --help
        # form; for another Mac, the command itself, which reaches that Mac's record through its login shell,
        # since the python3 a command given to ssh finds is too old, and is refused there for an entry it lacks.
        here, there = (printed.partition("recovers it: ")[2] for printed in named)
        ran = run_printed(f"{here} --help")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("usage: qk devices recover", ran.stdout)
        ran = run_printed(there)
        self.assertEqual(ran.returncode, 2, ran.stdout + ran.stderr)
        self.assertIn(f"devices: {NAME} is at revision 0, not 7; read it again. Nothing was changed", ran.stderr)
        # The same words handed to ssh, as the line gave them before, do not start there.
        ran = run_printed(f"ssh worker {shlex.quote(here)}")
        self.assertIn("older than qk needs", ran.stderr)
        self.assertNotIn("read it again", ran.stderr)

    def test_a_wheel_without_a_checkout_keeps_the_standard_recovery_launcher(self):
        with patch.object(remote, "TOOLKIT_ROOT", self.home):
            line = remote.reap_lines(remote.HERE, {"recoverable": [{"key": NAME, "revision": 7,
                                     "owner": "session", "pids": [HOLDER], "due": self.DUE}]})[0]
        command = line.partition("recovers it: ")[2]
        self.assertIn("python3 ~/Development/queuekeeper/bin/qk --project ~/Development/queuekeeper devices recover ", command)
        ran = run_printed(f"{command} --help")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("usage: qk devices recover", ran.stdout)

    def test_a_reap_with_a_problem_or_no_pool_releases_nothing(self):
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        self.guard.write_text("not a guard")
        self.assertNamed(self.reap(), hold="this reap met a problem")
        self.guard.unlink()
        report = reap_host.reap_simulators(remote.ROOT, [], listed=self.listed, begin=self.begin, scan=False)
        self.assertNamed(report, hold="no simulator pool was named or found")
        self.assertEqual(self.record.read_bytes(), before)

    def test_an_entry_that_changes_before_the_lock_is_left(self):
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        lock = offload_host.record_lock

        @contextlib.contextmanager
        def moved():
            # Another session's change lands between reap's read and its lock.
            record = json.loads(self.record.read_text())
            record["devices"][NAME]["revision"] = 8
            self.record.write_text(json.dumps(record))
            with lock(): yield

        with patch.object(offload_host, "record_lock", moved):
            report = self.reap()
        self.assertEqual(report["released"], [])
        self.assertEqual(report["recoverable"][0]["hold"], "its entry changed after reap read it")
        self.assertEqual(devices.Record(self.record).entry(NAME)["state"], "reserved")
        self.assertFalse(self.log.exists())

    def test_a_release_that_cannot_be_logged_releases_nothing(self):
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        before = self.record.read_bytes()
        self.log.mkdir()
        report = self.reap()
        self.assertIn("Error", report["problem"])
        self.assertEqual(self.record.read_bytes(), before)

    def test_a_doctor_names_every_dead_entry_reap_left(self):
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.reserve(**self.held_entry())
        report = self.reap()
        self.assertEqual(remote.reap_lines("fake", report, listing=False), [])
        self.assertIn("stays held", "\n".join(remote.reap_lines("fake", report, listing=False, held=True)))

    # Before its expected release (historical issue 156, the owner's decision of 2026-11-04 in chat).

    OWNER = "5f9a6753-0000-4000-8000-000000000001"

    def early_entry(self, **more):
        """A run's reservation, which only its holder held, not due for an hour, whose holder is gone."""
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        return self.held_entry(due=future, ownerChatID=self.OWNER, **{offload_host.ALONE: True, **more})

    def early(self, **more):
        """setUp's member shut down, with nothing else running, and its early entry reserved."""
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.states[UDID] = "Shutdown"
        self.reserve(**self.early_entry(**more))
        return self.record.read_bytes()

    def assertHeldEarly(self, report, hold, before):
        self.assertEqual(report["released"], [], report)
        self.assertEqual([item["key"] for item in report["recoverable"]], [NAME], report)
        self.assertTrue(report["recoverable"][0]["early"])
        self.assertRegex(report["recoverable"][0]["hold"], hold)
        self.assertEqual(self.record.read_bytes(), before)
        listed = "\n".join(remote.reap_lines(remote.HERE, report))
        self.assertIn("its release is due", listed)
        self.assertRegex(listed, "reap did not release it: .*" + hold)
        # Only a listing names one not yet due: before a dispatch and in doctor most are a take's, still held.
        self.assertNotIn("stays held", "\n".join(remote.reap_lines(remote.HERE, report, listing=False, held=True)))

    def test_a_dead_runs_reservation_is_released_before_its_release_when_nothing_accounts_for_its_owner(self):
        self.early()
        report = self.reap()
        self.assertEqual(([item["key"] for item in report["released"]], report["recoverable"], report["problem"]),
                         ([NAME], [], None), report)
        entry = devices.Record(self.record).entry(NAME)
        self.assertEqual((devices.condition(entry), entry["revision"], entry["lastOwnerChatID"]),
                         ("released", 8, self.OWNER))
        recovery = entry["recovery"]
        self.assertEqual((recovery["by"], recovery["qualified"]), ("reap", "early: nothing accounts for its owner"))
        self.assertIn("had not passed, but it recorded that only its holder held it", recovery["verified"])
        self.assertIn(f"no live admission or other process of the account names its owner {self.OWNER}",
                      recovery["verified"])
        self.assertIn(f"simctl showed {UDID} Shutdown", recovery["verified"])
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(line["event"], line["qualified"]) for line in lines],
                         [("releasing", "early: nothing accounts for its owner"),
                          ("released", "early: nothing accounts for its owner")])
        self.assertIn(f"released {NAME}", "\n".join(remote.reap_lines("fake", report, listing=False)))

    def test_one_whose_release_passed_says_so(self):
        self.table.clear()
        self.process(105000, 1, "/usr/bin/other")
        self.states[UDID] = "Shutdown"
        self.reserve(**self.held_entry())
        self.reap()
        self.assertEqual(self.assertReleased()["recovery"]["qualified"], "its release passed")
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["qualified"], "its release passed")

    def test_a_dry_run_says_it_would_release_one_early_and_changes_nothing(self):
        before = self.early()
        report = self.reap(dry_run=True)
        self.assertEqual([item["key"] for item in report["released"]], [NAME])
        self.assertIn(f"would release {NAME}", "\n".join(remote.reap_lines("fake", report)))
        self.assertEqual(self.record.read_bytes(), before)
        self.assertFalse(self.log.exists())

    def test_a_take_that_its_session_still_holds_is_never_released_early(self):
        # `qk apple simulator-pool take` records no ALONE: its session holds the member by its word between commands.
        before = self.early(**{offload_host.ALONE: None})
        self.assertHeldEarly(self.reap(), "does not record that only its holder held it", before)

    def test_a_live_admission_that_names_the_owner_keeps_it(self):
        before = self.early()
        self.process(106100, 100900, "python3 scripts/qk admit -- swift test")
        self.process(106101, 106100, "swift test")
        self.environments[106101] = f"PATH=/usr/bin CLAUDE_CODE_SESSION_ID={self.OWNER}"
        self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: {
            "pid": 106100, "start": self.table[106100][2], "label": "swift test"}}}))
        self.assertHeldEarly(self.reap(), "live admission PID 106100 accounts for its owner: PID 106101 names", before)

    def test_an_unended_admission_in_the_log_that_names_the_owner_keeps_it(self):
        before = self.early()
        self.process(106100, 100900, "python3 scripts/qk run gate", age=600)
        self.environments[106100] = f"QUEUEKEEPER_DEVICE_OWNER={self.OWNER}"
        (self.slots / "admissions.jsonl").write_text(json.dumps({
            "event": "admitted", "identity": "b" * 32, "pid": 106100,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}) + "\n")
        self.assertHeldEarly(self.reap(), "live admission PID 106100 accounts for its owner", before)

    def test_any_process_naming_the_owner_or_the_device_keeps_it(self):
        for name, arrange, hold in (
                ("its environment", lambda: self.environments.update({105000: f"CODEX_THREAD_ID={self.OWNER}"}),
                 f"PID 105000 names its owner {self.OWNER}"),
                ("its command line", lambda: self.process(105100, 1, f"tool --owner {self.OWNER}"),
                 f"PID 105100 names its owner"),
                ("this reap's own", lambda: self.environments.update({os.getpid(): f"PATH=/bin X={self.OWNER}"}),
                 "names its owner"),
                ("the device", lambda: self.process(105100, 1, f"xcrun simctl io {UDID.lower()} screenshot x.png"),
                 f"PID 105100 names its device {UDID}")):
            with self.subTest(name):
                self.setUp()
                before = self.early()
                arrange()
                self.assertHeldEarly(self.reap(), hold, before)

    def test_what_cannot_be_checked_keeps_it(self):
        def unreadable_log(): (self.slots / "admissions.jsonl").mkdir()
        def no_environments(): self.environments[os.getpid()] = ""
        def short_owner():
            entry = json.loads(self.record.read_text())
            entry["devices"][NAME]["ownerChatID"] = "session"
            self.record.write_text(json.dumps(entry))
        for name, arrange, hold in (
                ("an unreadable admission log", unreadable_log, "this reap met a problem"),
                ("a listing without environments", no_environments, "ps did not show this reap's own environment"),
                ("an owner too short to search for", short_owner, "too short to search processes for")):
            with self.subTest(name):
                self.setUp()
                self.early()
                arrange()
                before = self.record.read_bytes()
                self.assertHeldEarly(self.reap(), hold, before)

    def test_admissions_that_cannot_be_read_for_the_owner_keep_it(self):
        before = self.early()
        with patch.object(reap_host, "live_admissions", side_effect=offload_host.ReapProblem("the admission log broke")):
            report = self.reap()
        self.assertHeldEarly(report, "its owner could not be checked: the admission log broke", before)

    # Booted, before its expected release (the owner's decision, 2026-11-05, historical issue 156).

    def booted_early(self, age=3 * 3600, **more):
        """early's member booted again, its launchd_sim and app running for age seconds, by default 3 hours."""
        before = self.early(**more)
        self.simulator(age=age)
        self.states[UDID] = "Booted"
        return before

    def test_a_booted_member_of_a_dead_runs_reservation_is_shut_down_and_released_in_one_reap(self):
        self.booted_early()
        report = self.reap()
        self.assertStopped(report)
        self.assertIn("before its expected release", report["stopped"][0]["reason"])
        self.assertEqual(([item["key"] for item in report["released"]], report["recoverable"]), ([NAME], []), report)
        entry = devices.Record(self.record).entry(NAME)
        self.assertEqual((devices.condition(entry), entry["revision"]), ("released", 8))
        self.assertEqual(entry["recovery"]["qualified"], "early: nothing accounts for its owner")
        self.assertIn(f"simctl showed {UDID} Shutdown", entry["recovery"]["verified"])
        events = [json.loads(line)["event"] for line in self.log.read_text().splitlines()]
        self.assertEqual(events, ["stopping", "stopped", "releasing", "released"])
        said = "\n".join(remote.reap_lines(remote.HERE, report, listing=False))
        self.assertIn(f"stopped {NAME}", said)
        self.assertIn(f"released {NAME}", said)

    def test_a_dead_runs_member_booted_minutes_ago_goes_without_waiting_for_reap_after(self):
        """On 2026-12-10 a gate stopped for disk space left 6 members booted, the next gate booted 6 more, and reap
        kept all 12 until each had run 2 hours (REAP_AFTER), while swap grew by tens of GiB."""
        self.booted_early(age=300)
        report = self.reap()
        self.assertStopped(report)
        self.assertIn("has run 0.1 h", report["stopped"][0]["reason"])
        self.assertIn("before its expected release", report["stopped"][0]["reason"])
        self.assertEqual([item["key"] for item in report["released"]], [NAME], report)
        self.assertEqual(devices.condition(devices.Record(self.record).entry(NAME)), "released")
        # Negative controls: a live holder still holds it, and a member no reservation holds keeps REAP_AFTER.
        def live_holder():
            entry = json.loads(self.record.read_text())
            entry["devices"][NAME]["holderProcess"]["start"] = ago(600)
            self.record.write_text(json.dumps(entry))
            self.process(HOLDER, 1, "python3 -m queuekeeper_apple.simulators.matrix", start=ago(600))
        def unreserved():
            entry = json.loads(self.record.read_text())
            entry["devices"].pop(NAME)
            self.record.write_text(json.dumps(entry))
        for name, arrange, hold in (("a live holder", live_holder, "not due for release"),
                                    ("no reservation", unreserved, r"it has run 0\.1 h, under 2 h")):
            with self.subTest(name):
                self.setUp()
                self.booted_early(age=300)
                arrange()
                self.assertKept(self.reap(), hold)
                self.assertEqual(self.states[UDID], "Booted")

    def test_a_dry_run_names_the_booted_one_it_would_stop_and_release_and_changes_nothing(self):
        before = self.booted_early()
        report = self.reap(dry_run=True)
        self.assertEqual(self.stops, [])
        self.assertEqual([item["udid"] for item in report["eligible"]], [UDID], report)
        self.assertEqual([item["key"] for item in report["released"]], [NAME], report)
        self.assertIn(f"simctl would show {UDID} Shutdown once this reap stopped it", report["released"][0]["verified"])
        said = "\n".join(remote.reap_lines(remote.HERE, report))
        self.assertIn(f"would stop {NAME}", said)
        self.assertIn(f"would release {NAME}", said)
        self.assertEqual(self.record.read_bytes(), before)
        self.assertFalse(self.log.exists())

    def test_a_booted_member_whose_reservation_does_not_qualify_early_stays_booted_and_held(self):
        def live_holder():
            entry = json.loads(self.record.read_text())
            entry["devices"][NAME]["holderProcess"]["start"] = ago(600)
            self.record.write_text(json.dumps(entry))
            self.process(HOLDER, 1, "python3 -m queuekeeper_apple.simulators.matrix", start=ago(600))
        def live_admission():
            self.process(106100, 100900, "python3 scripts/qk admit -- swift test")
            self.environments[106100] = f"PATH=/usr/bin CLAUDE_CODE_SESSION_ID={self.OWNER}"
            self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: {
                "pid": 106100, "start": self.table[106100][2], "label": "swift test"}}}))
        cases = (
            ("a take's reservation", {offload_host.ALONE: None, "purpose": "qk apple simulator-pool take"}, None,
             "not due for release"),
            ("one not marked held only while its holder runs", {offload_host.ALONE: False}, None, "not due for release"),
            # Its expected release, not yet passed, still holds it: the process that would end that runs.
            ("a live holder", {}, live_holder, "not due for release"),
            ("a live admission naming its owner", {}, live_admission,
             "not due for release .*live admission PID 106100 accounts for its owner"))
        for name, more, arrange, hold in cases:
            with self.subTest(name):
                self.setUp()
                self.booted_early(**more)
                if arrange: arrange()
                before = self.record.read_bytes()
                for dry_run in (True, False):
                    report = self.reap(dry_run=dry_run)
                    self.assertKept(report, hold)
                    self.assertEqual((report["eligible"], report["released"]), ([], []), report)
                    self.assertEqual(self.record.read_bytes(), before)
                self.assertEqual(self.states[UDID], "Booted")

    def test_a_runs_pool_marks_its_reservations_alone_and_a_take_does_not(self):
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        for alone in (True, False):
            with self.subTest(alone=alone):
                pool = simulator_pool.Pool("ExampleProject", owner=self.OWNER, record=devices.Record(self.record),
                                           alone=alone)
                key = f"ExampleProject Duo {2 if alone else 3}"
                with patch.object(simulator_pool.Pool, "release_by", staticmethod(lambda: future)):
                    pool._reserve(key, "tests", taken=True)
                entry = devices.Record(self.record).entry(key)
                self.assertIn(devices.HOLDER, entry)
                self.assertEqual(entry.get(devices.ALONE), True if alone else None)
                # Only a session's take is marked as one, for the hold log.
                self.assertEqual(entry.get(offload_host.TAKEN), None if alone else "ExampleProject")
        made = []

        class Recording:
            def __init__(self, *arguments, **options): made.append(options.get("alone"))
            take = lambda self, *arguments, **options: unittest.mock.Mock(udid=UDID)
            record = unittest.mock.Mock(entry=lambda key: {})
            log_hold = lambda self, *arguments, **options: None

        with patch.object(simulator_pool, "Pool", Recording), patch.object(simulator_pool, "boot", return_value=None), \
                redirect_stdout(StringIO()):
            simulator_pool.main(["--pool", "ExampleProject", "--owner", self.OWNER, "take", "--device", "iPhone-17-Pro",
                                 "--runtime", "iOS-27-2"])
        self.assertEqual(made, [False])

    def test_an_unlistable_host_names_nothing_and_says_so(self):
        self.reserve(**self.held_entry())
        listed = lambda command: None if command[0] == "ps" else self.listed(command)
        report = reap_host.reap_simulators(remote.ROOT, [], listed=listed, scan=False)
        self.assertEqual(report["recoverable"], [])
        self.assertIn("could not be listed", report["problem"])

    def test_a_stale_member_is_stopped_once_and_logged_with_its_udid_name_age_and_reason(self):
        report = self.reap()
        self.assertStopped(report)
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([line["event"] for line in lines], ["stopping", "stopped"])
        for line in lines:
            self.assertEqual((line["udid"], line["name"], line["pid"]), (UDID, NAME, LAUNCHD))
            self.assertGreaterEqual(line["seconds"], 3 * 3600 - 5)
            self.assertTrue(line["reason"].startswith("member of pool ExampleProject, left over"), line)
        said = "\n".join(remote.reap_lines("fake", report, listing=False))
        self.assertIn(f"on fake, stopped {NAME} ({UDID})", said)
        self.assertIn("has run 3.0 h", said)

    def test_a_dry_run_lists_and_stops_writes_and_locks_nothing(self):
        report = self.reap(dry_run=True)
        self.assertEqual((self.stops, report["stopped"]), ([], []))
        self.assertEqual([item["udid"] for item in report["eligible"]], [UDID])
        self.assertIn("would stop", remote.reap_lines("fake", report)[0])
        self.assertFalse(self.log.exists())
        self.assertFalse(self.record.with_name(self.record.name + ".lock").exists())

    # Condition 1: a member of a pool.

    def test_a_simulator_outside_every_pool_is_never_stopped(self):
        for name in ("iPhone 17 Pro", "ExampleProject", "ExampleProject Duo", "ExampleProjectX Duo 1", "ExampleProject Duo 0"):
            with self.subTest(name):
                self.names[UDID] = name
                self.assertKept(self.reap(), "neither a member of a simulator pool nor a pool's warmed template")

    # Condition 1 also takes in the pool's warmed template, by the owner's decision of 2026-11-04.

    def test_a_stale_template_is_stopped_and_logged_as_the_pools_warmed_template(self):
        self.template()
        report = self.reap()
        self.assertStopped(report)
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(line["event"], line["udid"], line["name"]) for line in lines],
                         [("stopping", UDID, TEMPLATE), ("stopped", UDID, TEMPLATE)])
        for line in lines:
            self.assertTrue(line["reason"].startswith("warmed template of pool ExampleProject, left over"), line)
        said = "\n".join(remote.reap_lines("fake", report, listing=False))
        self.assertIn(f"on fake, stopped {TEMPLATE} ({UDID}), PID {LAUNCHD}: warmed template of pool ExampleProject", said)

    def test_a_name_like_a_templates_that_the_pool_does_not_list_as_one_is_never_stopped(self):
        for name, runtime in ((TEMPLATE, "com.apple.CoreSimulator.SimRuntime.iOS-27-1"), (TEMPLATE, "iOS"),
                              ("ExampleProject template (iOS-27-2)", RUNTIME), ("ExampleProject Duo template", RUNTIME),
                              ("ExampleProject Duo template ()", RUNTIME), ("ExampleProjectX Duo template (iOS-27-2)", RUNTIME),
                              ("ExampleProject Duo template (iOS-27-2) copy", RUNTIME)):
            with self.subTest(name=name, runtime=runtime):
                self.names[UDID], self.runtimes[UDID] = name, runtime
                self.assertKept(self.reap(), "neither a member of a simulator pool nor a pool's warmed template")

    def test_it_reads_a_template_as_the_pool_does(self):
        self.assertEqual(reap_host.TEMPLATE.pattern, simulator_pool.TEMPLATE.pattern)
        for name, runtime in ((TEMPLATE, RUNTIME), (TEMPLATE, "com.apple.CoreSimulator.SimRuntime.iOS-27-1"),
                              ("ExampleProject Duo 3", RUNTIME), ("ExampleProject template (iOS-27-2)", RUNTIME)):
            with self.subTest(name=name, runtime=runtime):
                listing = {"devices": {runtime: [{"udid": UDID, "name": name, "deviceTypeIdentifier": "Duo"}]}}
                listed = bool(simulator_pool.templates("ExampleProject", listing))
                self.assertEqual(reap_host.pool_of(name, ["ExampleProject"], runtime)[1] == "template", listed)

    def test_a_template_under_2_hours_is_kept(self):
        self.template()
        self.simulator(age=offload_host.REAP_AFTER - 60)
        self.assertKept(self.reap(), "under 2 h")

    def test_a_template_whose_warm_up_still_runs_is_kept(self):
        # Pool.template reserves the template in the warming process's name, its holder, before it boots it.
        self.template()
        self.process(HOLDER, 100900, "python3 -m queuekeeper_apple.simulators.pool template --device iPhone-Duo "
                                  "--runtime iOS-27-2")
        self.reserve(TEMPLATE, holderProcess={"pid": HOLDER, "start": self.table[HOLDER][2]}, expectedReleaseBy=self.DUE)
        self.assertKept(self.reap(), f"its reservation {TEMPLATE.replace('(', '[(]').replace(')', '[)]')} is live: "
                                     f"PID {HOLDER} still runs")

    def test_a_killed_warm_ups_template_is_kept_until_its_expected_release(self):
        self.template()
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        self.reserve(TEMPLATE, **self.held_entry(due=future))
        self.assertKept(self.reap(), "is not due for release until")

    def test_a_template_another_session_holds_by_name_or_udid_is_kept(self):
        self.template()
        self.process(HOLDER, 100900, "python3 tool")
        live = {"holderProcess": {"pid": HOLDER, "start": self.table[HOLDER][2]}}
        for key, device in ((TEMPLATE, None), ("another key", UDID)):
            with self.subTest(key=key):
                self.reserve(key, device=device, **live)
                self.assertKept(self.reap(), f"is live: PID {HOLDER}")

    def mark_unlisted_template(self, **changes):
        name = "Lost Duo template (iOS-27-2)"
        self.names[UDID], self.runtimes[UDID] = name, RUNTIME
        path = self.home / offload_host.DEVICES / UDID
        path.mkdir(parents=True, exist_ok=True)
        marker = path / ".queuekeeper-pool-template.json"
        marker.write_text(json.dumps({"version": 1, "pool": "Lost", "udid": UDID, "name": name,
                                      "runtime": RUNTIME, "holder": {"pid": HOLDER, "start": ago(4 * 3600 + 420)}, **changes}))
        return name

    def test_dispatch_reaps_a_recorded_template_of_an_unlisted_pool_and_keeps_a_lookalike(self):
        name = self.mark_unlisted_template()
        self.simulator(OTHER, pid=LAUNCHD + 2)
        self.names[OTHER], self.runtimes[OTHER] = name, RUNTIME
        # This is the remote preflight request; the fake substitutes only the host observations and shutdown.
        reap, leftovers = reap_host.reap_simulators, offload_host.leftovers
        with patch.object(offload_host, "reap", side_effect=lambda root, **request:
                reap(root, listed=self.listed, begin=self.begin, **request)), \
                patch.object(offload_host, "leftovers", side_effect=lambda root, listed=self.listed, written=None:
                             leftovers(root, listed, written or (lambda pid: None))):
            result = offload_host.answer({"leftovers": remote.ROOT, "reap": {"pools": []}})
        self.assertStopped(result["reap"])
        self.assertEqual([item["udid"] for item in result["reap"]["kept"]], [OTHER])

    def test_unlisted_template_provenance_preserves_live_reserved_and_mismatched_devices(self):
        self.process(HOLDER, 1, "python3 warm-template")
        name = self.mark_unlisted_template(holder={"pid": HOLDER, "start": self.table[HOLDER][2]})
        self.assertKept(self.reap(scan=True), "template creator PID .* still runs")
        # An unrelated process has reused the creator's PID. The device reservation is still live.
        # Not a whole number of quarter hours before the process there now, which two zones alone would print.
        self.mark_unlisted_template(holder={"pid": HOLDER, "start": ago(4 * 3600 + 420)})
        self.reserve(name, holderProcess={"pid": HOLDER, "start": self.table[HOLDER][2]})
        self.assertKept(self.reap(scan=True), "is live: PID")
        self.record.unlink()
        self.mark_unlisted_template(udid=OTHER)
        self.assertKept(self.reap(scan=True), "neither a member")
        self.mark_unlisted_template()
        self.assertKept(self.reap(scan=False), "neither a member")
        self.assertStopped(self.reap(scan=True))

    def test_reaping_an_unlisted_template_releases_its_matching_dead_warm_up_reservation(self):
        holder = {"pid": HOLDER, "start": "Thu Jan 1 00:00:00 2026"}
        name = self.mark_unlisted_template(holder=holder)
        self.reserve(name, **self.held_entry())
        report = self.reap(scan=True)
        self.assertStopped(report)
        self.assertEqual([item["key"] for item in report["released"]], [name], report)
        self.assertReleased(key=name)

    def test_no_pool_in_a_scoped_reap_lists_nothing_and_asks_nothing_of_simctl(self):
        self.simctl_fails = True
        report = reap_host.reap_simulators(remote.ROOT, [], listed=self.listed, begin=self.begin, scan=False)
        self.assertEqual((report["pools"], report["kept"], report["problem"], self.looks), ([], [], None, 0))

    def test_a_scan_finds_the_pool_a_checkout_names(self):
        checkout = self.home / remote.ROOT / "checkouts/exampleproject/0/exampleproject"
        checkout.mkdir(parents=True)
        (checkout / "queuekeeper.json").write_text(json.dumps({"simulatorPool": "ExampleProject"}))
        report = reap_host.reap_simulators(remote.ROOT, [], listed=self.listed, begin=self.begin)
        self.assertStopped(report)

    # Condition 2: left over.

    def test_a_live_admission_that_holds_it_keeps_it_out_of_the_census(self):
        self.process(HOLDER, 100900, "python3 qk apple simulator-tests")
        self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: {
            "pid": HOLDER, "start": self.table[HOLDER][2]}}}))
        self.reserve(holderProcess={"pid": HOLDER, "start": self.table[HOLDER][2]})
        report = self.reap()
        self.assertEqual((self.stops, report["kept"], report["problem"]), ([], [], None), report)

    def test_a_process_outside_it_that_names_its_udid_keeps_it(self):
        self.process(106100, 100900, f"xcodebuild test -destination id={UDID}")
        self.assertKept(self.reap(), "PID 106100 names its UDID")

    def test_its_own_processes_naming_it_do_not_keep_it(self):
        # setUp's simulator has a descendant whose path names the UDID: the positive control above stops it too.
        self.assertStopped(self.reap())

    # Condition 3: no live reservation.

    def test_a_live_reservation_keeps_it(self):
        self.process(HOLDER, 100900, "python3 tool")
        self.reserve(holderProcess={"pid": HOLDER, "start": self.table[HOLDER][2]})
        self.assertKept(self.reap(), f"is live: PID {HOLDER}")

    def test_a_reservation_of_its_name_with_no_device_recorded_yet_keeps_it(self):
        self.reserve(device=None)
        self.assertKept(self.reap(), "records no process")

    def test_a_reservation_that_records_no_process_keeps_it(self):
        self.reserve()
        self.assertKept(self.reap(), "records no process")

    def test_an_uncertain_reservation_keeps_it(self):
        self.reserve(uncertain=True)
        self.assertKept(self.reap(), "uncertain")

    def test_a_live_owned_process_keeps_it_though_the_holder_is_gone(self):
        self.process(HOLDER, 100900, "python3 tool")
        self.reserve(holderProcess={"pid": 4, "start": "x"},
                     ownedProcesses=[{"pid": HOLDER, "start": self.table[HOLDER][2]}])
        self.assertKept(self.reap(), f"PID {HOLDER} still runs")

    def test_a_dead_reservation_not_yet_due_for_release_keeps_it(self):
        self.reserve(holderProcess={"pid": 104242, "start": ago(3600)}, expectedReleaseBy="2999-01-01T00:00:00Z")
        self.assertKept(self.reap(), "not due for release")

    def test_a_dead_reservation_past_its_release_does_not_count(self):
        self.reserve(holderProcess={"pid": 104242, "start": ago(3600)}, expectedReleaseBy="2020-01-01T00:00:00Z")
        self.assertStopped(self.reap())

    def test_a_dead_reservation_with_an_unreadable_release_keeps_it(self):
        self.reserve(holderProcess={"pid": 104242, "start": ago(3600)}, expectedReleaseBy="soon")
        self.assertKept(self.reap(), "cannot be read")

    def test_a_dead_reservation_does_not_count_and_its_entry_stays(self):
        self.reserve(holderProcess={"pid": 104242, "start": ago(3600)})
        before = self.record.read_text()
        report = self.reap()
        self.assertStopped(report)
        self.assertIn("recorded process is gone", report["stopped"][0]["reason"])
        self.assertEqual(self.record.read_text(), before)

    def test_an_orphaned_active_run_does_not_count(self):
        self.reserve(activeRun=True, hostProcessIdentifier=104242, hostProcessStart=ago(3600))
        self.assertStopped(self.reap())

    def test_a_recycled_pid_does_not_count(self):
        self.process(HOLDER, 100900, "someone else's process", age=60)
        self.reserve(holderProcess={"pid": HOLDER, "start": ago(3600)})
        self.assertStopped(self.reap())

    def test_a_released_entry_does_not_count(self):
        self.reserve(state="released")
        self.assertStopped(self.reap())

    # Condition 4: its age.

    def test_a_younger_simulator_is_kept_and_one_just_past_the_limit_is_not(self):
        self.simulator(age=offload_host.REAP_AFTER - 60)
        self.assertKept(self.reap(), "under 2 h")
        self.simulator(age=offload_host.REAP_AFTER + 60)
        self.assertStopped(self.reap())

    def test_only_a_launchd_sim_is_stopped_and_other_leftovers_stay_report_only(self):
        devices_directory = self.home / offload_host.DEVICES
        self.table.clear()
        self.process(LAUNCHD, 1, f"/Applications/Xcode.app/Contents/DTServiceHub {devices_directory}/{UDID}/x")
        report = self.reap()
        self.assertEqual((self.stops, report["kept"], report["problem"]), ([], [], None), report)

    # The second check.

    def taken(self):
        self.process(HOLDER, 100900, "python3 qk apple simulator-pool take")
        self.reserve(holderProcess={"pid": HOLDER, "start": self.table[HOLDER][2]})

    def test_a_device_taken_between_the_two_checks_is_not_stopped(self):
        self.between = self.taken
        report = self.reap()
        self.assertEqual(self.looks, 2)
        self.assertKept(report, "second check.*is live")

    def test_a_reservation_without_process_evidence_at_the_second_check_is_kept(self):
        # The simulator can still look old and unaccounted for when a reservation appears.
        future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
        self.between = lambda: self.reserve(expectedReleaseBy=future)
        report = self.reap()
        self.assertKept(report, "second check.*is not due for release until")
        self.assertIsNone(report["problem"], report)
        self.assertEqual((report["recoverable"], report["released"]), ([], []))
        self.assertEqual(devices.Record(self.record).entry(NAME)["state"], "reserved")

    def test_a_simulator_gone_or_rebooted_between_the_checks_is_not_stopped(self):
        self.between = lambda: self.table.clear() or self.process(1, 0, "launchd")
        self.assertKept(self.reap(), "no longer lists it")
        self.looks, self.table = 0, {}
        self.simulator()
        self.between = lambda: self.simulator(age=3 * 3600 + 500)
        self.assertKept(self.reap(), "another launchd_sim runs")

    def test_the_second_check_holds_the_record_lock_a_reservation_takes(self):
        def locked():
            descriptor = os.open(self.record.with_name(self.record.name + ".lock"), os.O_RDWR)
            self.addCleanup(os.close, descriptor)
            with self.assertRaises(BlockingIOError): fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.between = locked
        self.assertStopped(self.reap())
        # Once the stop has started, the lock is free again for the next reservation.
        record = devices.Record(self.record)
        self.assertEqual(record.reserve(NAME, owner="next", revision=0, purpose="tests", device=UDID,
                                        release_by="2999-01-01T00:00:00+00:00")["ownerChatID"], "next")

    def test_a_lock_another_change_holds_stops_nothing_and_says_so(self):
        lock = self.record.with_name(self.record.name + ".lock")
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with patch.object(offload_host, "REAP_LOCK_SECONDS", 0.05):
            report = self.reap()
        self.assertEqual(self.stops, [])
        self.assertIn("stayed locked", report["problem"])

    # Failures.

    def test_a_failed_shutdown_is_reported_logged_and_tried_once(self):
        self.outcome = Process(status=149, error="Unable to shutdown")
        report = self.reap()
        self.assertEqual(self.stops, [UDID])
        self.assertEqual(report["stopped"], [])
        self.assertIn("exited 149: Unable to shutdown", report["failed"][0]["error"])
        self.assertIn("failed to stop", remote.reap_lines("fake", report, listing=False)[0])
        self.assertEqual([json.loads(line)["event"] for line in self.log.read_text().splitlines()], ["stopping", "failed"])

    def test_a_shutdown_past_its_time_ends_only_xcrun_and_says_its_state_is_unknown(self):
        self.outcome = Process(hangs=True)
        report = self.reap()
        self.assertTrue(self.outcome.killed)
        self.assertIn("state is unknown", report["failed"][0]["error"])

    def test_what_cannot_be_read_stops_nothing_and_says_so(self):
        cases = {"a device record that is no JSON": lambda: self.record.write_text("{"),
                 "a record of another schema": lambda: self.record.write_text('{"devices": {}}'),
                 "an entry that is no object": lambda: self.record.write_text(
                     json.dumps({"vocaroDeviceHandoff": 1, "devices": {"x": 3}})),
                 "a guard that is no JSON": lambda: self.guard.write_text("{"),
                 "simctl": lambda: setattr(self, "simctl_fails", True)}
        for name, breaking in cases.items():
            with self.subTest(name):
                breaking()
                report = self.reap()
                self.assertEqual((self.stops, report["stopped"]), ([], []), report)
                self.assertTrue(report["problem"], report)
                self.assertFalse(self.log.exists())
                self.record.unlink(missing_ok=True)
                self.guard.unlink(missing_ok=True)
                self.simctl_fails = False

    def test_a_census_that_cannot_list_its_processes_or_their_directories_stops_nothing(self):
        for missing in ("ps", "lsof"):
            with self.subTest(missing):
                report = reap_host.reap_simulators(remote.ROOT, ["ExampleProject"], scan=False, begin=self.begin,
                                           listed=lambda command: None if command[0] == missing else self.listed(command))
                self.assertEqual(self.stops, [])
                self.assertTrue(report["problem"], report)

    def test_a_log_that_cannot_be_written_stops_nothing(self):
        self.log.mkdir()
        report = self.reap()
        self.assertEqual(self.stops, [])
        self.assertTrue(report["problem"], report)

    def test_an_unexpected_error_is_reported_and_never_raised(self):
        with patch.object(offload_host, "leftovers", side_effect=OSError("broken")):
            self.assertEqual(self.reap()["problem"], "OSError: broken")

    def test_time_used_up_leaves_the_rest_for_later(self):
        self.names[OTHER] = "ExampleProject Duo 2"
        self.simulator(OTHER, 107100)
        moments = iter([0, *[offload_host.REAP_SECONDS - offload_host.REAP_STOP_SECONDS + 1] * 20])
        report = self.reap(clock=lambda: next(moments))
        self.assertEqual(self.stops, [])
        self.assertEqual(len(report["skipped"]), 2)
        self.assertIn("were used up", report["skipped"][0]["hold"])

    def test_reading_is_bounded_by_what_the_reap_has_left(self):
        with patch.object(offload_host, "listing", return_value=None) as listing:
            report = reap_host.reap_simulators(remote.ROOT, ["ExampleProject"], scan=False, begin=self.begin)
        self.assertLessEqual(listing.call_args[0][1], 60)
        self.assertIn("ps listed no processes", report["problem"])

    # The census's connection.

    def test_a_census_request_reaps_first_and_a_failure_leaves_the_census(self):
        with patch.object(offload_host, "reap", return_value={"problem": "broken"}) as reap, \
                patch.object(offload_host, "stop_leftovers", return_value={"stopped": []}) as stopping, \
                patch.object(offload_host, "leftovers", return_value={"leftovers": []}):
            found = offload_host.answer({"leftovers": remote.ROOT, "reap": {"pools": ["ExampleProject"]}})
        reap.assert_called_once_with(remote.ROOT, pools=["ExampleProject"])
        # The cleanup also stops what it proves an ended run left, before the census.
        stopping.assert_called_once_with(remote.ROOT, dry_run=False)
        self.assertEqual(found, {"leftovers": [], "reap": {"problem": "broken", "processes": {"stopped": []}}})
        with patch.object(offload_host, "reap") as reap, patch.object(offload_host, "stop_leftovers") as stopping, \
                patch.object(offload_host, "leftovers", return_value={"leftovers": []}):
            self.assertEqual(offload_host.answer({"leftovers": remote.ROOT}), {"leftovers": []})
        reap.assert_not_called()
        stopping.assert_not_called()

    def test_the_farm_mac_failing_or_not_answering_is_a_problem_in_the_report(self):
        cases = [(subprocess.CompletedProcess([], 255, "", "no route to host"), "exit 255: no route to host"),
                 (subprocess.TimeoutExpired("ssh", 1), "did not answer"), (OSError("no ssh"), "no ssh")]
        for outcome, said in cases:
            with self.subTest(said), patch.object(remote, "ssh", side_effect=[outcome]):
                report = remote.reap_there("fake", {"pools": []})
                self.assertIn(said, report["problem"])
                self.assertEqual(report["stopped"], [])

    def test_the_farm_macs_report_comes_back(self):
        answer = subprocess.CompletedProcess([], 0, json.dumps({"leftovers": [], "reap": {"stopped": [], "problem": None}}) + "\n", "")
        with patch.object(remote, "ssh", return_value=answer) as ssh:
            self.assertEqual(remote.reap_there("fake", {"pools": ["ExampleProject"], "dry_run": True}),
                             {"stopped": [], "problem": None})
        self.assertIn('"dry_run": true', ssh.call_args[0][1])


class ReapCommandTests(unittest.TestCase):
    """The command's options, over offload_host.reap and remote.reap_there."""
    EMPTY = {"stopped": [], "failed": [], "skipped": [], "eligible": [], "kept": [], "problem": None}

    def run_command(self, *arguments, here=None, there=None, host="fake"):
        with tempfile.TemporaryDirectory() as project:
            Path(project, "queuekeeper.json").write_text(json.dumps({"simulatorPool": "Example"}))
            output = StringIO()
            with patch.object(offload_host, "reap", return_value=here or self.EMPTY) as local, \
                    patch.object(remote, "reap_there", return_value=there or self.EMPTY) as far, \
                    farm_fixture.only(*filter(None, [host])), \
                    patch("queuekeeper_apple.disk.pools", return_value=frozenset({"ExampleProject"})), \
                    patch("queuekeeper_apple.disk.logged_pools", return_value=frozenset({"Logged"})), redirect_stdout(output):
                status = simulator_pool.main(["reap", *arguments], project)
        return status, output.getvalue(), local, far

    def test_with_no_options_it_acts_on_both_macs_for_every_pool(self):
        status, output, local, far = self.run_command()
        # A pool the hold log names counts though no checkout here names it.
        request = {"pools": ["Example", "ExampleProject", "Logged"], "dry_run": False, "scan": True}
        local.assert_called_once_with(remote.ROOT, **request)
        # `qk apple simulator-pool reap` also stops the leftovers it proves an ended run's; doctor only lists them.
        far.assert_called_once_with("fake", request, True)
        self.assertEqual(status, 0)
        self.assertIn("on this Mac, no stale pool simulator", output)
        self.assertIn("on fake, no stale pool simulator", output)

    def test_its_options_narrow_it(self):
        _, _, local, far = self.run_command("--dry-run", "--here")
        self.assertTrue(local.call_args.kwargs["dry_run"])
        far.assert_not_called()
        status, output, local, far = self.run_command(host=None)
        far.assert_not_called()
        self.assertEqual(status, 0)
        with tempfile.TemporaryDirectory() as project, patch.object(offload_host, "reap", return_value=self.EMPTY) as local, \
                farm_fixture.only(), redirect_stdout(StringIO()):
            simulator_pool.main(["--pool", "Solo", "reap"], project)
        local.assert_called_once_with(remote.ROOT, pools=["Solo"], dry_run=False, scan=False)

    def test_a_problem_on_either_mac_exits_1(self):
        for side in ("here", "there"):
            for failing in ({"problem": "broken"}, {"failed": [{"name": "n", "udid": "u", "pid": 1, "error": "e"}]}):
                with self.subTest(side=side, failing=failing):
                    status, output, _, _ = self.run_command(**{side: {**self.EMPTY, **failing}})
                    self.assertEqual(status, 1)

    def test_a_dispatch_asks_for_the_projects_pool(self):
        with tempfile.TemporaryDirectory() as project:
            self.assertEqual(remote.reap_request(project), {"pools": []})
            Path(project, "queuekeeper.json").write_text(json.dumps({"simulatorPool": "Example"}))
            self.assertEqual(remote.reap_request(project), {"pools": ["Example"]})
        self.assertIn('"reap": {"pools": ["Example"]}', remote.census_command(reap={"pools": ["Example"]}))


class ReapBeforeRunTests(unittest.TestCase):
    """cli.reap_here: heavy work that runs on this Mac reaps it first, as a dispatch reaps another Mac before it
    sends work there, over a fake offload_host.reap."""
    RELEASED = {**ReapCommandTests.EMPTY, "recoverable": [], "released": [{
        "key": NAME, "device": UDID, "owner": "session-gone", "verified": "PID 106000 gone; Shutdown", "dryRun": False}]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        ran = [sys.executable, "-c", "open('ran', 'a').write('ran')"]
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Project",
            "simulatorPool": "Example", "lanes": {"heavy": {"command": ran, "resource": "heavy"},
                                                  "own": {"command": ran, "resource": "self"}}}))
        # patch.dict puts back the whole environment when it stops, the switch host_isolation set among it.
        environment = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.root / "slots"),
                                              "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate")})
        environment.start()
        self.addCleanup(environment.stop)
        # host_isolation turns the reap off for every other test; these turn it back on, over the fake below.
        for name in (cli.REAP_SWITCH, remote.DISPATCHER, resources.TOKEN): os.environ.pop(name, None)
        self.calls, self.report = [], ReapCommandTests.EMPTY

    def reaped(self, root, **request):
        # Whether the work had run when the reap did.
        self.calls.append(((root, request), (self.project / "ran").exists()))
        return self.report

    def qk(self, *arguments, report=None):
        self.report = report or ReapCommandTests.EMPTY
        with patch.object(offload_host, "reap", side_effect=self.reaped), \
                patch.object(cli, "source_identity", return_value={}), \
                patch.object(cli, "refresh_policy", return_value=None), \
                contextlib.chdir(self.project), contextlib.redirect_stdout(StringIO()), \
                contextlib.redirect_stderr(StringIO()) as error:
            return cli.main(["--project", str(self.project), *arguments]), error.getvalue()

    def test_a_heavy_lane_run_here_reaps_this_mac_first_and_says_what_it_released(self):
        status, error = self.qk("run", "--here", "heavy", report=self.RELEASED)
        self.assertEqual(status, 0, error)
        # The project's pool, as a dispatch asks of another Mac (remote.reap_request), before the lane ran: its
        # own admission, entered before the reap, does not count as one it inherited.
        self.assertEqual(self.calls, [((remote.ROOT, {"pools": ["Example"]}), False)])
        self.assertTrue((self.project / "ran").exists())
        self.assertIn(f"queuekeeper: on {remote.HERE}, released {NAME} ({UDID}), held for owner session-gone", error)

    def test_a_command_eng_admit_runs_here_reaps_this_mac_first(self):
        # --here, since plain qk admit offers the command to another Mac first, and says so when it runs here.
        status, error = self.qk("admit", "--here", "--", sys.executable, "-c", "open('ran', 'a').write('ran')")
        self.assertEqual(status, 0, error)
        self.assertEqual(self.calls, [((remote.ROOT, {"pools": ["Example"]}), False)])
        self.assertTrue((self.project / "ran").exists())
        # A reap that found nothing says nothing.
        self.assertNotIn(f"on {remote.HERE}", error)

    def test_a_reaps_problem_is_said_and_the_work_runs_all_the_same(self):
        status, error = self.qk("run", "--here", "heavy", report={**ReapCommandTests.EMPTY, "problem": "broken"})
        self.assertEqual(status, 0, error)
        self.assertIn(f"queuekeeper: on {remote.HERE}, stopped no further simulator: broken", error)
        self.assertTrue((self.project / "ran").exists())

    def test_self_dispatched_switched_off_and_nested_work_does_not_reap(self):
        cases = {"a self lane": ({}, ("run", "--here", "own")),
                 "work a dispatch sent here": ({remote.DISPATCHER: "Sender"}, ("run", "--here", "heavy")),
                 "admitted work a dispatch sent here": ({remote.DISPATCHER: "Sender"},
                                                        ("admit", "--", sys.executable, "-c", "open('ran', 'a')")),
                 "the switch tests set": ({cli.REAP_SWITCH: "off"}, ("run", "--here", "heavy"))}
        for name, (variables, arguments) in cases.items():
            with self.subTest(name), patch.dict(os.environ, variables):
                (self.project / "ran").unlink(missing_ok=True)
                status, error = self.qk(*arguments)
                self.assertEqual(status, 0, error)
                self.assertTrue((self.project / "ran").exists())
                self.assertEqual(self.calls, [])
        # Nested in an admission it inherits, the run it is nested in reaped; the control reaps.
        with patch.object(offload_host, "reap", side_effect=self.reaped), redirect_stdout(StringIO()), \
                contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(cli.reap_here(self.project, inherited=True), [])
            self.assertEqual(self.calls, [])
            self.report = self.RELEASED
            self.assertEqual(len(cli.reap_here(self.project, inherited=False)), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertIn(f"released {NAME}", error.getvalue())


class ReapSwitchTests(unittest.TestCase):
    def test_tests_run_with_the_reap_before_a_run_turned_off(self):
        # host_isolation's setting, which a child queuekeeper that a test starts inherits.
        self.assertEqual(os.environ.get(cli.REAP_SWITCH), "off")


if __name__ == "__main__":
    unittest.main()
