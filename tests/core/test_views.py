"""The views are the core's public read API: `qk view NAME --json` prints exactly what the view returns, which every
UI reads, so the command and the UIs give one answer."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import host_isolation  # noqa: F401
from queuekeeper import cli, config as configuration, environment_views, health, plugins, queue_views, readings, resources, views
from test_support.environment_views import vm_host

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



    def test_each_admission_has_its_short_name(self):
        reading = {"hosts": [{"name": "here", "role": "here", "state": "observed", "holders": [
            {"identity": "a", "label": "/Applications/Xcode.app/bin/xcodebuild build -project App.xcodeproj",
             "origin": {"repository": "ExampleProject", "branch": "main"}}], "waiters": [
            {"identity": "b", "label": "Fix layout (vocaro/queuekeeper#91)", "origin": {"branch": "worktree-agent-abc123"}},
            {"identity": "c", "label": "Fix share sheet (#42)", "origin": {"branch": "codex/fix-share-sheet"}}]}]}
        here = views.macs(lambda: reading, lambda: {})["hosts"][0]
        self.assertEqual([one["slug"] for one in [*here["holders"], *here["waiters"]]],
                         ["exampleproject-xcodebuild-build", "issue-91-fix-layout-vocaro-queuekeeper-91", "issue-42-fix-share-sheet"])

class Fleet(unittest.TestCase):
    def test_the_macs_and_devices_are_read_together_and_kept_for_every_process(self):
        devices = {"schemaVersion": views.SCHEMA, "devices": []}
        found = views.fleet(None, lambda: views.macs(lambda: HOSTS, lambda: {"here": CALM}), lambda: devices)
        self.assertEqual((found["schemaVersion"], found["kept"], found["devices"]), (views.SCHEMA, True, devices))
        self.assertEqual(found["macs"]["hosts"][0]["standing"], "good")
        self.assertEqual((readings.kept()["fleet"]["detail"], readings.kept()["fleet"]["devices"]), ({"here": CALM}, devices))
        self.assertEqual(views.lines("fleet", found)[-2:], ["no physical devices recorded", "kept for every process"])

    def test_the_last_conditions_stand_when_they_cannot_be_read_again(self):
        busy = {**CALM, "screen": "locked"}
        unread = lambda: views.macs(lambda: HOSTS, failing(OSError("ioreg")))
        found = views.fleet({"here": busy}, unread, lambda: {"devices": []})
        here = found["macs"]["hosts"][0]
        self.assertEqual((here["condition"], here["holdingBack"], found["kept"]), (busy, ["screen"], True))
        # With none read before, the Macs' conditions are not known and nothing is kept.
        found = views.fleet(None, unread, lambda: {"devices": []})
        self.assertEqual((found["macs"]["conditions"], found["kept"]), (None, False))
        self.assertEqual(views.lines("fleet", found)[-1], "not kept: the Macs' conditions were not read")

    def test_devices_that_cannot_be_read_say_why(self):
        found = views.fleet(None, lambda: views.macs(lambda: HOSTS, lambda: {"here": CALM}), failing(RuntimeError("no provider")))
        self.assertEqual((found["devices"]["error"], found["devices"]["devices"]), ("no provider", []))
        self.assertEqual(views.lines("fleet", found)[-2], "devices could not be read: no provider")


class Environments(unittest.TestCase):
    def answer(self, hosts, **options):
        return views.macs(lambda: {"hosts": hosts}, lambda: {}, **options)

    def test_only_this_dispatch_and_its_parent_can_identify_a_live_gate(self):
        host = vm_host()
        host["environmentInventory"]["attempts"][0]["dispatch"] = "a" * 32
        hosts = views.environment_hosts(self.answer([host], previous=[]))
        gate = {"lane": "ui-0", "entries": ["own"], "environmentDispatch": "a" * 32}
        state = {"worker": True, "round": {"round": "r1", "gates": {"batch": gate, "other": {"lane": "native"}}},
                 "waiting": [{"id": "own", "agentSession": "chat", "isolationRequirements": {"ui-0": "clean-vm:reader-ui"}}]}
        def read():
            return views.queue("/reader", state, [], fleet={"environmentHosts": hosts}, kept=False)
        gates = read()["round"]["gates"]
        self.assertNotIn("isolation", gates["other"])
        record = gates["batch"]["isolation"]
        self.assertEqual((record["state"], record["parentId"], record["attempt"]), ("running", "Worker-UUID", "1" * 32))
        self.assertNotIn("secret", json.dumps(record))
        host = hosts[0]["environmentView"]
        host["attempts"][0]["state"] = "quarantined"
        notice = read()["attention"][-1]
        self.assertEqual((notice["session"], notice["isolation"]["state"]), ("chat", "quarantined"))
        self.assertIn("--check-only", notice["isolation"]["next"])
        host["observedAt"] -= 180
        self.assertFalse(read()["round"]["gates"]["batch"]["isolation"]["fresh"])
        gate["environmentDispatch"] = "f" * 32
        self.assertNotIn("attempt", read()["round"]["gates"]["batch"]["isolation"])
        host["observedAt"] += 180
        host["profiles"][0].update(probe="failed", state="pending")
        self.assertEqual(read()["attention"][-1]["isolation"]["reason"], "Probe failed")
        host["profiles"].clear()
        self.assertEqual(read()["attention"][-1]["isolation"]["reason"], "No matching profile")

    def test_full_capacity_is_the_reason_a_lane_waits(self):
        host = vm_host(states=("running", "running"))
        match = views.gate_environment(self.answer([host], previous=[])["hosts"],
                                       {"environment": {"kind": "clean-vm", "profile": "reader-ui"}}, "r", "round")
        self.assertEqual(match["reason"], "All slots in use")

    def test_retries_use_receipts_and_a_zero_exit_does_not_confirm_disposal(self):
        from test_support.environment_views import receipt
        old = receipt(cleanup="uncertain", state="pending")
        final = receipt(dispatch="c", attempt="d", profileRevision=5)
        entry = {"environmentAttempts": [old, final], "gateExecution": {"gate": {"isolation": final}}}
        history = views.environment_history(entry)
        self.assertEqual([r["profileRevision"] for r in history], [2, 5])
        self.assertEqual([r["outcome"] for r in history], ["no-verdict", "passed"])
        self.assertEqual(history[1]["phaseSeconds"], {"setup": 12, "tests": 70, "collection": 4, "disposal": 9})
        self.assertNotIn("private", json.dumps(history))
        self.assertNotIn("secret", json.dumps(history))
        del entry["environmentAttempts"]
        self.assertEqual(views.environment_history(entry)[0]["attempt"], "d" * 32)

    def test_optional_hosts_are_scoped_and_charges_are_counted_once(self):
        native = HOSTS["hosts"][0]
        local, remote = vm_host("here", "Local-UUID"), vm_host()
        for hosts, expected in (([native], []), ([local], ["Local-UUID"]), ([native, remote], ["Worker-UUID"]),
                                ([local, remote], ["Local-UUID", "Worker-UUID"])):
            found = self.answer(hosts, previous=[])
            profiles = [host["environmentView"]["profiles"][0] for host in found["hosts"] if "environmentView" in host]
            self.assertEqual([profile["parentId"] for profile in profiles], expected)
        found = self.answer([remote], previous=[])
        self.assertIn("3 of 4 slots held", views.lines("macs", found)[0])
        env = found["hosts"][0]["environmentView"]
        self.assertEqual(env["capacity"], {"limit": 2, "used": 2})
        self.assertEqual(env["profiles"][0]["state"], "uncertain")
        self.assertNotIn("secret", json.dumps(found))
        self.assertNotIn("/Users/private", json.dumps(found))
        printed = io.StringIO()
        with patch.dict(views.VIEWS, {"macs": lambda: found}), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("macs", True), 0)
        self.assertEqual(json.loads(printed.getvalue()), found)

    def test_kept_offline_paused_and_released(self):
        remote = vm_host()
        answer = self.answer([remote], previous=[])
        fleet = views.fleet(read_macs=lambda: answer, read_devices=lambda: OBSERVED)
        kept = views.kept()["fleet"]["environmentHosts"]
        self.assertEqual(kept, views.environment_hosts(fleet["macs"]))
        lost = self.answer([{key: value for key, value in remote.items() if key != "environmentInventory"} | {"state": "unknown"}], previous=kept)
        env = lost["hosts"][0]["environmentView"]
        self.assertEqual((env["state"], len(env["attempts"])), ("stale", 2))
        stale = self.answer([vm_host(at=time.time() - 90)], previous=[])["hosts"][0]["environmentView"]
        self.assertEqual(stale["state"], "stale")
        paused = self.answer([{**remote, "paused": True}], previous=[])["hosts"][0]["environmentView"]
        self.assertEqual(paused["profiles"][0]["state"], "paused")
        released = self.answer([vm_host(states=("released", "released"))], previous=kept)["hosts"][0]["environmentView"]
        self.assertEqual(released["capacity"]["used"], 0)
        self.assertTrue(all(attempt["state"] == "released" for attempt in released["attempts"]))
        readings.path().unlink(missing_ok=True)

    def test_gate_matching_and_unknown_inventory(self):
        found = self.answer([vm_host()], previous=[])["hosts"]
        self.assertEqual(views.gate_environment(found, {"lane": "ui-0"}, "reader", "r1")["attempt"], "1" * 32)
        self.assertEqual(views.gate_environment(found, {"lane": "ui-2"}, "reader", "r1")["state"], "waiting")
        self.assertIsNone(views.gate_environment(found, {"lane": "native"}, "reader", "r1"))
        peers = [{"lane": "ui-0", "repository": "reader", "round": "r1", "role": role, "waiting": role == "stacked"}
                 for role in ("batch", "stacked")]
        self.assertIsNone(views.gate_environment(found, peers[1], "reader", "r1", peers))
        self.assertEqual(views.gate_environment(found, peers[0], "reader", "r1", peers)["attempt"], "1" * 32)
        bad = vm_host()
        bad["environmentInventory"].pop("attempts")
        self.assertEqual(self.answer([bad], previous=[])["hosts"][0]["environmentView"]["state"], "unknown")
        hostile = vm_host()
        hostile["environmentInventory"]["attempts"][0]["job"]["repository"] = "<script>alert(1)</script>"
        answer = self.answer([hostile], previous=[])
        self.assertNotIn("<script>", json.dumps(answer))
        hostile["environmentInventory"]["registrations"][0]["profile"] = "<script>"
        self.assertEqual(self.answer([hostile], previous=[])["hosts"][0]["environmentView"]["state"], "unknown")

    def test_a_run_sent_to_a_known_mac_is_sent_then_waiting_then_checking_and_else_unknown(self):
        """vocaro/queuekeeper#736."""
        now, dispatch = time.time(), "e" * 32
        gate = {"lane": "ui-9", "environment": {"kind": "clean-vm", "profile": "reader-ui"}, "environmentDispatch": dispatch,
                "environmentParent": "Worker-UUID", "environmentHost": "studio"}

        def shown(since, *, at=None, **waiter):
            host = vm_host(at=at)
            if waiter:
                host["waiters"].append({"identity": "fourth", "environment": {"provider": "tart", "profile": "reader-ui"},
                                        "environmentDispatch": dispatch, **waiter})
            # The Now view reads the Macs' environments as kept, without their waiters.
            hosts = views.environment_hosts(self.answer([host], previous=[]))
            return views.gate_environment(hosts, {**gate, "environmentSince": since}, "reader", "r1")

        self.assertEqual(shown(now)["state"], "sent")
        waiting = shown(now - 600, checking=False)
        self.assertEqual((waiting["state"], waiting["reason"], waiting["physicalHost"]), ("waiting", "Awaiting admission", "studio"))
        checking = shown(now - 600, checking=True)
        self.assertEqual(checking["state"], "checking")
        for found in (shown(now), waiting, checking): self.assertNotIn("next", found)
        # A run its Mac does not know of, one whose Mac was last read too long ago, and one of another dispatch.
        for unknown in (shown(now - 600), shown(now - 600, at=now - 90, checking=True),
                        shown(now - 600, checking=True, environmentDispatch="f" * 32), shown(None)):
            self.assertEqual((unknown["state"], unknown["next"]), ("unknown", "qk doctor --check-only"))

    def test_an_offline_mac_is_neither_unread_nor_bad_and_a_lost_one_is_both(self):
        host = {key: value for key, value in vm_host().items() if key != "environmentInventory"}
        kept = views.environment_hosts(self.answer([vm_host()], previous=[]))
        for state, unread, standing in (("offline", [], "offline"), ("unknown", [host["name"]], "bad")):
            found = self.answer([{**host, "state": state, "paused": True}], previous=kept)
            self.assertEqual((found["unread"], found["hosts"][0]["standing"]), (unread, standing))
            # Its guests stay the last known ones, never released by its absence.
            self.assertEqual(found["hosts"][0]["environmentView"]["state"], "stale")

    def test_a_profile_is_judged_by_its_own_verification_and_keychain_policy(self):
        for policy in ({}, {"systemKeychain": "allow-system-records"}):
            host = vm_host(states=("released", "released"))
            profile = host["environmentInventory"]["registrations"][0]
            profile["contract"].update(gui=False, mode="fresh-provisioning", **policy)
            profile["provisioningId"] = "a" * 64
            with self.subTest(policy=policy):
                found = environment_views.received(host, time.time())["profiles"][0]
                self.assertEqual((found["state"], found["reason"]), ("ready", None))
                # A Mac that is only full says so, without repeating the profile's name.
                host["environmentInventory"]["placement"]["vmInUse"] = 2
                found = environment_views.received(host, time.time())["profiles"][0]
                self.assertEqual((found["state"], found["reason"]), ("blocked", "the physical Mac's VM limit is full"))

    def test_paused_parent_and_environment_only_reading(self):
        mac = {"name": "worker", "ssh": "worker", "id": "Worker-UUID", "state": "paused"}
        def survey(remote):
            return resources.admissions_now(read_here=lambda: HOSTS["hosts"][0], read_there=lambda *_: remote,
                                            macs=lambda: [mac], include_paused=True)
        native = views.macs(lambda: survey(HOSTS["hosts"][0]), lambda: {}, previous=[])
        self.assertEqual([one["state"] for one in native["hosts"]], ["observed", "notConfigured"])
        vm = views.macs(lambda: survey(vm_host()), lambda: None, previous=[])
        self.assertEqual(len(vm["hosts"]), 2)
        self.assertTrue(vm["hosts"][1]["paused"])
        readings.path().unlink(missing_ok=True)
        self.addCleanup(readings.path().unlink, missing_ok=True)
        result = views.fleet(read_macs=lambda: vm, read_devices=lambda: OBSERVED)
        self.assertFalse(result["kept"])
        self.assertEqual(readings.kept()["fleet"]["environmentHosts"], views.environment_hosts(vm))


class Plumbing(unittest.TestCase):
    def test_kept_gives_the_readings_last_kept_and_starts_a_reading_when_they_are_old(self):
        readings.path().unlink(missing_ok=True)  # what another test kept
        started = []
        found = views.kept(Path("/nowhere"), begin=started.append)
        self.assertEqual((found["schemaVersion"], found["fleet"], found["doctor"]), (views.SCHEMA, None, {"/nowhere": None}))
        self.assertEqual(started, [[Path("/nowhere")]])
        readings.store_fleet({"here": CALM}, {"devices": []}, at=5.0)
        readings.store_doctor(Path("/nowhere"), [])
        found = views.kept(Path("/nowhere"), begin=started.append)
        self.assertEqual((found["fleet"]["detail"], found["doctor"]), ({"here": CALM}, {"/nowhere": []}))
        self.assertEqual(views.lines("kept", found), ["the Macs and devices kept at 5.0", "/nowhere: doctor's findings kept, 0"])

    def test_about_names_this_queuekeeper(self):
        from queuekeeper import __version__, restartable
        with patch.object(restartable, "code_checkout", return_value=Path("/checkout")), \
                patch.object(restartable, "head", return_value="0123456789abcdef"):
            found = views.about()
        self.assertEqual(found, {"schemaVersion": views.SCHEMA, "version": __version__, "checkout": "/checkout",
                                 "commit": "0123456789abcdef"})
        self.assertEqual(views.lines("about", found), [f"Queuekeeper {__version__} at 0123456789ab from /checkout"])
        with patch.object(restartable, "code_checkout", return_value=None):
            self.assertEqual((views.about()["checkout"], views.about()["commit"]), (None, None))

    def test_a_range_is_said_as_qk_says_it_and_an_unknown_estimate_has_its_brief(self):
        from queuekeeper import landing_estimate, lane_timing
        self.assertEqual(views.range_words(1080, 1200), lane_timing.range_words(1080, 1200))
        why = "no gate has passed yet"
        self.assertEqual(views.landing({"unknown": why}, 0), {"unknown": why, "brief": landing_estimate.brief(why)})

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
                         [{"from": now + 60, "to": now + 120, "rounds": 1, "basis": []}, {"unknown": "no runs", "brief": "can't tell yet"}, None])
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


class Activity(unittest.TestCase):
    """What a queue did, as the activity view gives it."""

    JOURNAL = [{"kind": "entry.queued", "time": 1.0, "entry": "a", "subject": "Add a", "branch": "a"},
               {"kind": "round.began", "time": 2.0, "round": "r1", "entries": ["a"], "head": "h1"},
               {"kind": "gate.ended", "time": 5.0, "round": "r1", "lane": "gate", "role": "batch", "status": 1, "seconds": 3},
               {"kind": "entry.failed", "time": 6.0, "entry": "a", "why": "its gate failed"},
               {"kind": "queue.held", "time": 7.0, "why": "for the owner"},
               {"kind": "round.began", "time": 8.0, "round": "r2", "entries": ["b"], "head": "h2"},
               {"kind": "gate.ended", "time": 9.0, "round": "r2", "lane": "gate", "role": "batch", "status": 0, "seconds": 1},
               {"kind": "entry.landed", "time": 10.0, "entry": "b", "landedAs": "c0ffee"}]

    def test_each_round_carries_the_cores_judgments_of_it(self):
        found = views.activity("/nowhere", journal=self.JOURNAL, now=20.0)
        self.assertEqual((found["schemaVersion"], found["total"], found["rounds"]), (views.SCHEMA, 2, views.ROUNDS))
        self.assertEqual([one.get("round") or one["notice"] for one in found["feed"]], ["r2", "queue.held", "r1"])
        landed, _, back = found["feed"]
        self.assertEqual((landed["cameBack"], landed["landed"], back["cameBack"], back["landed"]), (False, True, True, False))
        self.assertEqual(([lane["outcome"] for lane in landed["lanes"]], [lane["outcome"] for lane in back["lanes"]]), (["passed"], ["failed"]))
        self.assertEqual(views.activity("/nowhere", most=1, journal=self.JOURNAL, now=20.0)["feed"][0]["round"], "r2")

    def test_the_command_reads_the_projects_and_its_lines_say_the_same_facts(self):
        answer = views.activity("/nowhere", journal=self.JOURNAL, now=20.0)
        printed = io.StringIO()
        with patch.dict(views.VIEWS, {"activity": lambda root: {**answer, "root": str(root)}}), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("activity", True, "/project"), 0)
        self.assertEqual(json.loads(printed.getvalue())["root"], "/project")
        # The words are those `qk queue activity` prints, whose JSON is this view too.
        self.assertEqual(views.lines("activity", answer), [line for one in answer["feed"] for line in queue_views.row_lines(one)])
        self.assertEqual(queue_views.activity_answer(self.JOURNAL, 20.0), answer)


class Trends(unittest.TestCase):
    """A queue's figures over time, as the trends view gives them."""

    def test_the_figures_carry_the_cores_judgments_of_them(self):
        now = 10 * 86400.0
        journal = [{"kind": "gate.ended", "lane": "gate", "status": status, "seconds": seconds, "time": now - 600 + seconds}
                   for status, seconds in ((0, 100), (0, 200), (1, 50), (0, 300))]
        with patch.object(views.figures, "baselines", return_value=[{"lane": "gate", "runs": [[1, 60], [3, 62]], "staleSince": 2, "countedFrom": 3}]):
            found = views.trends("/nowhere", journal=journal, now=now)
        self.assertEqual(found["schemaVersion"], views.SCHEMA)
        self.assertEqual((found["spans"], sorted(found["periods"])), ([7, 30], ["30", "7"]))
        self.assertEqual(found["periods"]["7"], views.figures.period(found["daily"], 7))
        self.assertEqual([run["outcome"] for run in found["gates"]], ["passed", "passed", "failed", "passed"])
        self.assertEqual(found["macs"], [views.figures.THIS_MAC])
        self.assertEqual(found["durations"], views.figures.durations([100, 200, 300]))
        self.assertEqual(([point["counted"] for point in found["baselines"][0]["points"]], found["baselines"][0]["sinceStale"]), ([False, True], 1))

    def test_every_repositorys_figures_are_summed_and_each_judged(self):
        def part(landed, then):
            totals = lambda count: {"landed": count, "cameBack": 0, "flaky": 0, "rounds": count, "medianGateSeconds": None}
            return views.figures.judged({"today": totals(landed), "yesterday": totals(then), "gates": [], "landings": [],
                                         "gateSeconds": [], "daily": [], "baselines": []})
        found = views.trends_everywhere([("alpha", part(2, 1), None), ("beta", part(3, 3), None), ("gamma", None, "no queue")])
        self.assertEqual((found["schemaVersion"], found["today"]["landed"], found["yesterday"]["landed"]), (views.SCHEMA, 5, 4))
        self.assertEqual([(row["name"], (row.get("landedChange") or {}).get("direction"), row.get("busyness")) for row in found["repositories"]],
                         [("alpha", "up", 4), ("beta", "same", 6), ("gamma", None, None)])
        self.assertEqual(found["landedChange"]["direction"], "up")

    def test_the_command_reads_the_projects(self):
        printed = io.StringIO()
        with patch.object(views.figures, "baselines", return_value=[]), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("trends", True, "/nowhere"), 0)
        found = json.loads(printed.getvalue())
        self.assertEqual((found["schemaVersion"], found["spans"]), (views.SCHEMA, [7, 30]))
        self.assertEqual(views.lines("trends", found), queue_views.trends_lines({**found, "period": found["periods"]["7"]}))


class Logs(unittest.TestCase):
    """The queue's logs, as the logs view gives them."""

    ROUND = "20261116-212941-9f43197f"
    PASSED = "queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.9s: OK (command exit 0)\n"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.logs = self.root / ".git" / "queuekeeper-queue" / "logs"
        self.logs.mkdir(parents=True)
        failing = "FAIL: test_two (core.test_b.B.test_two)\nAssertionError: x\nqueuekeeper unittest: 5 tests (0 skipped): FAILED\n"
        for lane, text in (("gate", failing), ("docs", "x\n"), ("rerun-1-1", self.PASSED)):
            (self.logs / f"{self.ROUND}-{lane}.log").write_text(text)
            os.utime(self.logs / f"{self.ROUND}-{lane}.log", (1000, 1000))
        self.journal = [{"kind": "gate.ended", "round": self.ROUND, "lane": "gate", "status": 1, "seconds": 9,
                         "log": str(self.logs / f"{self.ROUND}-gate.log")},
                        {"kind": "test.flaky", "test": "core.test_b.B.test_two", "commit": "9f43197f" + "0" * 32, "issue": "u"}]

    def test_each_log_carries_the_cores_judgments_of_it(self):
        found = views.logs(self.root, journal=self.journal, now=5000.0)
        self.assertEqual(found["schemaVersion"], views.SCHEMA)
        logs = {log["lane"]: log for log in found["logs"]}
        self.assertEqual({lane: (log["outcome"], log["failed"]) for lane, log in logs.items()},
                         {"gate": ("flaky", True), "docs": ("unknown", False), "rerun": ("passed", False)})
        self.assertEqual(logs["gate"]["at"], logs["docs"]["at"])

    def test_a_log_read_carries_its_lines_kinds_and_its_failures_reruns(self):
        found = views.logs(self.root, f"{self.ROUND}-gate.log", journal=self.journal, now=5000.0)
        self.assertEqual((found["lines"], found["tests"], found["failing"], found["writing"]), (3, 5, [1], False))
        failure, = found["failures"]
        self.assertEqual({key: failure[key] for key in ("test", "reruns", "passed", "flaky", "recorded", "issue")},
                         {"test": "core.test_b.B.test_two", "reruns": 1, "passed": 1, "flaky": True, "recorded": True, "issue": "u"})
        self.assertEqual(found["kinds"], [["fail", None, 1], ["trace", None, 1], ["summary", None, 1]])
        self.assertNotIn("index", views.logs(self.root, f"{self.ROUND}-gate.log", known=found["index"]["size"], journal=self.journal))
        with self.assertRaises(LookupError): views.logs(self.root, "../hold", journal=self.journal)

    def test_the_command_reads_the_projects_and_its_lines_say_the_same_facts(self):
        answer = views.logs(self.root, journal=self.journal, now=5000.0)
        printed = io.StringIO()
        with patch.dict(views.VIEWS, {"logs": lambda root: {**answer, "root": str(root)}}), contextlib.redirect_stdout(printed):
            self.assertEqual(cli.view("logs", True, "/project"), 0)
        self.assertEqual(json.loads(printed.getvalue())["root"], "/project")
        self.assertIn(f"{self.ROUND}-gate.log: gate, flaky", views.lines("logs", answer))
        self.assertEqual(views.lines("logs", {"logs": []}), ["the queue has no logs yet"])


class Places(unittest.TestCase):
    """Where a folder's queue is, its journal, and what doctor finds, as the place, journal, diagnosis and
    doctor-errors views give them."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_a_folder_in_no_repository_says_why_and_is_its_own_root(self):
        found = views.place(self.root)
        self.assertEqual((found["root"], found["exists"]), (str(self.root), False))
        self.assertTrue(found["error"])
        self.assertIn("not made yet", views.lines("place", found)[0])

    def test_the_journal_is_read_again_only_once_it_has_changed(self):
        from queuekeeper import events
        directory = self.root / ".git" / "queuekeeper-queue"
        directory.mkdir(parents=True)
        for number in range(3): events.emit(directory, "queue.held", why=f"cause {number}")
        found = views.journal(self.root, directory=directory)
        self.assertEqual([event["why"] for event in found["events"]], ["cause 0", "cause 1", "cause 2"])
        self.assertEqual([event["why"] for event in views.journal(self.root, 2, directory=directory)["events"]], ["cause 1", "cause 2"])
        self.assertEqual(views.journal(self.root, 0, directory=directory)["events"], [])
        self.assertIsNone(views.journal(self.root, known=found["mark"], directory=directory)["events"])
        events.emit(directory, "queue.resumed")
        self.assertEqual(len(views.journal(self.root, known=found["mark"], directory=directory)["events"]), 4)
        self.assertEqual(views.lines("journal", found), [events.words(event) for event in found["events"]])

    def test_a_diagnosis_that_fails_says_why_and_finds_nothing(self):
        from queuekeeper import merge_queue
        with patch.object(merge_queue, "diagnose", side_effect=OSError("no doctor")):
            self.assertEqual(views.diagnosis(self.root), {"schemaVersion": views.SCHEMA, "findings": None, "error": "no doctor"})
        with patch.object(merge_queue, "diagnose", return_value=([{"signal": "s", "diagnosis": "d"}], [], False)):
            self.assertEqual(views.lines("diagnosis", views.diagnosis(self.root)), ["s: d"])

    def test_doctor_errors_are_the_plugins_checks_read_without_repairs(self):
        def declared(root, config): return ["iPad is reached by no Mac"], ["a warning"]
        def broken(root, config): raise OSError("record unreadable")
        def repairing(root, config): raise AssertionError("a check with no --check-only form is not run")
        with patch.object(plugins, "DOCTOR_CHECKS", [declared, broken, repairing]), \
                patch.dict(plugins.DOCTOR_WITHOUT_REPAIRS, {declared: declared, broken: broken}), \
                patch.object(configuration, "load_project_plugins", return_value=[]):
            found = views.doctor_errors(self.root)
        self.assertEqual((found["errors"], found["unrun"], found["loadError"]),
                         (["iPad is reached by no Mac"], [{"check": "broken", "error": "record unreadable"}], None))


class QueueRecords(unittest.TestCase):
    """entry and hold read the queue's records, bounded and never out of the queue's folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        (self.directory / "entries").mkdir()

    def write(self, identifier, content):
        path = self.directory / "entries" / f"{identifier}.json"
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return path

    def problem(self, identifier):
        found = views.entry(None, identifier, directory=self.directory)
        self.assertEqual((found["schemaVersion"], found["id"], found["entry"]), (views.SCHEMA, identifier, None))
        return found["problem"]

    def test_an_entry_however_old_is_read_and_one_the_caller_holds_is_answered_as_it_holds_it(self):
        record = {"id": "old-1", "state": "landed"}
        self.write("old-1", record)
        self.assertEqual(views.entry(None, "old-1", directory=self.directory),
                         {"schemaVersion": views.SCHEMA, "id": "old-1", "entry": record, "problem": None})
        held = {**record, "landing": {"rounds": 1}}
        for state in ({"waiting": [held]}, {"recent": [held]}):
            self.assertEqual(views.entry(None, "old-1", state=state, directory=self.directory)["entry"], held)

    def test_what_is_no_record_of_the_entry_says_why(self):
        self.write("real", {"id": "real"})
        (self.directory / "entries" / "link.json").symlink_to(self.directory / "entries" / "real.json")
        (self.directory / "entries" / "folder.json").mkdir()
        os.mkfifo(self.directory / "entries" / "pipe.json")
        self.write("torn", b"{")
        self.write("binary", b"\xff")
        self.write("other", {"id": "real"})
        self.write("list", [1])
        self.write("big", b" " * (views.RECORD_LIMIT + 1))
        closed = self.write("closed", {"id": "closed"})
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o600)
        for identifier, problem in (("missing", "missing"), ("link", "notAFile"), ("folder", "notAFile"), ("pipe", "notAFile"),
                                    ("torn", "unreadable"), ("binary", "unreadable"), ("other", "unreadable"),
                                    ("list", "unreadable"), ("big", "oversized"), ("closed", "unreadable"),
                                    ("../hold", "unsafeId"), ("/etc/passwd", "unsafeId"), ("-x", "unsafeId"), ("a" * 161, "unsafeId")):
            with self.subTest(identifier=identifier): self.assertEqual(self.problem(identifier), problem)
        limit = json.dumps({"id": "exact"}).encode()
        self.write("exact", limit + b" " * (views.RECORD_LIMIT - len(limit)))
        self.assertEqual(views.entry(None, "exact", directory=self.directory)["entry"], {"id": "exact"})

    def test_the_hold_is_its_words_none_or_why_it_cannot_be_read(self):
        read = lambda: views.hold(None, directory=self.directory)
        self.assertEqual(read(), {"schemaVersion": views.SCHEMA, "held": None, "error": None})
        self.assertEqual(views.lines("hold", read()), ["not held"])
        (self.directory / "hold").write_text("for the owner: a key\n")
        self.assertEqual(read(), {"schemaVersion": views.SCHEMA, "held": "for the owner: a key", "error": None})
        self.assertEqual(views.lines("hold", read()), ["held: for the owner: a key"])
        (self.directory / "hold").unlink()
        (self.directory / "hold").mkdir()
        self.assertEqual((read()["held"], read()["error"]), (None, "notAFile"))
        self.assertEqual(views.lines("hold", read()), ["the hold could not be read: notAFile"])

    def test_an_entry_put_first_is_the_first_pending_one(self):
        waiting = [{"id": "old", "state": "queued", "submitted": 1}, {"id": "moved", "state": "queued", "submitted": 2, "front": True},
                   {"id": "t", "state": "testing", "submitted": 3}]
        self.assertEqual(views.testing_order({"waiting": waiting}), {"testing": ["t"], "pending": ["moved", "old"]})

    def test_the_snapshot_and_queue_views_classify_a_gate_only_entry_as_testing_and_keep_the_core_order(self):
        waiting = [{"id": "p1", "state": "queued", "submitted": 30}, {"id": "g1", "state": "queued", "submitted": 40},
                   {"id": "p2", "state": "queued", "submitted": 10}, {"id": "t1", "state": "passed", "submitted": 50}]
        state = {"waiting": waiting, "round": {"entries": [], "gates": {"stacked": {"entries": ["g1"]}}}}
        order = {"testing": ["g1", "t1"], "pending": ["p2", "p1"]}
        self.assertEqual(views.testing_order(state), order)
        with patch("queuekeeper.merge_queue.snapshot", return_value=state):
            found = views.snapshot(self.directory)
        self.assertEqual({key: found[key] for key in order}, order)
