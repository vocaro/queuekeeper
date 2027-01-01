"""The dashboard feature (queuekeeper_dashboard): its panels' data, its server and its command.

The page's scripts are not run here: test_the_page_and_every_panel_script_are_served checks that they are served,
and the page itself is checked in a browser."""
import http.client
import http.server
import io
import json
import os
import re
import ssl
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from test_support import farm as farm_fixture
from queuekeeper import cli, events, health, host_health, landing_estimate, lane_timing, plugins, merge_queue as mq, queue_logs, readings, resources, round_feed, trends, views, visibility
from queuekeeper import __version__ as queuekeeper_version
from queuekeeper_dashboard import admission_ids, panels, server
from queuekeeper_dashboard.panels import activity, farm, history, home, logs
from queuekeeper_sections import flow as flows, overview, panes, queue, registry, repository, sources

READ_DEVICES = sources.read_devices
READ_DETAIL = readings.read_detail  # the core's reading of each Mac's condition, which views.macs reads
from test_support import queue as test_merge_queue

HOSTS = {"schemaVersion": 1, "hosts": [
    {"name": "this Mac (desk)", "role": "here", "state": "observed", "reasons": [], "limits": {"slots": 3, "slotsMax": 7},
     "slots": [{"slot": 0, "holder": "a"}, {"slot": 1, "holder": "b"}, {"slot": 2, "holder": None}],
     "holders": [{"identity": "holder-1", "label": "project gate", "heldSeconds": 90.0, "slots": [0], "wholeHost": True, "exclusive": False}],
     "waiters": [{"identity": "place-1", "request": "request-1", "label": "other unit", "waitedSeconds": 12.5, "reason": "every slot is busy"}]},
    {"name": "build", "role": "second", "state": "unknown", "reasons": ["ssh could not reach build"]}]}


GB = 1024 ** 3
LOADS = {"here": {"cpuBusy": 68.0, "busyLimit": 75.0, "load": 3.2, "memory": "normal", "screen": "locked", "error": None}}


def failing(error):
    """A reader for views.macs that fails with error, as a Mac that cannot be read does."""
    def read(): raise error
    return read


from test_support.dashboard import Fixture




class PublicAdmissionIDs(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "ids.json"
        patcher = patch.object(admission_ids, "path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_readable_names_are_persistent_collision_checked_and_follow_requests_into_running(self):
        reading = {"hosts": [{"role": "here", "waiters": [
            {"identity": "place", "label": "Fix share sheet (#42)", "slug": "issue-42-fix-share-sheet"}]}]}
        with patch.object(admission_ids.secrets, "randbelow", return_value=7318):
            first = admission_ids.names_for(reading)
        self.assertEqual(first["place"], "qk7318-issue-42-fix-share-sheet")
        reading["hosts"][0]["waiters"][0]["request"] = "request"
        names = admission_ids.names_for(reading)
        self.assertEqual(names["request"], first["place"])
        reading["hosts"][0] = {"role": "here", "holders": [{"identity": "request", "label": "changed metadata"}]}
        self.assertEqual(admission_ids.names_for(reading)["request"], first["place"])
        reading["hosts"][0]["holders"].append({"identity": "different", "label": "Fix share sheet (#42)",
                                              "slug": "issue-42-fix-share-sheet"})
        with patch.object(admission_ids.secrets, "randbelow", side_effect=[7318, 7319]):
            names = admission_ids.names_for(reading)
        self.assertEqual(names["different"], "qk7319-issue-42-fix-share-sheet")
        self.assertEqual(json.loads(self.path.read_text())["request"], first["place"])

    def test_a_name_is_the_slug_the_macs_view_gives(self):
        self.assertEqual(admission_ids.slug({"slug": "exampleproject-xcodebuild-build"}), "exampleproject-xcodebuild-build")
        self.assertEqual(admission_ids.slug({"label": "unnamed"}), "work")

    def test_friendly_and_legacy_links_resolve_to_the_same_live_admission(self):
        names = {"request-1": "qk7318-project-tests", "place-1": "qk7318-project-tests"}
        for identifier in ("request-1", "place-1", "qk7318-project-tests"):
            detail = farm.admission(HOSTS, "here", identifier, names)
            self.assertEqual((detail["id"], detail["state"]), ("qk7318-project-tests", "waiting"))
        self.assertEqual(farm.host(HOSTS["hosts"][0], names)["waiters"][0]["id"], "qk7318-project-tests")


class AdmissionDetails(unittest.TestCase):
    def setUp(self):
        names = patch.object(admission_ids, "names_for", return_value={})
        names.start()
        self.addCleanup(names.stop)

    def test_detail_preserves_recorded_wait_reason_and_origin_while_list_shows_ids(self):
        reading = json.loads(json.dumps(HOSTS))
        waiter = reading["hosts"][0]["waiters"][0]
        waiter.update(pid=42, origin={"repository": "project", "branch": "codex/fix",
                                    "requester": "merge-queue", "queue": "round 521"},
                      reason="it waits behind a whole-host lane holding the host: another gate", secret="not a detail field")
        observed = sources.Fleet(reading, 123.0, None, {}, None)
        with patch.object(sources.Live, "fleet", return_value=observed):
            found = farm.data(None, {"host": "here", "admission": "request-1"})
            listing = farm.data(None, {})
        self.assertEqual(listing["hosts"][0]["waiters"][0]["id"], "request-1")
        self.assertNotIn("admission", listing)
        detail = found["admission"]
        self.assertEqual((detail["id"], detail["identity"], detail["state"]), ("request-1", "place-1", "waiting"))
        self.assertEqual(detail["reason"], waiter["reason"])
        self.assertEqual(detail["origin"]["branch"], "codex/fix")
        self.assertEqual(detail["pid"], 42)
        shown = farm.admission_words(detail)
        self.assertIn("merge-queue", str(shown["facts"]))
        self.assertIn("round 521", str(shown["facts"]))
        self.assertNotIn("secret", detail)

    def test_a_request_link_keeps_working_when_it_moves_from_waiting_to_running(self):
        reading = json.loads(json.dumps(HOSTS))
        host = reading["hosts"][0]
        host["waiters"] = []
        host["holders"].append({"identity": "request-1", "label": "other unit", "heldSeconds": 5, "slots": [0]})
        found = farm.admission(reading, "here", "request-1")
        self.assertEqual((found["state"], found["label"], found["heldSeconds"]), ("running", "other unit", 5))
        self.assertEqual(farm.host(host)["holders"][-1]["id"], "request-1")

    def test_a_missing_request_or_wrong_host_never_resolves_to_another_request(self):
        for role, identifier in (("second", "request-1"), ("here", "finished"), ("here", "../hold")):
            with self.subTest(role=role, identifier=identifier):
                self.assertEqual(farm.admission(HOSTS, role, identifier), {"id": identifier, "state": "missing"})
        self.assertEqual(farm.admission(None, "here", "request-1")["state"], "missing")


class QueueDetails(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repository = type("Repository", (), {"name": "project", "root": Path(self.directory.name),
                                                  "directory": Path(self.directory.name)})()
        (self.repository.directory / "entries").mkdir()

    def test_farm_can_link_a_guest_without_job_labels_only_to_the_matching_dispatch(self):
        guest = {"id": "a" * 32, "dispatch": "b" * 32, "parentId": "hardware", "state": "running"}
        gate = {"lane": "gate", "log": "/logs/exact.log", "isolation": {"attempt": guest["id"], "parentId": "hardware"}}
        state = {"round": {"round": "attempt-round", "gates": {"batch": gate}}}
        with patch.object(sources, "view", return_value=state):
            detail = {"guest": guest}
            farm.guest_gate(detail, {"reader": self.repository})
            self.assertEqual(detail["gate"]["log"], "exact.log")
            self.assertEqual(detail["job"]["repository"], "reader")
            other = {"guest": {**guest, "parentId": "different"}}
            farm.guest_gate(other, {"reader": self.repository})
            self.assertNotIn("gate", other)

    def test_one_receipt_survives_disposal_in_entry_activity_log_and_timeline(self):
        from test_support.environment_views import receipt
        row = receipt(status=1)
        entry = {"id": "qk1234-reader", "state": "failed", "environmentAttempts": [row]}
        detail = queue.detail(self.repository, {"entry": entry["id"]}, {"recent": [entry]})
        name = Path(row["log"]).name
        self.assertEqual(detail["facts"][-1]["link"]["log"], name)
        self.assertNotIn("secret", json.dumps(detail))
        now = time.time()
        journal = [{"kind": "round.began", "time": now - 100, "round": "r"},
                   {"kind": "gate.ended", "round": "r", "time": now, "status": 1, "seconds": 94, "lane": "gate",
                    "isolation": views.environment_history(entry)[0], "mac": "worker", "log": row["log"]}]
        lane = views.activity(None, journal=journal)["feed"][0]["lanes"][0]
        chip = activity.chip(lane, "reader")
        self.assertIn("on worker · generation 2", chip["label"])
        self.assertEqual(chip["link"]["log"], name)
        log = queue_logs.described(self.repository.directory, [{"name": name}], journal)[0]
        self.assertIn("Disposal confirmed", json.dumps(logs.header({"log": log})))
        runs = trends.gate_runs(journal, now)
        self.assertEqual(trends.macs(runs), ["worker"])
        self.assertIn("tests 1m 10s", json.dumps(history.runs([{**runs[0], "outcome": "failed"}], ["worker"], False)))
        journal[-1].update(status=0, isolation={**lane["isolation"], "state": "unconfirmed", "outcome": "no-verdict"})
        self.assertEqual(queue_logs.described(self.repository.directory, [{"name": name}], journal)[0]["outcome"], "unmeasured")
        self.assertFalse(trends.gate_seconds(journal))
        retry = receipt(dispatch="c", attempt="d", profileRevision=3, log="/logs/r-whole-rerun-gate.log")
        journal.append({**journal[-1], "round": "r-whole-rerun", "log": retry["log"],
                        "isolation": views.environment_history({"environmentAttempts": [retry]})[0]})
        attempts = views.activity(None, journal=journal)["feed"][0]["lanes"]
        self.assertEqual([(item["outcome"], item["log"]) for item in attempts],
                         [("unmeasured", name), ("passed", "r-whole-rerun-gate.log")])

    def test_entry_details_retain_notes_commits_and_metadata(self):
        found = {"id": "qk7318-fix-layout", "state": "testing", "subject": "Fix layout", "note": "Long explanation",
                 "branch": "codex/fix-layout", "tip": "a" * 40, "base": "b" * 40, "commits": ["a" * 40], "submitted": 1}
        detail = queue.detail(self.repository, {"entry": found["id"]}, {"waiting": [found]})
        self.assertEqual(detail["kind"], "entry")
        self.assertEqual((detail["entry"]["note"], detail["entry"]["commitList"], detail["entry"]["tip"]),
                         (found["note"], found["commits"], found["tip"]))

    def test_old_entry_details_are_read_safely_outside_the_recent_window(self):
        found = {"id": "20261113-100000-aaaaaaaa", "subject": "Old entry", "state": "landed"}
        path = self.repository.directory / "entries" / (found["id"] + ".json")
        path.write_text(json.dumps(found))
        self.assertEqual(queue.lookup(self.repository, found["id"], {}), found)
        (path.parent / "link.json").symlink_to(path)
        for identifier in ("../hold", "link", "missing", "/etc/passwd"):
            with self.subTest(identifier=identifier): self.assertIsNone(queue.lookup(self.repository, identifier, {}))

    def test_gate_details_keep_wait_reasons_and_do_not_switch_silently_to_a_new_round(self):
        gate = {"lane": "spelling", "waiting": "long admission explanation", "entries": ["qk7318-fix"], "began": 1}
        state = {"round": {"round": "round-1", "gates": {"batch": gate}},
                 "waiting": [{"id": "qk7318-fix", "state": "testing", "subject": "Fix"}]}
        detail = queue.detail(self.repository, {"gate": "batch", "round": "round-1"}, state)
        self.assertEqual(detail["gate"]["waiting"], gate["waiting"])
        self.assertEqual(detail["entries"][0]["subject"], "Fix")
        self.assertEqual(queue.detail(self.repository, {"gate": "batch", "round": "old"}, state)["kind"], "missing")


class Panels(Fixture):
    def test_registered_vm_guests_route_to_their_parent_and_keep_admission_links(self):
        from test_support.environment_views import vm_host
        remote = vm_host()
        found = views.macs(lambda: {"hosts": [remote]}, lambda: {}, previous=[])
        host = farm.host(found["hosts"][0])
        model = {"queues": [{"name": "reader", "worker": True, "waiting": 0, "testing": 3}], "moving": True,
                 "macs": [{"name": "Mac", "role": "worker", "state": "observed", "used": 3, "most": 4,
                           "gates": [{"repository": "reader", "role": "native"}]}],
                 "gates": [{"repository": "reader", "role": role, "lane": lane, "round": "r1"}
                           for role, lane in (("batch", "ui-0"), ("stacked", "ui-1"), ("third", "ui-2"), ("native", "native"))]}
        answer = farm.present({"hosts": [host], "flow": model, "deviceRecord": {"devices": [{"name": "Phone", "kind": "iphone"}]}})
        card = answer["macs"][0]
        self.assertEqual(card["slotsSaid"], "3 of 4 slots")
        self.assertEqual(card["environments"]["slots"], "2 of 2 VM slots used")
        guests = card["environments"]["profiles"][0]["guests"]
        self.assertEqual([one["status"] for one in guests], ["Running", "Cleanup quarantined"])
        mac = answer["flow"]["macs"][0]
        self.assertEqual(mac["edges"], [{"gate": "reader\nnative", "live": True}])
        self.assertEqual([one["edges"] for one in mac["children"] if one["kind"] == "guest"],
                         [[{"gate": "reader\nbatch", "live": True}], [{"gate": "reader\nstacked", "live": False}]])
        waiting = next(one for one in answer["flow"]["gates"] if one["role"] == "third")
        self.assertIn("Waiting for VM reader-ui", waiting["sub"])
        self.assertIn("VM limit is full", waiting["tip"])
        for state, doing in (("sent", "Sent to the VM's Mac"), ("checking", "Checking the original VM")):
            with self.subTest(state), patch.object(farm.views, "gate_environment", return_value={"state": state, "profile": "reader-ui"}):
                shown = farm.present({"hosts": [host], "flow": model, "deviceRecord": None})["flow"]["gates"][0]
            self.assertIn(doing, shown["sub"])
            self.assertFalse(shown["waiting"])
        self.assertEqual(len(answer["devices"]["devices"]), 1)
        link = guests[0]["link"]
        detail = farm.admission_words(farm.admission(found, link["host"], link["admission"]))
        self.assertEqual(detail["heading"], "VM guest details")
        self.assertIn("reader-ui", [fact["text"] for fact in detail["facts"]])
        lost = {**remote, "state": "unknown"}
        lost.pop("environmentInventory")
        stale = views.macs(lambda: {"hosts": [lost]}, lambda: {}, previous=views.environment_hosts(found))
        last = farm.present({"hosts": [farm.host(stale["hosts"][0])], "flow": model, "deviceRecord": None})
        stale_guests = last["macs"][0]["environments"]["profiles"][0]["guests"]
        self.assertEqual(stale_guests[1]["status"], "Last seen: Cleanup quarantined")
        self.assertFalse(any(edge["live"] for one in last["flow"]["macs"][0]["children"] for edge in one["edges"]))
        released = views.macs(lambda: {"hosts": [vm_host(states=("released", "released"))]}, lambda: {}, previous=[])
        card = farm.host_words(farm.host(released["hosts"][0]), None)
        self.assertEqual(card["environments"]["profiles"][0]["guests"], [])
        detail = farm.admission_words(farm.admission(released, link["host"], link["admission"]))
        self.assertIn("Released", [fact["text"] for fact in detail["facts"]])

    def test_the_panels_are_found_by_name_in_tab_order_with_a_script_each(self):
        self.assertEqual([(panel["name"], panel["title"]) for panel in panels.listed()],
                         [("queue", "Now"), ("farm", "Farm"), ("history", "Trends"), ("activity", "Activity"), ("logs", "Logs"), ("about", "About")])
        # Logs and About are pages reached from the others' links, not tabs of their own.
        self.assertEqual([panel["name"] for panel in panels.listed() if not panel["tab"]], ["logs", "about"])
        for name in panels.available():
            self.assertTrue((panels.FOLDER / f"{name}.js").is_file(), name)
            self.assertIn(f'QK.panel("{name}"', (panels.FOLDER / f"{name}.js").read_text())

    def test_a_panel_that_does_not_load_is_listed_with_its_fault(self):
        real = panels.load
        def load(name):
            if name == "farm": raise RuntimeError("a fault of its own")
            return real(name)
        with patch.object(panels, "load", load):
            found = {panel["name"]: panel for panel in panels.listed()}
        self.assertEqual(found["farm"]["error"], "a fault of its own")
        self.assertNotIn("error", found["queue"])

    def test_home_of_an_idle_queue_says_so_and_counts_nothing(self):
        found = home.data(self.one, {})
        self.assertEqual((found["level"], found["headline"], found["detail"]), ("idle", "Idle", "Nothing is waiting."))
        self.assertEqual(found["counts"], {"waiting": 0, "landed": 0, "cameBack": 0})

    def test_home_says_what_the_queue_is_doing(self):
        waiting = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        gates = {"batch": {"lane": "gate", "mac": "this Mac", "began": 1.0}}
        for state, expected in (
                ({"held": "for the owner, since nobody else can fix it: a key"},
                 ("danger", "Held for you", "for the owner, since nobody else can fix it: a key")),
                ({"held": "for a session, not the owner: a cause"},
                 ("danger", "Held for an agent", "for a session, not the owner: a cause")),
                ({"worker": True, "round": {"round": "r", "entries": ["a"], "gates": gates}, "waiting": waiting, "testing": ["a"]},
                 ("active", "Testing 1 entry", "The gate lane is running on this Mac. 2 more waiting.")),
                ({"worker": True, "round": {"round": "r", "entries": ["a"], "gates": {"batch": {
                    "lane": "guest", "isolation": {"state": "waiting"}}}}, "waiting": waiting[:1], "testing": ["a"]},
                 ("active", "Testing 1 entry", "The guest lane is waiting for a VM.")),
                ({"worker": True, "round": {"round": "r", "entries": ["a"], "gates": {"batch": {
                    "lane": "guest", "isolation": {"state": "preparing", "physicalHost": "studio"}}}},
                  "waiting": waiting[:1], "testing": ["a"]},
                 ("active", "Testing 1 entry", "The guest lane is running on studio.")),
                ({"worker": True, "round": {"round": "r", "entries": ["a", "b"]}, "waiting": waiting[:2], "testing": ["a", "b"]},
                 ("active", "Testing 2 entries", "Its round is starting.")),
                ({"worker": True, "waiting": waiting}, ("active", "Worker running", "3 waiting.")),
                ({"waiting": waiting}, ("warning", "3 waiting with no worker", "`qk queue resume` starts one."))):
            with self.subTest(expected=expected[1]):
                self.assertEqual(overview.headline(state, None), expected)

    def test_home_counts_the_day_and_gives_each_panels_line_what_needs_the_owner_first(self):
        self.settle("one", why="its gate failed")
        self.settle("two", mq.LANDED, landedAs="0" * 40)
        self.commit("three.txt", "three")
        self.add("three")
        self.one.state = None
        self.read_farm()
        found = home.data(self.one, {})
        self.assertEqual(found["counts"], {"waiting": 1, "landed": 1, "cameBack": 1})
        self.assertEqual([(line["panel"], line["title"]) for line in found["lines"]],
                         [("queue", "Needs you"), ("farm", "Farm"), ("history", "Last landed")])
        self.assertEqual(found["lines"][0]["text"], "1 waiting with no worker")
        self.assertEqual(found["lines"][2]["text"], "Add two.txt")

    def test_home_gives_the_last_days_trend_hour_by_hour_and_the_gates_last_passing_runs(self):
        now = 1_800_000_000.0
        at = lambda hours, kind, **fields: {"time": now - hours * 3600, "kind": kind, **fields}
        journal = [at(30, "entry.landed"), at(30, "entry.queued"),
                   at(5.5, "entry.queued"), at(5.4, "entry.queued"), at(5.2, "entry.queued"),
                   at(3.5, "entry.landed"), at(3.4, "entry.failed"), at(1.5, "entry.conflict"), at(0.5, "entry.queued"),
                   *(at(4, "gate.ended", lane="gate", status=0, seconds=seconds) for seconds in (600.4, 900, 1200)),
                   at(4, "gate.ended", lane="gate", status=1, seconds=5), at(4, "gate.ended", lane="spelling", status=0, seconds=3)]
        found = overview.trend(journal, 2, now, {"low": 900, "high": 1200})  # as views.queue gives it
        self.assertEqual([len(found[name]) for name in ("waiting", "landed", "cameBack")], [overview.HOURS] * 3)
        self.assertEqual(found["waiting"][-7:], [1, 4, 4, 2, 2, 1, 2])
        self.assertEqual(found["waiting"][:18], [1] * 18)
        self.assertEqual((sum(found["landed"]), found["landed"][20]), (1, 1))
        self.assertEqual((found["cameBack"][20], found["cameBack"][22]), (1, 1))
        self.assertEqual((found["gateSeconds"], found["medianGateSeconds"], found["p90GateSeconds"]), ([600, 900, 1200], 900, 1200))
        idle = overview.trend([], 0, now)
        self.assertEqual((idle["waiting"], idle["gateSeconds"], idle["medianGateSeconds"], idle["p90GateSeconds"]), ([0] * overview.HOURS, [], None, None))
        self.assertIn("trend", home.data(self.one, {}))

    def test_home_shows_a_panel_whose_line_fails_as_a_fault_and_keeps_the_others(self):
        with patch.object(history, "summary", side_effect=RuntimeError("no journal")):
            lines = {line["panel"]: line for line in home.data(self.one, {})["lines"]}
        self.assertEqual(lines["history"]["text"], "This panel has a fault: no journal")
        self.assertIn("farm", lines)

    def test_the_queue_panel_shows_entries_gates_and_log_names_without_paths(self):
        self.commit("a.txt", "one")
        identifier, = self.add("one")
        log = mq.Queue(self.repo).logs / "round-gate.log"
        failed = self.settle("two", why="its gate failed", log=str(log))
        state = {**mq.snapshot(self.repo), "worker": True, "round": {
            "round": "r1", "base": "b" * 40, "entries": [identifier], "bisect": None, "gates": {
                "stacked": {"lane": "gate", "mac": None, "began": 5.0},
                "batch": {"lane": "gate", "mac": "this Mac", "began": 1.0, "log": str(log), "entries": [identifier],
                          "progress": [{"phase": "building"}, {"phase": "testing"}], "waiting": "admission",
                          "waitingSince": 2.0, "stuck": "no output"}}}}
        with patch.object(self.one, "snapshot", lambda: state): found = queue.data(self.one, {})
        self.assertEqual([gate["role"] for gate in found["round"]["gates"]], ["batch", "stacked"])
        self.assertEqual(found["round"]["gates"][0], {
            "role": "batch", "name": "Current batch", "lane": "gate", "mac": "this Mac", "began": 1.0, "waiting": "admission", "waitingSince": 2.0,
            "stuck": "no output", "entries": [identifier], "log": "round-gate.log", "phase": "testing"})
        self.assertEqual((found["round"]["name"], found["worker"], found["held"]), ("r1", True, None))
        waiting, = found["waiting"]
        self.assertEqual((waiting["id"], waiting["state"], waiting["subject"], waiting["commits"]),
                         (identifier, "queued", "Add a.txt", 1))
        recent, = found["recent"]
        self.assertEqual((recent["id"], recent["state"], recent["why"], recent["log"]),
                         (failed, "failed", "its gate failed", "round-gate.log"))
        outcome, = found["actionableOutcomes"]
        self.assertEqual(outcome["recovery"]["suggestedCommands"], [["qk", "queue", "result", failed, "--json"]])
        self.assertNotIn(str(self.base), json.dumps(queue.combine([(self.one.name, found, None)])))
        self.assertNotIn(str(self.base), json.dumps(found))

    def test_the_flow_map_groups_entries_by_branch_prefix_and_puts_each_gate_on_its_mac(self):
        now = 1_800_000_000.0
        waiting = [{"id": "a", "branch": "claude/one", "state": "testing"}, {"id": "b", "branch": "claude/two", "state": "queued"},
                   {"id": "c", "branch": "codex/x", "state": "queued"}, {"id": "d", "branch": "plain", "state": "queued"},
                   {"id": "e", "branch": "ann/x"}, {"id": "f", "branch": "bob/x"}, {"id": "g", "branch": "cy/x"}]
        recent = [{"id": "old", "branch": "codex/y", "state": "failed", "settled": now - queue.NEWS - 1},
                  {"id": "new", "branch": "zed/y", "state": "conflict", "subject": "Z", "settled": now - 60},
                  {"id": "landed", "branch": "claude/z", "state": "landed", "settled": now - 10}]
        state = {"waiting": waiting, "recent": recent, "testing": ["a", "c"]}
        gates = [("batch", {"mac": "this Mac"}), ("stacked", {"mac": "build"}), ("older half", {})]
        self.assertEqual(flows.of(state, gates, sources.LIVE.fleet().reading, now)["macs"], [])  # before the first reading
        self.read_farm()
        found = flows.of(state, gates, sources.LIVE.fleet().reading, now)
        self.assertEqual(found["agents"], [
            {"name": "Claude", "waiting": 1, "testing": 1}, {"name": "ann", "waiting": 1, "testing": 0},
            {"name": "bob", "waiting": 1, "testing": 0}, {"name": "Codex", "waiting": 0, "testing": 1},
            {"name": "2 more", "waiting": 2, "testing": 0, "more": True}])
        self.assertEqual(found["macs"], [
            {"name": "this Mac (desk)", "role": "here", "state": "observed", "used": 2, "most": 7, "gates": ["batch"]},
            {"name": "build", "role": "second", "state": "unknown", "used": 0, "most": 0, "gates": ["stacked"]}])
        self.assertEqual(found["back"], {"agent": "zed", "id": "new", "subject": "Z", "state": "conflict", "settled": now - 60})
        self.assertEqual([queue.agent({"branch": branch}) for branch in ("claude/a/b", "codex/x", "ann/x", "main", "/lead", None)],
                         ["Claude", "Codex", "ann", "Person", "Person", "Person"])
        # The agent a submission recorded comes first, then the agent whose worktree it came from, then the prefix.
        self.assertEqual(queue.agent({"agent": "codex", "directory": "/r/.claude/worktrees/x", "branch": "ann/x"}), "Codex")
        self.assertEqual(queue.agent({"directory": "/r/.claude/worktrees/agent-a5", "branch": "worktree-agent-a5"}), "Claude")
        self.assertEqual(queue.agent({"directory": "/u/.codex/worktrees/de6d/r", "branch": None}), "Codex")
        self.assertEqual(queue.agent({"agent": "unknown", "directory": "/r", "branch": "ann/x"}), "ann")
        self.assertEqual(queue.agent(None), "Person")
        # The page is given an entry without where it came from, so it carries whose it is, which every repository's
        # flow map reads.
        shown = queue.entry({"id": "x", "agent": "claude", "directory": "/r", "branch": "worktree-agent-a5"})
        self.assertEqual((shown["by"], "directory" in shown, queue.agent(shown)), ("Claude", False, "Claude"))
        self.assertEqual(queue.data(self.one, {})["flow"]["agents"], [])

    def test_an_entry_carries_its_session_and_when_it_may_land_by_the_clock(self):
        known = {"low": 60.4, "high": 300, "rounds": 1, "basis": ["the running round has run 10s"]}
        # When it may land is the queue view's (views.landing), by the clock when the view was read.
        waiting = lambda estimate, **fields: {"id": "x", **fields, "landingEstimate": estimate, "landing": views.landing(estimate, 1000.0)}
        shown = queue.entry(waiting(known, agentSession="s1"))
        self.assertEqual((shown["session"], shown["landing"]),
                         ("s1", {"from": 1060, "to": 1300, "rounds": 1, "basis": known["basis"]}))
        unknown = queue.entry(waiting({"unknown": "the queue is held"}))
        self.assertEqual((unknown["landing"], "session" in unknown), ({"unknown": "the queue is held", "brief": "can't tell yet"}, False))
        # A settled entry, and one an older Queuekeeper queued, has neither.
        plain = queue.entry({"id": "x", "state": "landed"})
        self.assertEqual({"session", "landing"} & set(plain), set())
        # An entry's own page is given both.
        found = {**waiting(known, agentSession="s1"), "commits": []}
        detail = queue.detail(self.one, {"entry": "x"}, {"waiting": [found]})["entry"]
        self.assertEqual((detail["session"], detail["landing"]["to"]), ("s1", 1300))

    def test_each_mac_is_drawn_by_its_kind_which_a_battery_tells_and_a_model_alone_does_not(self):
        from queuekeeper import offload_host
        battery = '+-o AppleSmartBattery\n    {\n      "BatteryInstalled" = Yes\n'
        cases = [("MacBookPro18,2", None, "laptop"), ("Mac17,6", battery, "laptop"), ("Mac14,13", "", "desktop"),
                 ("Mac14,13", None, "unknown"), ("", battery, "unknown")]
        for model, found, kind in cases:
            # A reading not given is read, and here cannot be.
            with self.subTest(model=model, battery=found), patch.object(offload_host, "output", return_value=None):
                self.assertEqual(offload_host.hardware(model, found)["kind"], kind)
        # What the Farm tab draws: laptop or desktop, and other for unknown or for a Mac that did not say.
        self.assertEqual([host_health.hardware(found)["kind"] for found in ({"kind": "laptop", "model": "Mac17,6"},
                          {"kind": "unknown"}, None)], ["laptop", "other", "other"])
        self.assertEqual(host_health.condition({"hardware": {"kind": "desktop", "model": "Mac14,13"}}, {})["hardware"],
                         {"kind": "desktop", "model": "Mac14,13"})
        # Each kind's icon is served, and carries its CC BY 4.0 credit.
        for kind in ("laptop", "desktop", "iphone", "ipad", "other"):
            icon = server.STATIC / f"device-{kind}.svg"
            self.assertTrue(icon.read_text().startswith("<!--") and "CC BY 4.0" in icon.read_text().splitlines()[0], kind)

    def test_queue_includes_the_overview_and_the_queues_health(self):
        self.settle("human-readable", why="gate failed")
        found = queue.data(self.one, {})
        self.assertEqual(found["overview"]["counts"]["cameBack"], 1)
        # The queue's health is `qk queue health`'s verdict, and before the farm's first reading the Macs are unknown,
        # never well (queuekeeper.health).
        with patch.dict(sources.LIVE._state, {"detail": {}, "devices": None}):
            verdict = queue.data(self.one, {})["health"]
        self.assertEqual([sign["name"] for sign in verdict["signs"]], ["progress", "pace", "macs", "devices", "cameBack"])
        self.assertEqual(verdict["signs"][2]["level"], "unknown")
        self.assertNotIn(verdict["verdict"], ("good", "quiet"))


    def test_the_queue_panels_line_on_home_is_what_needs_the_owner(self):
        self.assertIsNone(queue.summary(self.one))
        self.settle("one", why="its gate failed")
        self.assertEqual(queue.summary(self.one)["text"], "1 entry came back within the hour")
        self.commit("b.txt", "two")
        self.add("two")
        self.one.state = None
        self.assertEqual(queue.summary(self.one)["text"], "1 waiting with no worker")
        mq.Queue(self.repo).hold("for a test")
        self.one.state = None
        self.assertEqual(queue.summary(self.one), {"title": "Needs you", "text": "The queue is held for a test",
                                                   "level": "danger"})

    def test_an_entry_that_came_back_long_ago_is_no_longer_news(self):
        self.settle("one", why="its gate failed")
        with patch.object(queue.time, "time", return_value=time.time() + queue.NEWS + 1):
            self.assertIsNone(queue.summary(self.one))

    def test_the_farm_answers_at_once_and_reads_in_the_background(self):
        first = farm.data(self.one, {})
        self.assertEqual((first["hosts"], first["readAt"]), (None, None))
        self.read_farm()
        found = farm.data(self.one, {})
        here, second = found["hosts"]
        self.assertEqual(here["slots"], {"used": 2, "guaranteed": 3, "most": 7})
        self.assertEqual(here["holders"], [{"id": "holder-1", "label": "project gate", "heldSeconds": 90.0, "project": None, "slots": 1,
                                           "wholeHost": True, "exclusive": False}])
        self.assertEqual(here["waiters"], [{"id": "request-1", "label": "other unit", "waitedSeconds": 12.5, "project": None,
                                           "reason": "every slot is busy", "brief": "every slot is busy"}])
        self.assertEqual((second["state"], second["reasons"]), ("unknown", ["ssh could not reach build"]))
        # The tab's flow map is the repository's queue, and an admission's own page has none.
        self.assertEqual([one["name"] for one in found["flow"]["queues"]], [self.one.name])
        self.assertIsNone(farm.data(self.one, {"admission": "request-1"})["flow"])
        self.assertEqual((here["load"], second["load"]), (LOADS["here"], None))
        self.assertEqual(farm.summary(self.one), {
            "title": "Farm", "level": "warning",
            "text": "1 Mac read, 2 of 7 slots in use, 1 waiting; this Mac (desk) has its screen locked; "
                    "build could not be read"})

    def test_each_slot_names_the_project_holding_it(self):
        reading = {"hosts": [
            {"name": "this Mac", "role": "here", "state": "observed", "limits": {"slots": 2, "slotsMax": 3},
             "slots": [{"slot": 0, "guaranteed": True, "holder": "a"}, {"slot": 1, "guaranteed": True, "holder": "b"},
                       {"slot": 2, "guaranteed": False, "holder": None}],
             "holders": [{"identity": "a", "slots": [0], "origin": {"repository": "ExampleLibrary"}},
                         {"identity": "b", "slots": [1], "origin": None}],
             "waiters": [{"identity": "w", "origin": {"repository": "queuekeeper"}}]},
            {"name": "build", "role": "build", "state": "unknown", "slots": [{"slot": 0, "holder": "z"}]}]}
        here = farm.host(reading["hosts"][0])
        self.assertEqual(here["cells"], [{"held": True, "project": "ExampleLibrary", "guaranteed": True},
                                         {"held": True, "project": None, "guaranteed": True},
                                         {"held": False, "project": None, "guaranteed": False}])
        self.assertEqual(([one["project"] for one in here["holders"]], here["waiters"][0]["project"]), (["ExampleLibrary", None], "queuekeeper"))

    def test_the_farm_says_in_its_own_words_what_the_page_draws(self):
        # The page's script decides nothing: how each Mac and device stands and every word it draws are in the answer.
        self.assertEqual((resources.waiting_brief("no Mac has 4 slots free (limit 4); and the CPU is busy"), resources.waiting_brief(None)),
                         ("no Mac has 4 slots free", ""))
        # The running work that queued exclusive work waits for is left to the whole reason (vocaro/queuekeeper#579).
        self.assertEqual(resources.waiting_brief(
            "it waits behind exclusive work queued ahead of it: bench, which needs every slot and waits for: build "
            "(since 12:56, end unknown: no lane history); check (since 13:40, usually done by 13:52)"),
            "it waits behind exclusive work queued ahead of it: bench")
        self.assertEqual([resources.admission_kind(found) for found in ({"kind": "ordinary"}, {"exclusive": True}, {"wholeHost": True}, {})],
                         ["ordinary", "exclusive", "wholeHost", None])
        busy = host_health.condition({"cpuBusy": 90, "busyLimit": 85, "load": 12.08, "memory": 2,
                                      "hardware": {"kind": "desktop", "model": "Mac14,13"}}, {"state": "locked"})
        # A Mac as farm.host gives it from the macs view: its condition and the core's judgments of it.
        host = {"name": "studio", "role": "second", "state": "observed", "reasons": [], "load": busy,
                "standing": host_health.standing("observed", busy), "holdingBack": host_health.holding_back(busy),
                "overLimit": host_health.over_limit(busy),
                "slots": {"used": 1, "guaranteed": 1, "most": 2},
                "cells": [{"held": True, "project": "alpha", "guaranteed": True}, {"held": False, "project": None, "guaranteed": False}],
                "holders": [{"id": "qk1-alpha", "label": "alpha gate", "heldSeconds": 90, "project": "alpha"}],
                "waiters": [{"id": "qk2-beta", "label": None, "waitedSeconds": None, "project": None,
                             "reason": "no Mac has 2 slots free (limit 2); and the CPU is busy",
                             "brief": resources.waiting_brief("no Mac has 2 slots free (limit 2); and the CPU is busy")}]}
        device = {"name": "iPhone", "kind": "iphone", "model": "iPhone 17 Pro", "state": "held", "owner": "release-tests",
                  "waiting": 2, "connection": "connected", "transport": "usb", "standing": "reserved"}
        found = farm.present({"hosts": [host], "readAt": 100.0, "error": None, "flow": None,
                              "deviceRecord": {"devices": [device], "checkedAt": 90.0}}, "alpha")
        mac = found["macs"][0]
        self.assertEqual((mac["standing"], mac["icon"], mac["slotsSaid"], mac["guaranteedSaid"]),
                         ("warning", {"kind": "desktop", "badge": "warning", "glyph": "!", "faded": False, "label": "desktop, warning"},
                          "1 of 2 slots", "1 always open, underlined"))
        self.assertEqual([cell["title"] for cell in mac["cells"]], ["alpha holds this slot, always open", "Free"])
        condition = mac["condition"]
        self.assertEqual(condition["gauge"], {"share": 90, "limit": 85, "over": True, "caption": "CPU busy · limit 85%"})
        self.assertEqual(condition["flags"], [{"text": "load 12.1"}, {"text": "memory warning"},
                                              {"text": "screen locked", "title": "Lanes that need an unlocked screen wait"}])
        holder, waiter = mac["holders"][0], mac["waiters"][0]
        self.assertEqual((holder["elapsed"], holder["link"]), ("1m 30s", {"to": "admission", "repository": "alpha", "host": "second", "admission": "qk1-alpha"}))
        self.assertEqual((waiter["title"], waiter["elapsed"], waiter["brief"], waiter["why"]),
                         ("Unnamed work", "–", "Waiting: No Mac has 2 slots free", host["waiters"][0]["reason"]))
        phone = found["devices"]["devices"][0]
        self.assertEqual((phone["standing"], phone["connectionSaid"], phone["reservationSaid"], phone["sub"]),
                         ("reserved", "Connected · USB", "Reserved", "iPhone 17 Pro · Owner: release-tests · 2 recorded waiters"))
        self.assertEqual(found["devices"]["checked"], ["Checked ", {"at": 90.0, "as": "ago"}])
        # Where the farm reaches a device, as `qk devices status` judges it: another Mac's cable is named, and a
        # declared device away for the settle time says what its declaration makes that.
        # Each row as the devices view gives it, its standing the core's (views.devices).
        def row(**more):
            found = {**device, "state": "released", **more}
            return farm.device_words({**found, "standing": health.device_standing(found)})
        elsewhere = row(transport="wired", mac="worker", here=False)
        self.assertEqual((elsewhere["standing"], elsewhere["connectionSaid"]), ("good", "Connected · USB · on worker"))
        self.assertEqual(row(transport="wired", mac="here", here=True)["connectionSaid"], "Connected · USB")
        away = row(connection="notDetected", absence={"state": "unreachable", "absent": "offline", "since": "then",
                                                     "said": "Offline since then, which is no error"})
        self.assertEqual((away["standing"], away["connectionSaid"], away["connectionTitle"], away["icon"]["faded"], away["icon"]["badge"]),
                         ("offline", "Offline, allowed", "Offline since then, which is no error", True, None))
        orphan = row(state="orphan")
        self.assertEqual((orphan["standing"], orphan["reservationSaid"]), ("warning", "Needs recovery"))
        self.assertIn("qk devices recover", orphan["reservationTitle"])
        self.assertEqual(found["read"], ["Every project's work on each Mac. Read ", {"at": 100.0, "as": "ago"}, "."])
        self.assertEqual(farm.present({"hosts": None, "error": "no ssh", "deviceRecord": None})["macsMissing"], "no ssh")
        self.assertEqual(farm.present({"hosts": None, "deviceRecord": None})["devices"], {"reading": "Reading device reservations…"})
        # One admission's page: its facts, with what is not known left out, and why it waits.
        detail = farm.present({"hosts": [], "deviceRecord": None, "admission": {"id": "qk2-beta", "state": "waiting", "host": "studio",
                               "waitedSeconds": 75, "wholeHost": True, "admissionKind": "wholeHost", "slots": [1, 2], "stale": True, "reason": "every slot is busy"}})["admission"]
        self.assertEqual([(one["label"], one["text"]) for one in detail["facts"]],
                         [("Host", "studio"), ("Status", "Waiting"), ("Elapsed", "1m 15s"), ("Admission", "Whole host"), ("Why the whole Mac", "Unknown"),
                          ("Slots", "1, 2")])
        self.assertEqual((detail["title"], detail["waitingWhy"]["text"], detail["waitingWhy"]["stale"]),
                         ("Unnamed work", "every slot is busy", "This observation is stale."))
        # Why it takes the whole Mac and that it takes the foreground are two facts (vocaro/queuekeeper#735).
        both = farm.present({"hosts": [], "deviceRecord": None, "admission": {"id": "x", "state": "running", "exclusive": True,
                             "admissionKind": "exclusive", "slotReason": "asked for with `--exclusive`", "foreground": True}})["admission"]
        self.assertEqual([(one["label"], one["text"]) for one in both["facts"]],
                         [("Status", "Running"), ("Admission", "Exclusive"),
                          ("Why the whole Mac", "Asked for with `--exclusive`"), ("Foreground", "Taken")])
        gone = farm.present({"hosts": [], "deviceRecord": None, "admission": {"id": "x", "state": "missing"}})["admission"]
        self.assertIn("no longer in the latest farm reading", gone["missing"])

    def test_the_flow_map_says_its_order_and_which_edges_move(self):
        model = {"queues": [{"name": "quiet", "waiting": 0, "testing": 0, "held": False, "worker": True},
                            {"name": "beta", "waiting": 2, "testing": 0, "held": False, "worker": False},
                            {"name": "alpha", "waiting": 1, "testing": 1, "held": False, "worker": True}],
                 "agents": [{"name": "Claude", "waiting": 1, "testing": 1, "queues": ["alpha", "beta"]}],
                 "gates": [{"repository": "beta", "role": "batch", "name": "Current batch", "lane": "gate", "waiting": "a Mac", "round": "r2"},
                           {"repository": "alpha", "role": "batch", "name": "Current batch", "lane": "gate", "phase": "unit tests", "round": "r1"}],
                 "macs": [{"name": "studio (s.local)", "state": "observed", "used": 2, "most": 16,
                           "gates": [{"repository": "alpha", "role": "batch"}]}],
                 "back": {"agent": "Codex", "repository": "beta", "id": "qk3-b", "subject": "Fix b", "state": "conflict", "settled": 50.0},
                 "landed": 4, "moving": True}
        found = farm.flow_words(model, None)
        # The gates in their Macs' order, one waiting for a Mac last; the queues in their gates' order; idle queues share a node.
        self.assertEqual([gate["repository"] for gate in found["gates"]], ["alpha", "beta"])
        self.assertEqual([one["name"] for one in found["queues"]], ["alpha", "beta", "1 idle queue"])
        self.assertEqual([one["said"] for one in found["queues"]], ["1 waiting · 1 testing", "2 waiting, no worker", "nothing waiting"])
        self.assertEqual([edge["live"] for edge in found["agents"][0]["edges"]], [True, False])
        self.assertEqual((found["agents"][1]["name"], found["agents"][1]["said"]), ("Codex", ["conflicted ", {"at": 50.0, "as": "ago"}]))
        self.assertEqual([(gate["title"], gate["sub"], gate["live"]) for gate in found["gates"]],
                         [("alpha", "gate · unit tests", True), ("beta", "gate · waiting for a Mac", False)])
        self.assertEqual((found["macs"][0]["short"], found["macs"][0]["cells"], found["macs"][0]["edges"]),
                         ("studio", 12, [{"gate": "alpha\nbatch", "live": True}]))
        self.assertEqual((found["heads"]["queue"], found["noRoundSub"]), ("QUEUES", "starts when one arrives"))

    def test_trends_say_in_their_own_words_what_the_page_draws(self):
        # The page's script decides nothing: every word and judgment it draws is in the answer (present).
        def day(landed, came_back=0): return {"day": 0.0, "landed": landed, "cameBack": came_back, "flaky": 0,
                                              "gateShares": [1.0], "medianGateSeconds": 250}
        runs = [{"began": 100.0, "ended": 400.0, "lane": "gate", "status": 1, "mac": "studio", "log": "r-gate.log", "repository": "alpha"},
                {"began": 50.0, "ended": 90.0, "lane": "docs", "status": 0, "mac": None, "log": None, "repository": "beta"}]
        totals = lambda landed: {"landed": landed, "cameBack": 0, "flaky": 0, "rounds": landed, "medianGateSeconds": None}
        row = lambda name, today, yesterday: {"name": name, "today": today, "yesterday": yesterday, "busyness": trends.busyness(today),
                                              "landedChange": trends.change(today["landed"], yesterday["landed"], "more")}
        # The judgments are the core's (trends.judged), as the trends view gives them.
        answer = trends.judged({"daily": [day(2, 1)] * 7 + [day(4)] * 7, "gates": runs, "gateSeconds": [240, 250, 260],
                  "landings": [{"day": 0.0, "hours": [1] + [0] * 23}], "fewest": 5,
                  "baselines": [{"lane": "gate", "runs": [[10, 60], [30, 62]], "baseline": None, "fail": "+2m", "failSeconds": None,
                                 "minSamples": 5, "staleSince": 20, "countedFrom": 30}],
                  "repositories": [row("quiet", totals(0), totals(0)), {"name": "gone", "error": "no queue"},
                                   row("busy", totals(3), totals(1))]})
        found = history.present(answer, {"span": "7"}, several=True)
        period = found["period"]
        self.assertEqual((period["heading"], period["spans"]), ("Over the last 7 days", [7, 30]))
        landed = period["numbers"][0]
        self.assertEqual((landed["label"], landed["value"], landed["caption"]), ("Landed per day", "4", "28 in all"))
        self.assertEqual(landed["change"], {"text": "▲ 2", "tone": "good", "title": "Against the 7 days before"})
        self.assertEqual((period["numbers"][1]["value"], period["numbers"][1]["change"]["tone"]), ("0%", "good"))
        self.assertEqual(period["numbers"][2]["caption"], "of each repository's usual")
        self.assertEqual(history.present(answer, {"span": "30"})["period"]["heading"], "Over the last 30 days")
        self.assertEqual(history.present(answer, {"span": "x"})["period"]["span"], 7)
        # Lane runs: the Macs in order, and each run's ending, tone and words.
        self.assertEqual(found["runs"]["macs"], ["this Mac", "studio"])
        failed, docs = found["runs"]["rows"]
        self.assertEqual((failed["outcome"], failed["tone"], failed["main"], docs["mac"], docs["main"]), ("failed", "danger", True, "this Mac", False))
        self.assertEqual(failed["title"], ["alpha · ", "gate exited 1 · 5m 0s · ended ", {"at": 400.0, "as": "clock"}])
        self.assertEqual(found["runs"]["label"], "2 lane runs today on 2 Macs")
        self.assertEqual((found["durations"]["said"], found["durations"]["note"]), ("median 4m 10s", "Last 3 passing runs"))
        self.assertEqual(found["landings"][0]["titles"][:2], ["1 landed, 00:00", "0 landed, 01:00"])
        # A lane's baseline: the runs it counts, and why it has none yet.
        lane = found["lanes"][0]
        self.assertEqual([point["counted"] for point in lane["points"]], [False, True])
        self.assertEqual(lane["said"], {"none": "Too few passing runs for a baseline: 1 of 5 since it was marked stale"})
        self.assertEqual(lane["failing"], {"pending": "+2m after 5 runs", "title": "Applies once the baseline has 5 runs"})
        # Repositories: one that cannot be read first, then the busiest.
        self.assertEqual([row["name"] for row in found["repositories"]], ["gone", "busy", "quiet"])
        self.assertEqual(found["repositories"][0]["said"], "Cannot be read: no queue")
        self.assertEqual((found["repositories"][1]["landedChange"]["text"], found["repositories"][2]["landedChange"]["text"]), ("▲ 2", "same"))

    def test_history_compares_with_yesterday_and_charts_lane_runs_landings_and_gate_times(self):
        now = time.mktime((2026, 11, 16, 15, 0, 0, 0, 0, -1))
        today, yesterday = trends.midnight(now), trends.midnight(now) - 86400 + 3600
        journal = [{"kind": "entry.queued", "time": today - 3 * 86400},
                   {"kind": "entry.landed", "time": yesterday + 3600},  # 02:00 yesterday
                   {"kind": "entry.landed", "time": yesterday + 20 * 3600},  # 21:00 yesterday, after this time of day
                   {"kind": "test.flaky", "time": yesterday + 3600},
                   {"kind": "gate.ended", "lane": "gate", "status": 0, "seconds": 600, "time": yesterday + 7200},
                   {"kind": "entry.landed", "time": today + 9 * 3600 + 60},
                   {"kind": "gate.ended", "lane": "gate", "status": 0, "seconds": 900, "time": today + 3600, "round": "r1",
                    "mac": "the second Mac (worker)", "log": "/x/logs/r1-gate.log"},
                   {"kind": "gate.ended", "lane": "gate", "status": 3, "seconds": 300, "time": today + 7200, "mac": "this Mac (desk)"},
                   {"kind": "gate.ended", "lane": "spelling", "status": 0, "time": today + 7300}]
        self.assertEqual((trends.totals(journal, now)["landed"], trends.totals(journal, now - 86400)["landed"],
                          trends.totals(journal, now - 86400)["flaky"]), (1, 1, 1))
        with patch.object(trends.farm, "read", return_value=[{"ssh": "worker", "name": "studio"}]):
            runs = trends.gate_runs(journal, now)
        self.assertEqual(runs, [
            {"began": today + 2700, "ended": today + 3600, "lane": "gate", "status": 0, "mac": "studio", "round": "r1", "log": "r1-gate.log"},
            {"began": today + 6900, "ended": today + 7200, "lane": "gate", "status": 3, "mac": None, "round": None, "log": None}])
        days = trends.landings(journal, now)
        # The journal began three days ago, so the days before it are left out.
        self.assertEqual([day["day"] for day in days], [trends.midnight(today - back * 86400 + 3600) for back in (3, 2, 1, 0)])
        self.assertEqual((days[-2]["hours"][2], days[-2]["hours"][21], days[-1]["hours"][9], sum(days[0]["hours"])), (1, 1, 1, 0))
        self.assertEqual(trends.gate_seconds(journal), [600, 900])
        self.assertEqual([trends.mac_name(said, {"worker": "studio"}) for said in
                          ("this Mac (desk)", "the second Mac (worker)", "studio", "", None)], [None, "studio", "studio", None, None])
        self.assertEqual(set(history.data(self.one, {})) >= {"today", "yesterday", "gates", "landings", "gateSeconds"}, True)

    def test_the_queue_says_what_is_open_and_needs_someone_most_pressing_first(self):
        now = 10_000_000.0
        state = {"held": "for the owner: the gate timed out twice", "worker": False,
                 "waiting": [{"id": "qk3-b", "branch": "b", "submitted": now - 60}],
                 "round": {"gates": {"batch": {"lane": "gate", "stuck": "its log has not grown for 20m", "log": "/q/logs/r-gate.log"}}},
                 "recent": [{"id": "qk1-a", "branch": "a", "state": "failed", "settled": now - 600, "subject": "Add a", "why": "its gate failed",
                             "log": "/q/logs/r1-gate.log"},
                            {"id": "qk2-b", "branch": "b", "state": "conflict", "settled": now - 300},  # queued again as qk3-b
                            {"id": "qk0-c", "branch": "c", "state": "failed", "settled": now - 2 * health.OPEN},  # too long ago
                            {"id": "qk4-d", "branch": "d", "state": "landed", "settled": now - 100}]}
        journal = [{"kind": "test.flaky", "time": now - 50, "test": "t.T.test_x", "issue": "https://x/issues/7"},
                   {"kind": "test.flaky", "time": now - 2 * health.OPEN, "test": "t.T.test_old"}]
        found = health.attention(state, journal, now)
        self.assertEqual([(one["level"], one["title"]) for one in found],
                         [("danger", "Held"), ("warning", "No worker"), ("warning", "Stuck"), ("warning", "Came back"), ("notice", "Flaky")])
        back = found[3]
        self.assertEqual((back["entry"], back["log"], back["text"], back["reason"], back["detail"]),
                         ("qk1-a", "r1-gate.log", "Add a", "Its gate failed.", "its gate failed"))
        # A long reason is cut to its first clause; the whole of it stays as the detail.
        self.assertEqual(health.reason("the queue's lanes fail on this commit on top of origin/main: fix it and add it again. While gate ran"),
                         "The queue's lanes fail on this commit on top of origin/main.")
        # A hold's keeps the cause, and leaves out whom it is for and who resumes the queue.
        for kind in (mq.OWNER, mq.SESSION):
            self.assertEqual(health.held_reason(mq.worded(kind, "gate could not start on studio: no such file. Its command never ran")),
                             "Gate could not start on studio: no such file.")
        self.assertEqual(health.held_reason("for the owner: inspect Mac"), "Inspect Mac.")
        self.assertEqual((found[2]["log"], found[4]["issue"], found[4]["text"]), ("r-gate.log", "https://x/issues/7", "t.T.test_x"))
        self.assertEqual(health.attention({}, [], now), [])
        # A closure, which refuses every landing until it lapses (vocaro/queuekeeper#286), says when that is.
        closed = health.attention({"closed": {"by": "a session", "why": "a move", "at": now - 60, "until": now + 3540}}, [], now)
        self.assertEqual([(one["level"], one["title"]) for one in closed], [("warning", "Closed")])
        self.assertIn("Closed to new entries by a session: a move. It reopens by itself at ", closed[0]["text"])

    def test_a_mac_short_of_memory_makes_the_farms_line_a_warning(self):
        short = {"here": {**LOADS["here"], "health": "this Mac is short of memory: ..."}}
        with patch.object(sources, "read_macs", lambda: views.macs(lambda: HOSTS, lambda: short)):
            self.read_farm()
        found = farm.summary(self.one)
        self.assertEqual(found["level"], "warning")
        self.assertIn("this Mac (desk) is short of memory and has its screen locked", found["text"])

    def test_whatever_holds_a_mac_back_makes_the_farms_line_a_warning_as_its_card_does(self):
        # The line once warned only of memory and Macs not read, while the card warned of a locked screen or a CPU over
        # its limit too: both now say what the macs view says holds the Mac back (host_health.holding_back).
        one = {"schemaVersion": 1, "hosts": HOSTS["hosts"][:1]}
        for condition, said in (({**LOADS["here"], "screen": "locked"}, "has its screen locked"),
                                ({**LOADS["here"], "screen": "unlocked", "cpuBusy": 80.0}, "is over its CPU limit")):
            with self.subTest(said=said), patch.object(sources, "read_macs", lambda: views.macs(lambda: one, lambda: {"here": condition})):
                sources.LIVE._state["at"] = 0.0
                self.read_farm()
                found = farm.summary(self.one)
                self.assertEqual(found["level"], "warning")
                self.assertTrue(found["text"].endswith(f"; this Mac (desk) {said}"), found["text"])
        calm = {**LOADS["here"], "screen": "unlocked"}
        with patch.object(sources, "read_macs", lambda: views.macs(lambda: one, lambda: {"here": calm})):
            sources.LIVE._state["at"] = 0.0
            self.read_farm()
        self.assertEqual(farm.summary(self.one)["level"], "plain")

    def test_a_macs_load_is_what_its_pressure_and_screen_readings_say(self):
        self.assertEqual(host_health.condition({"cpuBusy": 91.4, "busyLimit": 75, "load": 12.08, "memory": 4}, {"state": "unlocked"}),
                         {"cpuBusy": 91.4, "busyLimit": 75, "load": 12.08, "memory": "critical", "screen": "unlocked",
                          "error": None, "health": None, "shortage": None, "hardware": {"model": None, "kind": "other"}})
        self.assertEqual(host_health.condition({"cpuBusy": None, "memory": None, "busyLimit": True}, {"state": "asleep"}),
                         {"cpuBusy": None, "busyLimit": None, "load": None, "memory": None, "screen": "unknown",
                          "error": None, "health": None, "shortage": None, "hardware": {"model": None, "kind": "other"}})
        self.assertEqual(host_health.condition({"error": "no slot directory"}, None)["error"], "no slot directory")
        self.assertEqual(host_health.condition("nonsense", [])["screen"], "unknown")

    def test_both_macs_are_asked_and_one_that_cannot_be_is_given_its_reason(self):
        pressure = {"cpuBusy": 10.0, "busyLimit": 75.0, "load": 1.0, "memory": 1}
        healthy = {"memoryBytes": 64 * GB, "swapUsedBytes": 0, "swapTotalBytes": 0, "largest": []}
        swapping = {**healthy, "swapUsedBytes": 31 * GB, "swapTotalBytes": 32 * GB,
                    "largest": [{"pid": 312, "name": "fseventsd", "residentBytes": 34 * GB, "seconds": 15 * 86400}]}
        with patch.object(readings.offload_host, "pressure", return_value=pressure), \
                patch.object(readings.offload_host, "host_health", return_value=healthy), \
                patch.object(readings.offload_host, "screen", return_value={"state": "unlocked"}), \
                farm_fixture.only("build"), \
                patch.object(readings.remote, "reading_there",
                             return_value=({**pressure, "cpuBusy": 80.0, "health": swapping}, 80.0)) as there, \
                patch.object(readings.remote, "screen_there", return_value={"state": "locked"}):
            found = READ_DETAIL()
            self.assertEqual((found["here"]["cpuBusy"], found["here"]["screen"]), (10.0, "unlocked"))
            self.assertEqual((found["build"]["cpuBusy"], found["build"]["screen"]), (80.0, "locked"))
            there.assert_called_with("build", health=True)
            self.assertIsNone(found["here"]["health"])
            self.assertIn("build is short of memory", found["build"]["health"])
            self.assertIn("`sudo killall fseventsd` on build", found["build"]["health"])
            shortage = found["build"]["shortage"]
            self.assertIsNone(shortage["swap"])  # its reading names no pressure level, as from an older toolkit
            self.assertEqual(shortage["largest"], shortage["free"])
            self.assertEqual(shortage["free"], [{"name": "fseventsd", "pid": 312, "residentBytes": 34 * GB, "seconds": 15 * 86400,
                                                 "share": 34 / 64, "outsized": True, "restarted": True}])
            self.assertIsNone(found["here"]["shortage"])
            with patch.object(readings.remote, "screen_there", side_effect=readings.remote.Unavailable("build is asleep")):
                self.assertEqual(READ_DETAIL()["build"]["error"], "build is asleep")
            with farm_fixture.only():
                self.assertEqual(list(READ_DETAIL()), ["here"])
            # Several Macs are each read, by their names in the farm, and a paused one is not.
            with farm_fixture.only(farm_fixture.mac("studio.local", "studio"), "mini",
                                   farm_fixture.mac("loaned", state="paused")):
                self.assertEqual(list(READ_DETAIL()), ["here", "studio", "mini"])
                there.assert_called_with("mini", health=True)

    def test_a_load_that_cannot_be_read_leaves_the_slots_and_the_last_load_shown(self):
        self.read_farm()
        sources.LIVE._state["at"] = 0.0
        with patch.object(sources, "read_macs", lambda: views.macs(lambda: HOSTS, failing(RuntimeError("no ioreg")))):
            self.read_farm()
        found = farm.data(self.one, {})
        self.assertIsNone(found["error"])
        self.assertEqual(found["hosts"][0]["load"], LOADS["here"])

    def test_a_farm_that_cannot_be_read_says_why_and_keeps_its_last_reading(self):
        self.read_farm()
        sources.LIVE._state["at"] = 0.0
        with patch.object(sources, "read_macs", lambda: views.macs(failing(RuntimeError("no slot directory")), lambda: dict(LOADS))):
            self.read_farm()
        found = farm.data(self.one, {})
        self.assertEqual(found["error"], "no slot directory")
        self.assertEqual(len(found["hosts"]), 2)

    def test_a_paused_macs_card_tells_an_offline_mac_from_a_lost_one(self):
        for state, said, standing, badge, faded in (("offline", "Offline · paused", "offline", None, True),
                                                    ("unknown", "Paused · not read", "bad", "bad", True),
                                                    ("observed", "Paused", "good", "good", False)):
            with self.subTest(state=state):
                card = farm.host_words(farm.host({"name": "build", "role": "build", "state": state, "paused": True,
                                                  "standing": standing, "reasons": ["build did not answer"]}), None)
                self.assertEqual((card["stateSaid"], card["icon"]["badge"], card["icon"]["faded"]), (said, badge, faded))

    def test_the_farm_is_read_at_most_once_while_a_reading_is_fresh(self):
        count = []
        with patch.object(sources, "read_macs", lambda: views.macs(lambda: count.append(1) or HOSTS, lambda: dict(LOADS))):
            for _ in range(5): self.read_farm()
        self.assertEqual(len(count), 1)

    def test_logs_lists_the_queues_logs_newest_first_with_the_workers_first(self):
        queue_ = mq.Queue(self.repo)
        for number, name in enumerate(("old.log", "new.log")):
            (queue_.logs / name).write_text("x" * (number + 1))
            os.utime(queue_.logs / name, (1000 + number, 1000 + number))
        (queue_.logs / ".hidden").write_text("x")
        (queue_.logs / "folder").mkdir()
        os.symlink("/etc/hosts", queue_.logs / "link.log")
        (queue_.directory / "worker.log").write_text("worker")
        found = logs.data(self.one, {})["logs"]
        self.assertEqual([(log["name"], log["size"]) for log in found], [("worker.log", 6), ("new.log", 2), ("old.log", 1)])

    def test_a_log_is_read_from_its_tail_and_then_from_where_the_last_chunk_ended(self):
        path = mq.Queue(self.repo).logs / "gate.log"
        path.write_text("a" * (queue_logs.TAIL + queue_logs.BACK + 10) + "END\n")  # a line too long to start the tail at its start
        first = logs.data(self.one, {"name": "gate.log"})
        self.assertEqual((first["offset"], first["next"], first["size"]), (queue_logs.BACK + 14, path.stat().st_size, path.stat().st_size))
        self.assertTrue(first["text"].endswith("END\n"))
        with path.open("a") as log: log.write("more\n")
        second = logs.data(self.one, {"name": "gate.log", "offset": str(first["next"])})
        self.assertEqual((second["text"], second["offset"]), ("more\n", first["next"]))
        self.assertEqual(logs.data(self.one, {"name": "gate.log", "offset": "999999999"})["text"], "")
        self.assertEqual(len(logs.data(self.one, {"name": "gate.log", "offset": "0"})["text"]), min(queue_logs.CHUNK, queue_logs.TAIL + queue_logs.BACK + 19))

    def test_a_logs_name_and_the_journal_say_its_round_commit_lane_and_how_it_ended(self):
        queue_ = mq.Queue(self.repo)
        round_ = "20261116-212941-9f43197f"
        passed = "  queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.9s: OK (command exit 0)\n"
        failed = "queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.9s: FAILED: core.test_x\n"
        for lane, text in (("gate", "x\n"), ("docs", "x\n"), ("rerun-1-2", passed), ("rerun-2-1", failed)):
            (queue_.logs / f"{round_}-{lane}.log").write_text(text)
        (queue_.logs / "other.log").write_text("x")
        events.emit(queue_.directory, "gate.began", lane="gate", round=round_)
        events.emit(queue_.directory, "gate.ended", lane="gate", round=round_, status=1, seconds=1488,
                    log=str(queue_.logs / f"{round_}-gate.log"), mac="this Mac (Workstation-MacBook)")
        events.emit(queue_.directory, "gate.began", lane="docs", round=round_)
        found = {log["name"]: log for log in logs.data(self.one, {})["logs"]}
        gate = found[f"{round_}-gate.log"]
        self.assertEqual({key: gate[key] for key in ("round", "commit", "lane", "status", "seconds", "mac")},
                         {"round": "20261116-212941", "commit": "9f43197f", "lane": "gate", "status": 1, "seconds": 1488,
                          "mac": None})
        self.assertNotIn("running", gate)
        self.assertTrue(found[f"{round_}-docs.log"]["running"])
        self.assertEqual([tuple(found[f"{round_}-{lane}.log"][key] for key in ("lane", "test", "attempt", "status"))
                          for lane in ("rerun-1-2", "rerun-2-1")], [("rerun", 1, 2, 0), ("rerun", 2, 1, 1)])
        self.assertNotIn("round", found["other.log"])
        events.emit(queue_.directory, "test.flaky", test="core.test_x.T.test_y", commit="9f43197f" + "0" * 32,
                    issue="https://x/issues/9")
        events.emit(queue_.directory, "test.flaky", test="core.test_x.T.test_z", commit="1" * 40)
        chosen = logs.data(self.one, {"name": f"{round_}-gate.log"})
        self.assertEqual(chosen["log"]["status"], 1)
        self.assertEqual(sorted(log["name"] for log in chosen["reruns"]), [f"{round_}-rerun-1-2.log", f"{round_}-rerun-2-1.log"])
        self.assertEqual(chosen["flaky"], {"core.test_x.T.test_y": "https://x/issues/9"})
        self.assertEqual(chosen["path"], str(queue_.logs / f"{round_}-gate.log"))

    def test_a_logs_index_says_where_its_failures_suites_heartbeats_and_summary_are(self):
        lines = ["progress: here", "== core.test_a.A[1]: OK (2 tests, 0.1s)", "test_one (core.test_a.A.test_one) ... ok",
                 "remote: heartbeat 2026-11-17T06:57:51Z: gate on worker, 5m 00s in",
                 "== core.test_b.B[1]: FAILED (failures=1) (3 tests, 31.1s)",
                 "FAIL: test_two (core.test_b.B.test_two)", "-" * 70, "Traceback (most recent call last):",
                 '  File "x.py", line 3, in test_two', "AssertionError: Lists differ: [] != [1]", "",
                 "ERROR: test_three (core.test_b.B.test_three)", "Traceback (most recent call last):", "KeyError: 'x'",
                 "queuekeeper unittest: 5 tests (0 skipped) in 2 processes, 8 at a time, 1.5s: FAILED: core.test_b.B[1]"]
        start = lambda number: len("\n".join(lines[:number - 1])) + 1  # where line number starts
        path = mq.Queue(self.repo).logs / "gate.log"
        path.write_text("\n".join(lines) + "\n")
        found = logs.data(self.one, {"name": "gate.log", "find": "TEST_TWO"})
        index = found["index"]
        self.assertEqual((index["lines"], index["size"], found["line"], found["offset"]), (len(lines), path.stat().st_size, 1, 0))
        self.assertEqual(index["failures"], [
            {"test": "core.test_b.B.test_two", "line": 6, "offset": start(6), "reason": "AssertionError: Lists differ: [] != [1]"},
            {"test": "core.test_b.B.test_three", "line": 12, "offset": start(12), "reason": "KeyError: 'x'"}])
        self.assertEqual(index["marks"], [[2, "pass"], [4, "beat"], [5, "failed"], [6, "fail"], [12, "fail"], [15, "summary"]])
        self.assertEqual(index["summary"], lines[-1])
        self.assertEqual(found["found"], {"text": "TEST_TWO", "lines": [[6, start(6)], [9, start(9)]], "count": 2})
        self.assertNotIn("index", logs.data(self.one, {"name": "gate.log", "known": str(index["size"])}))
        self.assertEqual(logs.data(self.one, {"name": "gate.log", "line": "12"})["line"], 1)
        before = logs.data(self.one, {"name": "gate.log", "before": str(start(12))})
        self.assertEqual((before["offset"], before["next"], before["text"]), (0, start(12), "\n".join(lines[:11]) + "\n"))
        with self.assertRaises(LookupError): logs.data(self.one, {"name": "gate.log", "line": "x"})

    def test_the_logs_say_in_their_own_words_what_the_page_draws(self):
        # The page's script decides nothing: each log's mark, the rounds and their reruns, the header, the failures and
        # each line's kind are in the answer.
        queue_ = mq.Queue(self.repo)
        round_, now = "20261116-212941-9f43197f", time.time()
        lines = ["== core.test_b.B[1]: FAILED (failures=1) (3 tests, 31.1s)", "FAIL: test_two (core.test_b.B.test_two)",
                 "Traceback (most recent call last):", "AssertionError: [] != [1]",
                 "queuekeeper unittest: 5 tests (0 skipped) in 2 processes, 8 at a time, 1.5s: FAILED: core.test_b.B[1]"]
        passed = "queuekeeper unittest: 1 tests (0 skipped) in 1 processes, 1 at a time, 0.9s: OK (command exit 0)\n"
        for lane, text in (("gate", "\n".join(lines) + "\n"), ("docs", "x\n"), ("lint", "x\n"), ("rerun-1-1", passed), ("rerun-1-2", passed)):
            (queue_.logs / f"{round_}-{lane}.log").write_text(text)
            os.utime(queue_.logs / f"{round_}-{lane}.log", (now - 600, now - 600))
        (queue_.directory / "worker.log").write_text("worker\n")
        for lane, status, seconds in (("gate", 1, 1488), ("docs", 0, 41), ("lint", 3, 2)):
            events.emit(queue_.directory, "gate.ended", lane=lane, round=round_, status=status, seconds=seconds,
                        log=str(queue_.logs / f"{round_}-{lane}.log"))
        events.emit(queue_.directory, "test.flaky", test="core.test_b.B.test_two", commit="9f43197f" + "0" * 32, issue="https://x/issues/9")
        listed = logs.data(self.one, {})
        group, = listed["browse"]["rounds"]
        self.assertEqual(([log["label"] for log in group["logs"]], group["at"]), (["gate", "docs", "lint"], time.mktime((2026, 11, 16, 21, 29, 41, 0, 0, -1))))
        gate = group["logs"][0]
        self.assertEqual((gate["mark"], gate["meta"], gate["failed"], gate["rerunSaid"]),
                         ({"tone": "warn", "glyph": "≈", "said": "failed, then passed on rerun"}, "24m 48s", True, "2 reruns of 1 test · all passed"))
        self.assertEqual([(rerun["label"], rerun["mark"]["glyph"]) for rerun in gate["reruns"]], [("rerun 1.1", "✓"), ("rerun 1.2", "✓")])
        self.assertEqual([log["mark"]["said"] for log in group["logs"][1:]], ["passed", "unmeasured"])
        self.assertEqual(([one["label"] for one in listed["browse"]["workers"]], listed["browse"]["workersSaid"]), (["worker.log"], "1 worker log"))
        self.assertEqual(listed["browse"]["lanes"][0], {"value": "gate", "text": "gate · the tests every entry must pass", "title": "the tests every entry must pass"})
        # A lane no one has described is said to belong to this project when one repository is shown, to the
        # repository that defines it, or to "these projects" when several do, never "these projects defines".
        titles = lambda logs_, several: next(one["title"] for one in logs.browse(logs_, several)["lanes"] if one["value"] == "custom")
        mine = {"name": f"{round_}-custom.log", "round": round_, "commit": "c", "lane": "custom"}
        self.assertEqual(titles([mine], False), "A lane this project defines in its queuekeeper.json")
        self.assertEqual(titles([{**mine, "repository": "a"}], True), "A lane a defines in its queuekeeper.json")
        self.assertEqual(titles([{**mine, "repository": "a"}, {**mine, "repository": "b"}], True),
                         "A lane these projects define in their queuekeeper.json")
        chosen = logs.data(self.one, {"name": f"{round_}-gate.log"})
        self.assertEqual(chosen["header"]["title"], "gate")
        self.assertEqual(chosen["header"]["mark"]["tone"], "warn")
        self.assertEqual(chosen["header"]["facts"][1:], [["Took", "24m 48s"], ["Tests", "5, 1 failed"], ["Size", "261 B, 5 lines"]])
        failure, = chosen["failures"]["items"]
        self.assertEqual((chosen["failures"]["count"], failure["go"], failure["then"], failure["flaky"]),
                         ("1 test, each passed on rerun", "Go to line 2", "2 reruns: passed every time. ", True))
        self.assertEqual(failure["recorded"], {"issue": {"text": "issue 9", "link": {"to": "url", "url": "https://x/issues/9"}}})
        self.assertEqual(chosen["kinds"], [["suite-bad", "failed", 1], ["fail", "failed", 1], ["trace", "failed", 2], ["summary", None, 1]])
        self.assertIsNone(chosen["overview"])
        self.assertTrue(chosen["note"].endswith(", up to date"))
        self.assertNotIn("carry", chosen)
        # A stretch that starts after a traceback began goes on from it.
        middle = logs.data(self.one, {"name": f"{round_}-gate.log", "offset": str(len("\n".join(lines[:3])) + 1)})
        self.assertEqual(middle["kinds"], [["trace", "failed", 1], ["summary", None, 1]])
        self.assertEqual(logs.present({"logs": [], "unread": [{"repository": "x", "error": "gone"}]}, several=True)["unreadSaid"], ["x cannot be read: gone"])

    def test_a_long_log_is_read_by_whole_lines_and_from_near_a_line_asked_for(self):
        path = mq.Queue(self.repo).logs / "gate.log"
        path.write_text("".join(f"line {number:06}\n" for number in range(1, 60001)))  # 12 bytes a line
        tail = logs.data(self.one, {"name": "gate.log"})
        self.assertTrue(tail["text"].startswith("line ") and tail["text"].endswith("line 060000\n"))
        self.assertEqual(tail["line"], int(tail["text"][5:11]))
        near = logs.data(self.one, {"name": "gate.log", "line": "30000"})
        self.assertEqual(near["text"][:12], f"line {near['line']:06}\n")
        self.assertTrue(30000 - queue_logs.BACK // 12 - 1 <= near["line"] < 30000)
        self.assertTrue(near["text"].endswith("\n") and len(near["text"]) < queue_logs.CHUNK)
        after = logs.data(self.one, {"name": "gate.log", "offset": str(near["next"])})
        self.assertEqual(after["text"][:12], f"line {near['line'] + len(near['text']) // 12:06}\n")
        at = logs.data(self.one, {"name": "gate.log", "at": str(12 * 999 + 5)})
        self.assertEqual(at["text"][:12], f"line {at['line']:06}\n")
        self.assertTrue(1000 - queue_logs.BACK // 12 - 1 <= at["line"] < 1000)

    def test_only_a_log_of_the_queues_is_read_by_a_name_with_no_folder_in_it(self):
        queue_ = mq.Queue(self.repo)
        (queue_.logs / "gate.log").write_text("x")
        (queue_.directory / "hold").write_text("secret")
        os.symlink(queue_.directory / "hold", queue_.logs / "link.log")
        (queue_.logs / "folder").mkdir()
        for name in ("../hold", "/etc/hosts", "..", ".", "", ".hidden", "link.log", "folder", "missing.log",
                     "logs/gate.log", "..\\hold", "entries"):
            with self.subTest(name=name), self.assertRaises(LookupError):
                queue_logs.path_of(self.one.directory, name)
        with self.assertRaises(LookupError): logs.data(self.one, {"name": "gate.log", "offset": "x"})
        self.assertEqual(queue_logs.path_of(self.one.directory, "gate.log")[0], queue_.logs / "gate.log")

    def test_trends_give_the_days_totals_and_each_days_measures(self):
        # Every event, and the moment the panel reads them, at a time of the test's own: today's noon and the seconds
        # before it, so that neither the wall clock's steps nor midnight can move one out of its day (#222).
        directory, now = mq.Queue(self.repo).directory, trends.midnight(time.time()) + 12 * 3600
        def at(before, kind, **fields):
            with patch.object(events.time, "time", return_value=now - before):
                # One the journal did not take fails here, and not as a total that is short.
                self.assertIsNotNone(events.emit(directory, kind, **fields), kind)
        at(60, "round.began", round="r")
        for seconds in (600, 900, 1200): at(50, "gate.ended", lane="gate", status=0, seconds=seconds)
        at(40, "gate.ended", lane="gate", status=1, seconds=5)
        at(40, "gate.ended", lane="spelling", status=0, seconds=3)
        at(30, "test.flaky", test="test_x", commit="c" * 40)
        at(20, "entry.failed", entry="a", why="its gate failed")
        at(10, "entry.landed", entry="b", subject="Add b", landedAs="0123456789abcdef")
        at(3 * 86400, "entry.landed", entry="old", landedAs="f" * 40)
        at(3 * 86400, "gate.ended", lane="gate", status=0, seconds=1800)
        with patch.object(history.views.time, "time", return_value=now): found = history.data(self.one, {})
        self.assertEqual(found["today"], {"landed": 1, "cameBack": 1, "failed": 1, "conflict": 0, "removed": 0, "flaky": 1,
                                          "rounds": 1, "medianGateSeconds": 900})
        now = time.time()
        settled = trends.totals([{"time": now, "kind": kind} for kind in
                                  ("entry.landed", "entry.conflict", "entry.conflict", "entry.removed", "entry.failed")], now)
        self.assertEqual([settled[key] for key in ("landed", "failed", "conflict", "removed", "cameBack")], [1, 1, 2, 1, 3])
        # Each day from the journal's first, today last: what landed and came back, flaky tests, and each passing
        # gate as a share of the median of every passing gate over the period (1050 s of 600, 900, 1200 and 1800).
        days = found["daily"]
        self.assertEqual(len(days), 4)
        self.assertEqual([(one["landed"], one["cameBack"], one["flaky"]) for one in days], [(1, 0, 0), (0, 0, 0), (0, 0, 0), (1, 1, 1)])
        self.assertEqual((days[0]["medianGateSeconds"], days[0]["gateShares"]), (1800, [round(1800 / 1050, 2)]))
        self.assertEqual((days[-1]["medianGateSeconds"], days[-1]["gateShares"]), (900, [round(seconds / 1050, 2) for seconds in (600, 900, 1200)]))
        self.assertEqual(history.summary(self.one)["text"], "old")

    def test_trends_give_each_lanes_timing_baseline_beside_its_recent_passing_runs(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["lint"] = {"command": ["true"], "timing": {"fail": "+50%", "minSamples": 5}}
        config["lanes"]["docs"] = {"command": ["true"], "timing": {"fail": "+2m"}}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HEAVY_SLOT_DIR": tmp, lane_timing.STALE_VARIABLE: ""}):
            self.assertEqual([one["baseline"] for one in trends.baselines(self.repo)], [None, None, None])
            for index, seconds in enumerate((100, 110, 120, 130, 900)): lane_timing.record("fixture", "gate", seconds, at=10 + index)
            lane_timing.mark_stale("fixture", ["gate"], "split the suite", at=20)
            for index, seconds in enumerate((60, 62, 58, 61, 70)): lane_timing.record("fixture", "gate", seconds, at=30 + index)
            # More runs than the baseline counts: the oldest are drawn but left out of it for age (#280).
            for index in range(lane_timing.RECENT + 3): lane_timing.record("fixture", "lint", 10, at=40 + index)
            for index in range(5): lane_timing.record("fixture", "docs", 30, at=40 + index)
            lane_timing.record("other", "gate", 999, at=50)
            found = {one["lane"]: one for one in history.data(self.one, {})["baselines"]}
        self.assertEqual(list(found), ["docs", "gate", "lint"])
        gate, lint, docs = found["gate"], found["lint"], found["docs"]
        # Every recent run is drawn, those before the stale mark among them; the baseline is only those after it.
        self.assertEqual([seconds for _, seconds in gate["runs"]], [100, 110, 120, 130, 900, 60, 62, 58, 61, 70])
        self.assertEqual((gate["baseline"]["p90"], gate["baseline"]["samples"], gate["staleSince"]), (70, 5, 20))
        self.assertEqual((gate["fail"], gate["failSeconds"]), (None, None))
        # The page fades each run the baseline leaves out: before the stale mark, or older than the newest RECENT.
        self.assertEqual(gate["countedFrom"], 30)
        self.assertEqual((len(lint["runs"]), lint["baseline"]["samples"], lint["countedFrom"]),
                         (lane_timing.RECENT + 3, lane_timing.RECENT, 43))
        # A fail threshold is drawn once the baseline has the lane's minSamples runs, and said as waiting before then.
        self.assertEqual((lint["fail"], lint["failSeconds"], lint["minSamples"]), ("+50%", 15.0, 5))
        self.assertEqual((docs["fail"], docs["failSeconds"], docs["minSamples"]), ("+2m", None, lane_timing.MIN_SAMPLES))
        combined = history.combine([("alpha", {**history.data(self.one, {}), "baselines": [gate]}, None)])
        self.assertEqual([(one["repository"], one["lane"]) for one in combined["baselines"]], [("alpha", "gate")])
        self.assertEqual(combined["fewest"], lane_timing.FEWEST)
        (self.repo / "queuekeeper.json").write_text("{")
        self.assertEqual(trends.baselines(self.repo), [], "a configuration that cannot be read leaves no baselines")

    def test_activity_lists_each_round_with_how_its_entries_ended_and_its_lanes(self):
        directory, start = mq.Queue(self.repo).directory, time.time() - 600
        def at(offset, kind, **fields):
            with patch.object(events.time, "time", return_value=start + offset): events.emit(directory, kind, **fields)
        at(0, "entry.queued", entry="e1", subject="Add one", branch="agent/one")
        at(1, "entry.queued", entry="e2", subject="Add two", branch="agent/two")
        at(10, "round.began", round="r1", entries=["e1", "e2"], head="h" * 40)
        at(11, "gate.began", lane="spelling", round="r1", role="batch")
        at(14, "gate.ended", lane="spelling", round="r1", role="batch", status=0, seconds=3, log="/q/logs/r1-spelling.log")
        at(15, "gate.began", lane="gate", round="r1", role="batch")
        at(300, "gate.ended", lane="gate", round="r1", role="batch", status=1, seconds=285, log="/q/logs/r1-gate.log")
        at(301, "test.flaky", test="t.T.test_x", commit="h" * 40, issue="https://x/issues/7")
        at(302, "entry.landed", entry="e1", landedAs="a" * 40)
        at(303, "queue.held", why="for a session: a test")
        at(304, "queue.resumed", was="for a session: a test")
        at(310, "round.began", round="r2", entries=["e2"], head="k" * 40)
        at(311, "gate.began", lane="gate", round="r2", role="batch")
        feed = activity.data(self.one, {})["feed"]
        self.assertEqual([one.get("round") or one["text"] for one in feed],
                         ["r2", "The queue resumed after it was held for a session: a test", "The queue was held for a session: a test", "r1"])
        r2, r1 = feed[0], feed[3]
        self.assertEqual([(entry["id"], entry["state"]) for entry in r1["entries"]], [("e1", "landed"), ("e2", "retested")])
        self.assertEqual((r1["entries"][0]["subject"], r1["entries"][0]["branch"], r1["entries"][0]["landedAs"]), ("Add one", "agent/one", "a" * 40))
        self.assertEqual([(lane["lane"], lane["status"], lane["log"]) for lane in r1["lanes"]], [("spelling", 0, "r1-spelling.log"), ("gate", 1, "r1-gate.log")])
        self.assertEqual([{key: one[key] for key in ("test", "issue")} for one in r1["flaky"]], [{"test": "t.T.test_x", "issue": "https://x/issues/7"}])
        self.assertEqual([(entry["id"], entry["state"]) for entry in r2["entries"]], [("e2", "testing")])
        self.assertEqual([(lane["lane"], lane["status"], lane["log"]) for lane in r2["lanes"]], [("gate", None, "r2-gate.log")])
        # A settled entry that came back says why, in the round it was tested in last.
        at(400, "entry.failed", entry="e2", why="its gate failed")
        feed = activity.data(self.one, {})["feed"]
        self.assertEqual([feed[0]["entries"][0][key] for key in ("state", "why", "reason")], ["back", "its gate failed", "Its gate failed."])

    def test_about_names_the_version_and_license_and_each_third_party_notice(self):
        found = panels.load("about").data(self.one, {})
        self.assertEqual((found["version"], found["license"]["name"]), (queuekeeper_version, "Apache License 2.0"))
        # The page's notices are the works THIRD_PARTY_NOTICES.md describes, one for each of its sections.
        notices = Path(panels.__file__).resolve().parents[3] / "THIRD_PARTY_NOTICES.md"
        sections = [line[3:].strip() for line in notices.read_text().splitlines() if line.startswith("## ")]
        self.assertEqual([one["name"] for one in found["notices"]], sections)
        for one in found["notices"]:
            self.assertTrue(one["url"].startswith("https://") and one["licenseUrl"].startswith("https://"), one["name"])

    def test_activity_says_in_its_own_words_what_the_page_draws(self):
        # The page's script decides nothing: each round's pills, chips and links, and what a search finds it by, are in the answer.
        batch = {"kind": "round", "time": 50.0, "round": "r1", "head": None, "repository": "beta",
                 "entries": [{"id": "e1", "subject": "Add one", "branch": "agent/one", "state": "landed", "landedAs": "a" * 40},
                             {"id": "e2", "subject": None, "branch": None, "state": "back", "why": "its gate failed: x; and y", "reason": "Its gate failed: x."},
                             {"id": "e3", "subject": "Add three", "branch": None, "state": "back", "why": "conflict", "reason": "conflict"}],
                 "lanes": [{"lane": "gate", "role": "batch", "status": 1, "seconds": 75, "log": "r1-gate.log"},
                           {"lane": "lint", "role": "stacked", "status": None, "seconds": 20, "log": None},
                           {"lane": "docs", "role": "batch", "status": 0, "seconds": None, "log": None}],
                 "flaky": [{"test": "t.T.test_x", "issue": "https://x/issues/7"}]}
        one = {"kind": "round", "time": 40.0, "round": "r0", "head": None, "lanes": [], "flaky": [],
               "entries": [{"id": "e0", "subject": "Fix", "branch": "b", "state": "landed", "landedAs": "c" * 40}]}
        # The judgments are the core's (round_feed.judged), as the activity view gives them.
        found = activity.present({"feed": [round_feed.judged(batch), {"kind": "notice", "time": 45.0, "text": "held", "level": "warning"},
                                           round_feed.judged(one)], "total": 70})
        first = found["feed"][0]
        self.assertEqual((first["back"], first["landed"], first["pills"], first["together"], first["landedAs"]),
                         (True, True, [{"tone": "landed", "text": "1 landed"}, {"tone": "failed", "text": "2 came back"}], "3 entries tested together", None))
        self.assertEqual([(entry["title"], entry["pill"]["text"], entry["said"], entry["whole"]) for entry in first["entries"]],
                         [("Add one", "landed", None, None), ("e2", "came back", "Its gate failed: x.", "its gate failed: x; and y"),
                          ("Add three", "came back", "conflict", None)])
        self.assertEqual(first["entries"][0]["link"], {"to": "entry", "repository": "beta", "entry": "e1"})
        self.assertEqual([(chip["tone"], chip["label"], chip["after"], chip["title"]) for chip in first["chips"]],
                         [("bad", "gate", " · exited 1", "gate: exited 1, 1m 15s. Opens its log."),
                          ("running", "stacked lint", " · 20s so far", "stacked lint: running, 20s"), ("ok", "docs", None, "docs: passed")])
        self.assertEqual(first["chips"][0]["link"], {"to": "log", "repository": "beta", "log": "r1-gate.log"})
        self.assertEqual(first["flaky"][0]["issueLink"], {"text": "issue 7", "link": {"to": "url", "url": "https://x/issues/7"}})
        self.assertIn("agent/one", first["find"].split("\n"))
        self.assertIn("t.t.test_x", first["find"])
        self.assertEqual((found["feed"][2]["pills"], found["feed"][2]["landedAs"], found["feed"][2]["entries"][0]["pill"]),
                         ([{"tone": "landed", "text": "landed"}], "→ cccccccc", None))
        self.assertEqual((found["empty"], found["noMatch"], found["older"]),
                         (None, "Nothing in the last 2 rounds matches.", {"rounds": 62, "text": "Show older rounds · 68 more"}))
        nothing = activity.present({"feed": [], "total": 0, "unread": [{"name": "gamma", "error": "no queue"}]})
        self.assertEqual((nothing["empty"], nothing["older"], nothing["unreadSaid"]), ("No round has run yet.", None, ["gamma cannot be read: no queue"]))

    def test_activity_shows_the_last_rounds_and_more_when_asked(self):
        directory = mq.Queue(self.repo).directory
        for number in range(activity.ROUNDS + 5): events.emit(directory, "round.began", round=f"r{number}", entries=[])
        found = activity.data(self.one, {})
        self.assertEqual((len(found["feed"]), found["total"], found["feed"][0]["round"]), (activity.ROUNDS, activity.ROUNDS + 5, f"r{activity.ROUNDS + 4}"))
        self.assertEqual(len(activity.data(self.one, {"rounds": str(activity.ROUNDS + 5)})["feed"]), activity.ROUNDS + 5)
        with self.assertRaises(LookupError): activity.data(self.one, {"rounds": "x"})
        self.assertIsNone(history.summary(self.one))

    def test_a_snapshot_serves_every_panel_for_a_moment_and_the_journal_until_it_changes(self):
        with patch.object(mq, "snapshot", wraps=mq.snapshot) as read:
            for _ in range(5): self.one.snapshot()
            self.assertEqual(read.call_count, 1)
            self.one.read_at -= repository.FRESH + 1
            self.one.snapshot()
            self.assertEqual(read.call_count, 2)
        directory = mq.Queue(self.repo).directory
        events.emit(directory, "queue.resumed")
        with patch.object(events, "read", wraps=events.read) as read:
            self.assertEqual(len(self.one.events()), 1)
            self.one.events()
            self.assertEqual(read.call_count, 1)
            events.emit(directory, "queue.resumed")
            self.assertEqual(len(self.one.events()), 2)

    def test_repositories_of_one_folder_name_get_names_of_their_own(self):
        found = repository.named(["/a/project", "/b/project", "/c/other", "/d/project"])
        self.assertEqual({name: str(one.root) for name, one in found.items()},
                         {"project": "/a/project", "project-2": "/b/project", "other": "/c/other", "project-3": "/d/project"})

    def test_the_registry_lists_each_repository_once_and_drops_one_whose_queue_is_gone(self):
        gone = self.base / "gone"
        (gone / ".git" / registry.QUEUE).mkdir(parents=True)
        (gone / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        hollow = self.base / "hollow"  # its files cleaned away, its directories left
        (hollow / ".git" / registry.QUEUE).mkdir(parents=True)
        mq.Queue(self.repo)  # which makes the fixture's queue
        for root in (self.repo, gone, hollow, self.repo): registry.add(root)
        self.assertEqual(registry.known(), [self.repo, gone])
        (hollow / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(registry.known(), [self.repo, gone, hollow])
        shutil.rmtree(hollow)
        shutil.rmtree(gone)
        self.assertEqual(registry.known(), [self.repo])
        registry.path().write_text("not json")
        self.assertEqual(registry.known(), [])

    def test_a_queue_in_a_session_scratchpad_is_not_added_by_its_events(self):
        for place in ("/private/tmp/claude-501/s/1/scratchpad/proj", "/tmp/claude-501/x"):
            self.assertTrue(registry.scratch(place), place)
        self.assertFalse(registry.scratch(self.repo))
        directory = "/private/tmp/claude-501/s/1/scratchpad/proj/.git/" + registry.QUEUE
        self.addCleanup(registry.NOTED.discard, directory)
        with patch.object(registry, "add") as added:
            registry.note(directory, {"kind": "entry.queued"})
        added.assert_not_called()

    def test_a_queue_that_journals_an_event_is_added_to_the_registry_once_a_process(self):
        directory = str(mq.Queue(self.repo).directory)
        self.addCleanup(registry.NOTED.discard, directory)
        with patch.object(registry, "add", wraps=registry.add) as added:
            registry.note(directory, {"kind": "entry.queued"})
            registry.note(directory, {"kind": "entry.landed"})
        self.assertEqual(added.call_count, 1)
        self.assertEqual(registry.known(), [self.repo])
        self.assertIsNone(registry.checkout_of("/a/origin.git/queuekeeper-queue"))


def queue_part(name, waiting=(), gates=None, recent=(), health_=None, counts=None, macs=()):
    """What queue.data answers for one repository, as queue.combine reads it."""
    round_ = {"name": f"{name}-round", "entries": [one["id"] for one in waiting if one.get("state") == "testing"],
              "bisect": None, "gates": gates} if gates else None
    order = views.testing_order({"waiting": list(waiting), "round": {**(round_ or {}), "gates": {
        one["role"]: one for one in (round_ or {}).get("gates") or []}}})
    return {**order, "overview": {"level": "idle", "headline": "Idle", "detail": "Nothing is waiting.", "lines": [],
                         "counts": counts or {"waiting": len(waiting), "landed": 0, "cameBack": 0},
                         "trend": {"waiting": [len(waiting)] * 24, "landed": [0] * 24, "cameBack": [0] * 24, "medianGateSeconds": 300, "p90GateSeconds": 500}},
            "health": health_ or {"verdict": "quiet", "level": "idle", "label": "All quiet", "sentence": "Nothing is waiting.",
                                  "signs": [], "forecast": None, "findings": []},
            "worker": True, "held": None, "round": round_, "waiting": list(waiting), "recent": list(recent),
            "ungated": [], "flow": {"agents": [], "macs": [{"name": "this Mac", "role": "here", "state": "observed",
                                                            "used": 1, "most": 4, "gates": list(macs)}], "back": None}}


def verdict_of(verdict, level, label, *signs, sentence=""):
    return {"verdict": verdict, "level": level, "label": label, "sentence": sentence, "signs": list(signs),
            "forecast": None, "findings": []}


class EveryRepository(Fixture):
    """The page's first view, every repository at once: each panel's `everywhere`, combined from each repository's
    own answer."""

    def test_the_queues_picture_says_its_columns_blocks_and_words(self):
        now = 10000.0
        row = lambda name, **fields: {"name": name, "medianGateSeconds": 600, "worker": True, "held": False, "recent": [], "settledToday": 0, **fields}
        entry = lambda name, number, **fields: {"id": f"{name}{number}", "subject": f"Change {number}", "repository": name, **fields}
        late = entry("alpha", 0, landing={"to": now - 60})
        waiting = [entry("alpha", number, landing={"to": now + 600 * number}) for number in range(1, 7)]
        landed = {"id": "x", "subject": "Landed", "state": "landed", "settled": now - 120, "repository": "beta"}
        # Each column's blocks are the stack the queue view gives (views.queue's blocks, landing_estimate.stack).
        blocks = landing_estimate.stack([{"entries": ["alpha0"], "began": now - 900}], [late], waiting, 600, now)
        answer = {"repositories": [row("alpha", blocks=blocks), row("beta", held=True, recent=[landed], settledToday=3), row("gamma"), row("delta", error="no queue")],
                  "rounds": [{"repository": "alpha", "gates": [{"entries": ["alpha0"], "began": now - 900}]}],
                  "active": [late], "pending": waiting, "counts": {"landed": 4}}
        found = queue.tower(answer, now)
        alpha, beta = found["columns"]
        self.assertEqual((alpha["state"], alpha["tone"], beta["state"], beta["tone"], beta["nothing"]), ("7 jobs", None, "held", "danger", "held, nothing waiting"))
        # The run past its landing is late and full; six blocks show, the last folding the rest.
        self.assertEqual([(block["kind"], block["subject"]) for block in alpha["blocks"]],
                         [("testing late", "Change 0"), *(("queued", f"Change {number}") for number in range(1, 5)), ("queued more", "+2 more")])
        self.assertEqual((alpha["blocks"][0]["when"], alpha["blocks"][0]["share"], alpha["blocks"][0]["minutes"]), ("past its usual time", 1, 5.0))
        self.assertEqual(alpha["blocks"][1]["when"], ["lands ", {"at": now + 600, "as": "minute"}])
        self.assertEqual((alpha["blocks"][-1]["when"], alpha["blocks"][-1]["link"]),
                         (["last lands ", {"at": now + 3600, "as": "minute"}], {"to": "panel", "panel": "queue", "repository": "alpha"}))
        self.assertEqual(beta["landed"][0]["said"], ["", {"at": now - 120, "as": "roughly"}])
        self.assertEqual(found["idle"]["queues"], [{"name": "gamma", "link": {"to": "panel", "panel": "queue", "repository": "gamma"}}])
        self.assertEqual((found["lead"], found["mainToday"]), ("Idle: ", "main · 4 landed today"))
        # When every queue is idle, the last to land or come back anywhere, newest first.
        quiet = queue.tower({**answer, "repositories": [row("beta", recent=[landed]), row("gamma", recent=[{**landed, "id": "y", "state": "failed", "settled": now - 60, "repository": None}])],
                             "rounds": [], "active": [], "pending": []}, now)
        self.assertEqual((quiet["columns"], quiet["quiet"], quiet["queues"]), ([], "Every queue is idle: nothing is testing or waiting in any of the 2.", "Queues: "))
        self.assertEqual([(one["id"], one["repository"], one["back"], one["said"][0]) for one in quiet["last"]],
                         [("y", "gamma", True, "came back "), ("x", "beta", False, "landed ")])
        self.assertIn("No repository has a queue yet", queue.tower({**answer, "repositories": []}, now)["empty"])

    def test_every_queue_is_combined_and_each_entry_and_gate_names_its_repository(self):
        now = 1_800_000_000.0
        alpha = queue_part("alpha", waiting=[
            {"id": "a1", "state": "testing", "branch": "claude/one", "submitted": 10.0},
            {"id": "a2", "state": "queued", "branch": "claude/two", "submitted": 30.0}],
            gates=[{"role": "batch", "lane": "gate", "began": 5.0, "entries": ["a1"]}], macs=["batch"],
            recent=[{"id": "a0", "state": "failed", "branch": "zed/x", "subject": "Z", "settled": now - 60}],
            counts={"waiting": 2, "landed": 3, "cameBack": 1})
        beta = queue_part("beta", waiting=[{"id": "b1", "state": "queued", "branch": "codex/x", "submitted": 20.0}],
                          counts={"waiting": 1, "landed": 4, "cameBack": 0})
        found = queue.combine([("alpha", alpha, None), ("beta", beta, None), ("gamma", None, "no queue")], now)
        self.assertEqual(found["counts"], {"waiting": 3, "landed": 7, "cameBack": 1, "testing": 1})
        self.assertEqual(found["trend"]["waiting"], [3] * 24)
        self.assertEqual([(one["id"], one["repository"]) for one in found["active"]], [("a1", "alpha")])
        # Up next is every repository's, oldest first.
        self.assertEqual([(one["id"], one["repository"]) for one in found["pending"]], [("b1", "beta"), ("a2", "alpha")])
        round_, = found["rounds"]
        self.assertEqual((round_["repository"], round_["gates"][0]["repository"], round_["usualGateSeconds"]), ("alpha", "alpha", {"low": 300, "high": 500}))
        self.assertEqual(found["flow"]["queues"], [
            {"name": "alpha", "waiting": 1, "testing": 1, "held": False, "worker": True},
            {"name": "beta", "waiting": 1, "testing": 0, "held": False, "worker": True}])
        self.assertEqual(found["flow"]["agents"], [{"name": "Claude", "waiting": 1, "testing": 1, "queues": ["alpha"]},
                                                   {"name": "Codex", "waiting": 1, "testing": 0, "queues": ["beta"]}])
        self.assertEqual(found["flow"]["macs"][0]["gates"], [{"repository": "alpha", "role": "batch"}])
        self.assertEqual((found["flow"]["back"]["id"], found["flow"]["back"]["repository"]), ("a0", "alpha"))
        rows = {row["name"]: row for row in found["repositories"]}
        self.assertEqual((rows["alpha"]["testing"], rows["beta"]["counts"]["landed"], rows["gamma"]["error"]), (1, 4, "no queue"))
        self.assertEqual(found["lines"], [])
        self.assertIn({"level": "warning", "title": "Cannot read", "text": "Its queue could not be read", "reason": "No queue",
                       "detail": "no queue", "repository": "gamma"}, found["attention"])

    def test_the_verdict_names_each_repository_in_trouble_and_says_the_macs_once(self):
        from queuekeeper import health
        macs = health.sign("macs", health.WARNING, "this Mac's memory pressure is at warning")
        alpha = queue_part("alpha", health_=verdict_of("slow", health.WARNING, "Slower than usual",
            health.sign("progress", health.WARNING, "the gate has waited 20m for admission", "Waiting 20m for a Mac"), macs))
        beta = queue_part("beta", health_=verdict_of("slow", health.WARNING, "Slower than usual",
            health.sign("progress", health.OK, "testing 1 entry", "Testing 1"), macs))
        gamma = queue_part("gamma")
        found = queue.verdict([("alpha", alpha, None), ("beta", beta, None), ("gamma", gamma, None)])
        self.assertEqual((found["level"], found["label"]), ("warning", "Slower than usual"))
        self.assertEqual(found["sentence"], "1 of 3 needs a look: alpha, waiting 20m for a Mac. "
                                            "This Mac's memory pressure is at warning. The other 2 are fine.")
        progress, shared = found["signs"]
        self.assertEqual((progress["short"], shared["short"]), ("alpha: Waiting 20m for a Mac", macs["short"]))
        quiet = queue.verdict([("alpha", gamma, None), ("beta", gamma, None)])
        self.assertEqual((quiet["label"], quiet["sentence"]), ("All quiet", "Nothing is waiting in any of the 2 repositories."))
        # A quiet queue whose Macs and devices nobody asked (`qk dashboard now`, health.assess's unasked) is quiet still.
        unasked = queue_part("alpha", health_=verdict_of("quiet", health.IDLE, "All quiet",
            health.sign("macs", health.UNKNOWN, "no Mac's reading was made", "Macs not read"),
            health.sign("devices", health.UNKNOWN, "the devices were not read", "Devices not read")))
        found = queue.verdict([("alpha", unasked, None), ("beta", unasked, None)])
        self.assertEqual((found["level"], found["label"], found["sentence"]), ("idle", "All quiet",
            "Nothing is waiting in any of the 2 repositories. The Macs and devices were not read here."))
        unread = queue.verdict([("alpha", gamma, None), ("beta", None, "no queue")])
        self.assertEqual((unread["label"], unread["sentence"]), ("Can't tell", "beta cannot be read. The other one is fine."))
        # A device every queue shares that no Mac reaches: stuck while a queue is busy, needing the owner while all are idle.
        ipad = health.sign("devices", health.DANGER, "iPad, declared always reachable, is reached by no Mac", "iPad can't be reached")
        idle = queue_part("alpha", health_=verdict_of("stuck", health.DANGER, "Needs you", ipad))
        busy = queue_part("beta", health_=verdict_of("stuck", health.DANGER, "Stuck", ipad))
        self.assertEqual(queue.verdict([("alpha", idle, None)])["label"], "Needs you")
        self.assertEqual(queue.verdict([("alpha", idle, None), ("beta", busy, None)])["label"], "Stuck")

    def test_every_history_is_summed_and_merged_newest_first(self):
        def day(landed): return {"landed": landed, "cameBack": 1, "failed": 1, "conflict": 0, "removed": 0, "flaky": 0,
                                 "rounds": 2, "medianGateSeconds": 300}
        def part(at, landed): return {"today": day(landed), "yesterday": day(1), "gateSeconds": [300, 310],
                                      "gates": [{"began": at, "ended": at + 5, "lane": "gate", "status": 0, "mac": None, "round": None, "log": None}],
                                      "landings": [{"day": 100.0, "hours": [landed] + [0] * 23}],
                                      "daily": [{"day": 100.0, "landed": landed, "cameBack": 1, "flaky": 0, "medianGateSeconds": 300,
                                                 "gateShares": [1.0, at / 10]}]}
        found = history.combine([("alpha", part(10.0, 2), None), ("beta", part(20.0, 3), None), ("gamma", None, "no queue")])
        self.assertEqual((found["today"]["landed"], found["today"]["rounds"], found["today"]["medianGateSeconds"]), (5, 4, None))
        self.assertEqual(found["landings"], [{"day": 100.0, "hours": [5] + [0] * 23}])
        # Each day's counts are summed and every repository's gate shares kept; seconds are no repository's but its own.
        self.assertEqual(found["daily"], [{"day": 100.0, "landed": 5, "cameBack": 2, "flaky": 0, "medianGateSeconds": None,
                                           "gateShares": [1.0, 1.0, 1.0, 2.0]}])
        self.assertEqual([one["repository"] for one in found["gates"]], ["alpha", "beta"])
        self.assertEqual([row.get("error") for row in found["repositories"]], [None, None, "no queue"])
        feeds = activity.combine([("alpha", {"feed": [{"kind": "round", "time": 10.0}, {"kind": "notice", "time": 15.0}], "total": 3}, None),
                                  ("beta", {"feed": [{"kind": "round", "time": 20.0}], "total": 1}, None), ("gamma", None, "no queue")], most=2)
        self.assertEqual([(one["repository"], one["time"]) for one in feeds["feed"]], [("beta", 20.0), ("alpha", 15.0), ("alpha", 10.0)])
        self.assertEqual((feeds["total"], feeds["unread"]), (4, [{"name": "gamma", "error": "no queue"}]))

    def test_the_real_panels_answer_for_every_repository(self):
        (mq.Queue(self.repo).logs / "r-gate.log").write_text("hello\n")
        found = {name: panels.load(name).everywhere({"project": self.one}, {}) for name in ("queue", "farm", "history", "activity", "logs", "about")}
        self.assertEqual([row["name"] for row in found["queue"]["repositories"]], ["project"])
        self.assertEqual([row["name"] for row in found["history"]["repositories"]], ["project"])
        self.assertEqual({log["repository"] for log in found["logs"]["logs"]}, {"project"})
        chunk = panels.load("logs").everywhere({"project": self.one}, {"name": "r-gate.log", "repository": "project"})
        self.assertEqual((chunk["text"], chunk["repository"], chunk["log"]["repository"]), ("hello\n", "project", "project"))
        with self.assertRaises(LookupError): panels.load("logs").everywhere({"project": self.one}, {"name": "r-gate.log"})
        self.assertEqual({panel["name"]: panel["everywhere"] for panel in panels.listed()},
                         {"queue": True, "farm": True, "history": True, "activity": True, "logs": True, "about": True})


class SuppliedViews(unittest.TestCase):
    """The panels draw what the views supply and open none of the queue's files: there are none here."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        one = lambda identifier, submitted: {"id": identifier, "state": "queued", "subject": identifier.title(),
                                             "submitted": submitted, "branch": "codex/x"}
        # g1 is tested by a gate alone, old by the same gate and settled long ago, and the core's order of what
        # waits is not the order of submission.
        self.state = {"worker": True, "held": None, "waiting": [one("g1", 5), one("p1", 10), one("p2", 20)], "recent": [],
                      "ungated": [], "testing": ["g1"], "pending": ["p2", "p1"],
                      "round": {"round": "r", "entries": [], "gates": {"stacked": {"lane": "gate", "entries": ["g1", "old"]}}}}
        old = {"id": "old", "state": "landed", "subject": "Long ago"}
        supplied = {"schemaVersion": views.SCHEMA, **self.state, "health": None, "attention": [], "usualGate": None, "blocks": []}
        def looked(root, identifier, state=None, directory=None):
            found = next((item for item in [*self.state["waiting"], old] if item["id"] == identifier), None)
            return {"schemaVersion": views.SCHEMA, "id": identifier, "entry": found, "problem": None if found else "missing"}
        for target, name, value in (
                (views, "place", lambda root: {"queue": str(self.root / "queue"), "error": None}),
                (views, "snapshot", lambda root, recent=20: self.state), (views, "queue", lambda root, **given: supplied),
                (views, "journal", lambda *a, **k: {"mark": [1], "events": []}), (views, "doctor", lambda root: []),
                (views, "entry", looked), (panels, "available", lambda: ["home", "queue"]),
                (home, "available", lambda: ["home", "queue"]), (sources, "LIVE", sources.Live()),
                (sources.Live, "fleet", lambda live: sources.Fleet(None, 0.0, None, {}, None))):
            replaced = patch.object(target, name, value)
            replaced.start()
            self.addCleanup(replaced.stop)
        self.one = repository.Repository("project", self.root)

    def test_detail_totals_flow_and_lists_agree_on_the_cores_classification(self):
        found = queue.data(self.one, {"gate": "stacked"})
        self.assertEqual([(row["id"], row["subject"]) for row in found["detail"]["entries"]], [("g1", "G1"), ("old", "Long ago")])
        self.assertEqual((found["overview"]["headline"], found["overview"]["detail"].rsplit(". ", 1)[1]),
                         ("Testing 1 entry", "2 more waiting."))
        self.assertEqual((found["flow"]["testing"], found["flow"]["waiting"]), (1, 2))
        self.assertEqual(found["flow"]["agents"], [{"name": "Codex", "waiting": 2, "testing": 1}])
        lists = next(section for section in found["sections"] if section["id"] == "queue")
        self.assertEqual(lists["summary"], "1 testing · 2 waiting")
        self.assertEqual([[row["link"]["entry"] for row in group["rows"]] for group in lists["groups"]], [["g1"], ["p2", "p1"]])
        everywhere = queue.combine([("project", found, None)])
        self.assertEqual((everywhere["counts"]["testing"], [row["id"] for row in everywhere["pending"]]), (1, ["p2", "p1"]))
        self.assertEqual((everywhere["flow"]["queues"][0]["testing"], everywhere["flow"]["queues"][0]["waiting"]), (1, 2))
        self.assertEqual(everywhere["flow"]["agents"], [{"name": "Codex", "waiting": 2, "testing": 1, "queues": ["project"]}])
        # Merged across repositories by when each was submitted, each repository's own order kept.
        other = {**found, "waiting": [{"id": "q1", "state": "queued", "submitted": 15}], "testing": [], "pending": ["q1"]}
        merged = queue.combine([("project", found, None), ("other", other, None)])
        self.assertEqual([row["id"] for row in merged["pending"]], ["q1", "p2", "p1"])
        self.assertFalse((self.root / "queue").exists())

    def test_an_older_entry_is_shown_as_the_view_supplies_it(self):
        found = queue.data(self.one, {"entry": "old"})["detail"]
        self.assertEqual((found["kind"], found["entry"]["subject"]), ("entry", "Long ago"))
        self.assertEqual(queue.data(self.one, {"entry": "gone"})["detail"], {"kind": "missing", "id": "gone"})


class Served(Fixture):
    """Requests to a server on a port of its own, on this Mac alone."""

    def setUp(self):
        super().setUp()
        self.server = server.make([self.repo], port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def get(self, path, method="GET", host=None):
        """(status, headers, body) of a request, whose Host is this server's by name unless host is given."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=host_isolation.stretched(20))
        self.addCleanup(connection.close)
        connection.request(method, path, headers={"Host": f"localhost:{self.port}" if host is None else host})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    def api(self, path):
        status, _, body = self.get("/api" + path)
        return status, json.loads(body)

    def test_the_page_and_every_panel_script_are_served(self):
        for path in ("/", "/r", "/all", "/all/history", "/r/project/queue", "/r/project/logs?name=worker.log"):
            status, headers, body = self.get(path)
            self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"), path)
            self.assertIn(b'<script src="/static/app.js">', body)
        for path, kind in (("/static/app.js", "text/javascript; charset=utf-8"), ("/static/app.css", "text/css; charset=utf-8"),
                           *((f"/panels/{name}.js", "text/javascript; charset=utf-8") for name in panels.available())):
            status, headers, body = self.get(path)
            self.assertEqual((status, headers["Content-Type"]), (200, kind), path)
            self.assertTrue(body)

    def test_every_answer_forbids_what_the_page_does_not_need(self):
        for path in ("/", "/api/panels", "/static/app.js", "/nope"):
            headers = self.get(path)[1]
            self.assertEqual(headers["Content-Security-Policy"], server.POLICY, path)
            self.assertEqual((headers["Cache-Control"], headers["X-Content-Type-Options"]), ("no-store", "nosniff"))
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_the_page_has_no_inline_script_or_style_which_its_policy_would_refuse(self):
        page = (server.STATIC / "index.html").read_text()
        self.assertNotIn("<style", page)
        self.assertNotIn(" style=", page)
        self.assertEqual(page.count("<script"), 1)
        for path in (server.STATIC / "app.js", *panels.FOLDER.glob("*.js")):
            self.assertNotIn("innerHTML", path.read_text(), path.name)

    def test_a_details_card_keeps_its_two_columns(self):
        # Only the facts that ask for a line of their own are laid out along one: a rule for every list of facts
        # would run a Details card's labels and values together.
        styles = (server.STATIC / "app.css").read_text()
        self.assertRegex(styles, r"(?m)^\.facts \{ display: grid; grid-template-columns: max-content minmax\(0, 1fr\);")
        self.assertNotRegex(styles, r"(?m)^dl\.facts[ {]")
        self.assertIn('h("dl", { class: "facts" }', (server.STATIC / "app.js").read_text())

    def test_three_macs_fit_side_by_side_on_the_farm_page_with_equal_gaps(self):
        styles = (server.STATIC / "app.css").read_text()
        numbers = lambda pattern: [int(one) for one in re.search(pattern, styles, re.M).groups()]
        least, gap = numbers(r"^\.columns \{.*minmax\(min\(100%, (\d+)px\), 1fr\)\); gap: (\d+)px;")
        padding, = numbers(r"^main \{.*padding: \d+px (\d+)px")
        widest, = numbers(r"^main:has\([^{]*\.farm-macs > :nth-child\(3\)\) \{ max-width: (\d+)px; \}")
        self.assertGreaterEqual(widest - 2 * padding, 3 * least + 2 * gap)
        # The widths that hold two columns, where each Mac keeps its side.
        self.assertEqual(numbers(r"^@container farm \((\d+)px <= width < (\d+)px\)"), [2 * least + gap, 3 * least + 2 * gap])
        # A panel's own margin would add to the gap between rows and not to the one between columns.
        self.assertRegex(styles, r"(?m)^\.columns > \.card \{ margin-top: 0; \}")

    def test_the_flow_map_draws_its_outer_boxes_whole_and_centers_each_columns_header(self):
        drawing = (panels.FOLDER / "farm.js").read_text()
        wide = int(re.search(r"const svg = QK\.svg, W = (\d+),", drawing)[1])
        columns = [(int(left), int(width)) for left, width in
                   re.findall(r"\w+: \[(\d+), (\d+)\]", re.search(r"const X = \{(.*)\};", drawing)[1])]
        self.assertEqual(len(columns), 5)
        border = max(map(float, re.findall(r"^\.flow-map \.node[^{]*\{[^}]*stroke-width: ([\d.]+)",
                                           (server.STATIC / "app.css").read_text(), re.M)))
        self.assertGreaterEqual(min(left for left, _ in columns), border / 2)
        self.assertLessEqual(max(left + width for left, width in columns), wide - border / 2)
        self.assertIn('text(X[column][0] + X[column][1] / 2, 12, model.heads[column], "head", "middle")', drawing)

    def test_the_api_lists_the_panels_and_the_repositories(self):
        self.assertEqual([panel["name"] for panel in self.api("/panels")[1]], ["queue", "farm", "history", "activity", "logs", "about"])
        status, found = self.api("/repositories")
        self.assertEqual((status, found), (200, [{"name": "project", "level": "idle", "headline": "Idle",
                                                  "detail": "Nothing is waiting.", "waiting": 0}]))

    def test_each_panels_data_is_answered_for_a_repository_with_the_query_passed_on(self):
        (mq.Queue(self.repo).logs / "gate.log").write_text("hello\n")
        for name in panels.available():
            status, found = self.api(f"/r/project/panel/{name}")
            self.assertEqual(status, 200, (name, found))
            self.assertIsInstance(found, dict)
        status, found = self.api("/r/project/panel/logs?name=gate.log&offset=2")
        self.assertEqual((status, found["text"], found["next"]), (200, "llo\n", 6))

    def test_each_tab_is_answered_for_every_repository_at_once(self):
        (mq.Queue(self.repo).logs / "gate.log").write_text("hello\n")
        for name in ("queue", "farm", "history", "logs"):
            status, found = self.api(f"/all/panel/{name}")
            self.assertEqual(status, 200, (name, found))
        status, found = self.api("/all/panel/logs?name=gate.log&repository=project&offset=2")
        self.assertEqual((status, found["text"], found["repository"]), (200, "llo\n", "project"))
        for path in ("/all/panel/home", "/all/panel/nope", "/all/panel/logs?name=gate.log", "/all/panel/logs?name=gate.log&repository=nope"):
            self.assertEqual(self.api(path)[0], 404, path)

    def test_what_is_not_there_is_answered_404_as_json(self):
        for path in ("/r/nope/panel/home", "/r/project/panel/nope", "/r/project/panel/logs?name=../hold",
                     "/r/project/panel/logs?name=missing.log", "/nope", "/r/project", "/r/project/panel/home/more"):
            status, found = self.api(path)
            self.assertEqual(status, 404, path)
            self.assertIn("error", found)
        for path in ("/static/nope.js", "/static/../server.py", "/panels/nope.js", "/panels/farm.py", "/panels/__init__.py",
                     "/static/", "/favicon.ico"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_a_panel_that_raises_is_answered_as_that_panels_fault_and_the_others_still_answer(self):
        with patch.object(history, "data", side_effect=RuntimeError("no journal")):
            status, found = self.api("/r/project/panel/history")
            self.assertEqual((status, found), (500, {"error": "the history panel has a fault: no journal"}))
            self.assertEqual(self.api("/r/project/panel/queue")[0], 200)
        with patch.object(panels, "load", side_effect=ImportError("no module")):
            self.assertEqual(self.api("/r/project/panel/queue"), (500, {"error": "the queue panel did not load: no module"}))

    def test_only_a_request_that_names_this_mac_is_answered(self):
        for host in ("evil.example", "evil.example:80", f"localhost.evil.example:{self.port}", "", "192.168.1.5"):
            status, _, body = self.get("/api/repositories", host=host)
            self.assertEqual(status, 403, host)
            self.assertNotIn(b"project", body)
        for host in ("localhost", f"localhost:{self.port}", f"127.0.0.1:{self.port}", f"[::1]:{self.port}"):
            self.assertEqual(self.get("/api/repositories", host=host)[0], 200, host)

    def test_https_requires_the_password_on_every_read_path_and_resolves_event_links(self):
        cert, key, password = (self.base / name for name in ("cert.pem", "key.pem", "password"))
        # Give the temporary CA and its server certificate explicit constraints, rather than relying on
        # the Mac's OpenSSL configuration. Python's strict certificate verifier requires a valid CA.
        config, ca, ca_key, request = (self.base / name for name in ("openssl.cnf", "ca.pem", "ca.key", "server.csr"))
        config.write_text(
            "[req]\ndistinguished_name = dn\n[dn]\n"
            "[ca]\nbasicConstraints = critical,CA:TRUE\nkeyUsage = critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier = hash\n"
            "[server]\nbasicConstraints = critical,CA:FALSE\nkeyUsage = critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage = serverAuth\nsubjectAltName = DNS:localhost\n"
            "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid,issuer\n"
        )
        for arguments in (
            ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Temporary queue CA",
             "-config", str(config), "-extensions", "ca", "-keyout", str(ca_key), "-out", str(ca)],
            ["req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
             "-config", str(config), "-keyout", str(key), "-out", str(request)],
            ["x509", "-req", "-days", "1", "-in", str(request), "-CA", str(ca), "-CAkey", str(ca_key),
             "-CAcreateserial", "-extfile", str(config), "-extensions", "server", "-out", str(cert)],
        ):
            subprocess.run(["openssl", *arguments], check=True, capture_output=True)
        password.write_text("long-unique-password-for-test")
        password.chmod(0o600)
        access = server.protected(cert, key, password, "localhost")
        protected = server.make([self.repo], port=0, access=access)
        self.addCleanup(protected.server_close)
        self.addCleanup(protected.shutdown)
        threading.Thread(target=protected.serve_forever, daemon=True).start()
        context = ssl.create_default_context(cafile=str(ca))
        port = protected.server_address[1]
        event = events.emit(mq.Queue(self.repo).directory, "entry.failed", entry="example")
        address = "/event/" + event["id"]

        def read(path, credentials=None, method="GET", host="localhost"):
            connection = http.client.HTTPSConnection("localhost", port, context=context, timeout=host_isolation.stretched(20))
            try:
                headers = {"Host": host}
                if credentials: headers["Authorization"] = credentials
                connection.request(method, path, headers=headers)
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                connection.close()

        for path in ("/", "/api/repositories", "/api/r/project/panel/logs", "/static/app.js",
                     "/panels/queue.js", address):
            status, headers, body = read(path)
            self.assertEqual(status, 401, path)
            self.assertIn("WWW-Authenticate", headers)
            self.assertNotIn(b"project", body)
        self.assertEqual(read("/api/repositories", "Basic incorrect")[0], 401)
        valid = access[1].decode()
        self.assertEqual(read("/api/repositories", valid, host="foreign.example")[0], 403)
        self.assertEqual(read("/", valid)[0], 200)
        self.assertEqual(read("/api/repositories", valid, method="POST")[0], 405)
        self.assertEqual(read("/api/repositories", valid, method="HEAD")[0], 200)
        status, headers, body = read(address, valid)
        self.assertEqual((status, headers["Location"]), (303, "/r/project/queue?entry=example"))
        self.assertEqual(read("/event/no-such-event", valid)[0], 404)
        held = events.emit(mq.Queue(self.repo).directory, "queue.held", why="owner decision")
        self.assertEqual(read("/event/" + held["id"], valid)[1]["Location"], "/r/project/queue")
        stuck = events.emit(mq.Queue(self.repo).directory, "gate.stuck", role="batch")
        with patch.object(repository.Repository, "snapshot", return_value={
                "round": {"round": "active-round", "gates": {"batch": {"began": stuck["time"] - 1}}}}):
            self.assertEqual(read("/event/" + stuck["id"], valid)[1]["Location"],
                             "/r/project/queue?gate=batch&round=active-round")
        with patch.object(repository.Repository, "snapshot", return_value={"round": None}):
            self.assertEqual(read("/event/" + stuck["id"], valid)[1]["Location"], "/r/project/activity")
        password.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "readable only"):
            server.protected(cert, key, password, "localhost")

    def test_nothing_but_reading_is_answered(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            status, headers, _ = self.get("/api/repositories", method=method)
            self.assertEqual((status, headers["Allow"]), (405, "GET, HEAD"), method)
        status, headers, body = self.get("/api/panels", method="HEAD")
        self.assertEqual((status, body), (200, b""))

    def test_a_repository_added_to_the_registry_after_the_start_is_served(self):
        other = self.base / "other"
        (other / ".git" / registry.QUEUE).mkdir(parents=True)
        (other / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        registry.add(other)
        self.assertEqual([one["name"] for one in self.api("/repositories")[1]], ["project", "other"])
        self.assertEqual(self.api("/repositories")[1][1]["headline"], "Cannot be read")
        self.assertEqual(self.api("/r/project/panel/home")[0], 200)

    def test_a_connection_the_browser_drops_between_requests_says_nothing(self):
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            try: raise ConnectionResetError(54, "Connection reset by peer")
            except ConnectionResetError: self.server.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(stderr.getvalue(), "")
        with patch.object(sys, "stderr", stderr):
            try: raise RuntimeError("a fault")
            except RuntimeError: self.server.handle_error(None, ("127.0.0.1", 1))
        self.assertIn("RuntimeError: a fault", stderr.getvalue())

    def test_a_repository_keeps_what_it_has_read_across_listings(self):
        before = self.server.app.repository("project")
        self.api("/repositories")
        self.assertIs(self.server.app.repository("project"), before)


class Command(Fixture):
    def setUp(self):
        super().setUp()
        settings = patch.object(visibility, "settings_path", lambda: self.base / "settings" / visibility.FILE)
        settings.start()
        self.addCleanup(settings.stop)
        for kept in (plugins.COMMANDS, plugins.LOADED, plugins.AFTER_EVENT):
            before = kept.copy()
            self.addCleanup(lambda kept=kept, before=before: (kept.clear(), kept.update(before) if isinstance(kept, dict)
                                                              else kept.extend(before)))
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(visibility.SWITCH, None)
        plugins.COMMANDS.pop("dashboard", None)
        # Serving opens the page, which a test must not do in the browser of whoever runs it.
        opening = patch.object(server.webbrowser, "open")
        self.opened = opening.start()
        self.addCleanup(opening.stop)
        # A server's warming reads the farm in threads that outlive its test, and filled in the reading that a later
        # test of this process found missing (vocaro/queuekeeper#448).
        warming = patch.object(server, "warm", lambda app: None)
        warming.start()
        self.addCleanup(warming.stop)

    def command(self, *words, project=None):
        printed, errors, status = io.StringIO(), io.StringIO(), None
        with patch("sys.stdout", printed), patch("sys.stderr", errors):
            try: status = cli.main(["--project", str(project or self.repo), "dashboard", *words])
            except SystemExit: pass
        return status, printed.getvalue(), errors.getvalue()

    def test_it_is_no_command_until_the_feature_is_on(self):
        status, _, errors = self.command()
        self.assertIsNone(status)
        self.assertIn("invalid choice: 'dashboard'", errors)
        self.assertIn("dashboard is off; `qk features enable dashboard` turns it on", errors)

    def test_once_on_it_serves_its_project_on_this_mac_alone_and_lists_it_in_the_registry(self):
        visibility.switch("dashboard", True)
        made = []
        def serving(served): made.append(served)
        with patch.object(server.http.server.ThreadingHTTPServer, "serve_forever", serving):
            status, printed, errors = self.command("--port", "0")
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(made[0].server_address[0], "127.0.0.1")
        self.assertRegex(printed, r"serving 1 repository at http://127\.0\.0\.1:\d+/; Ctrl-C stops it")
        self.assertEqual(list(made[0].app.repositories), ["project"])
        self.assertEqual(registry.stored(), [str(self.repo)])
        self.opened.assert_called_once_with(f"http://127.0.0.1:{made[0].server_address[1]}/")

    def test_it_opens_no_browser_when_told_not_to_or_when_it_restarted_itself(self):
        visibility.switch("dashboard", True)
        with patch.object(server.http.server.ThreadingHTTPServer, "serve_forever", lambda served: None):
            self.assertEqual(self.command("--port", "0", "--no-open")[0], 0)
            with patch.dict(os.environ, {server.restartable.RESTARTED: "1"}):
                self.assertEqual(self.command("--port", "0")[0], 0)
        self.opened.assert_not_called()

    def test_offline_panes_follow_only_the_sessions_lease_from_kept_inventory(self):
        from test_support.environment_views import vm_host
        self.commit("one.txt", "one")
        identifier, = self.add("one")
        state = mq.snapshot(self.repo)
        state["waiting"][0].update(agentSession="mine", state="testing")
        gate = {"lane": "gate", "environment": {"kind": "clean-vm", "profile": "reader-ui"},
                "environmentDispatch": "e" * 32, "entries": [identifier], "began": time.time()}
        state.update(round={"round": "r1", "entries": [identifier], "gates": {"batch": gate}}, worker=True)
        host = vm_host()
        host["environmentInventory"]["attempts"][1].update(dispatch="e" * 32)
        fleet = views.macs(lambda: {"hosts": [host]}, lambda: {}, previous=[])
        readings.store_fleet({}, None, environment_hosts=views.environment_hosts(fleet))
        with patch.object(mq, "snapshot", return_value=state), patch.object(readings, "start"), \
                patch.object(sources, "read_macs") as poll:
            for scope, codex in (("", False), ("all", True)):
                mine = panes.pane(self.repo, scope, "mine", own_only=codex)
                self.assertIn("Cleanup quarantined", json.dumps(mine["needs"]))
                self.assertIn("#22222222", json.dumps(mine["gates"]))
                other = panes.pane(self.repo, scope, "other", own_only=codex)
                self.assertNotIn("#22222222", json.dumps(other))
                self.assertNotIn("secret", json.dumps(mine))
            poll.assert_not_called()

    def test_the_conversation_reading_preserves_places_and_keeps_other_sessions_out_of_codex(self):
        for name in ("other", "mine"):
            self.commit(f"{name}.txt", name)
            self.add(name)
        state = mq.snapshot(self.repo)
        for entry, session in zip(state["waiting"], ("other-chat", "mine-chat")):
            entry["agentSession"] = session
        with patch.object(mq, "snapshot", return_value=state), patch.object(readings, "start"):
            claude = panes.pane(self.repo, "", "mine-chat")
            codex = panes.pane(self.repo, "all", "mine-chat", own_only=True)
        self.assertEqual(claude["here"], self.repo.name)
        self.assertEqual([row["linePlace"] for row in claude["waiting"]], [1, 2])
        self.assertEqual([row["linePlace"] for row in codex["waiting"]], [2])
        self.assertEqual(codex["mine"][0]["paneFacts"][0], "number 2 in line")
        self.assertEqual([row["session"] for row in codex["mine"]], ["mine-chat"])

    def test_the_now_tabs_sections_are_printed_with_no_server_and_no_mac_asked_but_what_is_kept(self):
        visibility.switch("dashboard", True)
        for name in ("one", "two"):
            self.commit(f"{name}.txt", name)
            self.add(name)
        state = mq.snapshot(self.repo)
        for entry, session in zip(state["waiting"], ("s1", "s2")): entry["agentSession"] = session
        started = []
        def asked(*words):
            printed, errors = io.StringIO(), io.StringIO()
            with patch("sys.stdout", printed), patch("sys.stderr", errors), \
                    patch.object(sources.Live, "refresh", side_effect=AssertionError("a Mac was asked")) as refresh, \
                    patch.object(mq, "diagnose", side_effect=AssertionError("doctor ran")) as diagnose, \
                    patch.object(mq, "snapshot", return_value=state), \
                    patch.object(readings, "start", side_effect=started.append):
                self.assertEqual(cli.main(["--project", str(self.repo), "dashboard", "now", *words]), 0, errors.getvalue())
            self.assertFalse(refresh.called or diagnose.called)
            answered = json.loads(printed.getvalue())
            self.assertEqual([one["name"] for one in answered["repositories"]], [self.repo.name])
            return {one["id"]: one for one in answered["sections"]}
        sessions = lambda found: [row["session"] for row in found["queue"]["groups"][1]["rows"]]
        self.assertEqual(sessions(asked("--json")), ["s1", "s2"])
        self.assertEqual(sessions(asked("--json", "--session", "s2")), ["s2"])
        # Nothing is kept yet, so a reading is started apart, and the Macs are unknown meanwhile.
        self.assertEqual(started[0], [self.repo])
        found = asked("--all")
        self.assertEqual((found["verdict"]["signs"][2]["level"], found["queue"]["groups"][1]["rows"][0]["tag"]["text"]), ("unknown", self.repo.name))
        # What a reading kept decides the Macs and the devices, and doctor's findings, with no reading started.
        readings.store_fleet({"here": {**host_health.condition({"memory": "normal", "load": 1.0}, {}), "memory": "normal"}},
                             {"devices": []})
        readings.store_doctor(self.repo, [])
        started.clear()
        found = asked("--repository", self.repo.name)
        self.assertEqual((found["verdict"]["signs"][2]["level"], started), ("ok", []))
        self.assertEqual(registry.stored(), [])  # reading lists nothing
        printed, errors = io.StringIO(), io.StringIO()
        with patch("sys.stdout", printed), patch("sys.stderr", errors):
            self.assertEqual(cli.main(["--project", str(self.base), "dashboard", "now"]), 2)
        self.assertIn("is no checkout of a repository", errors.getvalue())

    def test_another_address_is_served_only_with_a_warning(self):
        visibility.switch("dashboard", True)
        with patch.object(server.http.server.ThreadingHTTPServer, "serve_forever", lambda served: None):
            status, _, errors = self.command("--port", "0", "--bind", "0.0.0.0")
        self.assertEqual(status, 0)
        self.assertIn("0.0.0.0 is not this Mac alone: every machine that can reach it can read the queue and its logs",
                      errors)

    def test_dashboard_restarts_when_head_moves_before_its_watcher_starts(self):
        before, after = "a" * 40, "b" * 40
        revision = before

        def registered(*_args):
            nonlocal revision
            revision = after

        with patch.object(server, "make") as make, patch.object(server.signal, "signal"), \
                patch.object(server.threading, "Thread") as thread, patch("sys.stdout", io.StringIO()) as out, \
                patch.object(server.restartable, "code_checkout", return_value=self.repo), \
                patch.object(server.restartable, "head", side_effect=lambda _checkout: revision), \
                patch.object(server.restartable, "register", side_effect=registered), \
                patch.object(server.restartable, "unregister"), patch.object(server.restartable, "restart") as restart:
            make.return_value.server_address = ("127.0.0.1", 8750)
            self.assertEqual(server.main([], project=self.repo), 0)
            self.assertEqual(make.return_value.commit, before)
            watch, = (call.kwargs["target"] for call in thread.call_args_list
                      if call.kwargs.get("name") == "restartable-watch")
            with patch.object(threading.Event, "wait", side_effect=[False, True]), \
                    patch.object(server.restartable.time, "sleep"):
                watch()
            restart.assert_called_once_with()
            self.assertIn(f"moved from {before[:12]} to {after[:12]}", out.getvalue())

    def serving(self, made):
        """made, serving on a thread of its own until the test ends or it is shut down."""
        threading.Thread(target=made.serve_forever, daemon=True).start()
        def ended():
            made.shutdown()
            made.server_close()
        self.addCleanup(ended)
        return made

    def test_a_port_another_dashboard_serves_is_taken_over_unless_told_not_to(self):
        visibility.switch("dashboard", True)
        taken = server.make([self.repo], port=0)
        port = taken.server_address[1]
        threading.Thread(target=taken.serve_forever, daemon=True).start()
        self.addCleanup(taken.server_close)
        stopped = []
        def kill(pid, number):
            stopped.append((pid, number))
            taken.shutdown()
            taken.server_close()
        with patch.object(server, "listeners", lambda port: [4242]), patch.object(server.os, "kill", kill):
            status, _, errors = self.command("--port", str(port), "--no-replace")
            self.assertEqual((status, stopped), (2, []))
            self.assertIn(f"a dashboard already serves http://127.0.0.1:{port}/; without --no-replace", errors)
            made = []
            with patch.object(server.http.server.ThreadingHTTPServer, "serve_forever", lambda served: made.append(served)):
                status, printed, errors = self.command("--port", str(port))
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(stopped, [(4242, server.signal.SIGTERM)])
        self.assertIn(f"stopping the dashboard already at http://127.0.0.1:{port}/ (PID 4242)", printed)
        self.assertEqual(made[0].server_address[1], port)
        made[0].server_close()

    def test_a_port_in_use_and_a_folder_that_is_no_checkout_are_refused(self):
        visibility.switch("dashboard", True)
        taken = self.serving(server.http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler))
        with patch.object(server.os, "kill") as kill:
            status, _, errors = self.command("--port", str(taken.server_address[1]))
        self.assertEqual(status, 2)
        kill.assert_not_called()
        self.assertIn("cannot serve on 127.0.0.1", errors)
        self.assertIn("--port 0 serves on any free port", errors)
        status, _, errors = self.command("--port", "0", str(self.base / "nowhere"))
        self.assertEqual(status, 2)
        self.assertIn("is no checkout of a repository", errors)


if __name__ == "__main__":
    unittest.main()
