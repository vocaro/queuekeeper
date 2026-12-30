"""The Now tab's sections as data (queuekeeper_dashboard.now): that any UI can draw them, what they say in each state,
and that one agent session's entries can be had alone."""
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import health, merge_queue as mq, views
from queuekeeper_sections import flow as flows, now, queue
from test_support import dashboard as test_dashboard

# Each kind of text a section holds as an object rather than as a string.
TIMES = {"since", "ago", "time", "minute", "clock"}
LINKS = {"panel": {"panel", "repository"}, "entry": {"repository", "entry"}, "gate": {"repository", "gate", "round"},
         "log": {"repository", "log"}, "url": {"url"}}


def waiting():
    return [{"id": "a1", "state": "testing", "subject": "Add <b>bold</b>", "submitted": 100.0, "session": "s1",
             "landing": {"from": 3600, "to": 7200, "rounds": 1, "basis": ["x"]}},
            {"id": "a2", "state": "testing", "subject": "Two", "submitted": 110.0, "session": "s2"},
            {"id": "a3", "state": "queued", "subject": "Three", "submitted": 120.0, "session": "s2",
             "landing": {"unknown": "the queue is held", "brief": "can't tell yet"}},  # as views.landing gives it
            {"id": "a4", "state": "queued", "submitted": 130.0, "session": "s1"}]


def answer(waiting=(), gates=(), bisect=None, attention=(), lines=(), **changes):
    """A repository's Queue answer before queue.finish, with a forecast and a sign."""
    round_ = {"name": "r1", "entries": [one["id"] for one in waiting if one["state"] == "testing"], "bisect": bisect,
              "gates": list(gates)} if gates else None
    order = views.testing_order({"waiting": list(waiting), "round": {**(round_ or {}), "gates": {
        one["role"]: one for one in gates}}})
    return {**order, "overview": {"level": "active", "headline": "Testing 2 entries", "detail": "2 more waiting.", "lines": list(lines),
                         "counts": {"waiting": len(waiting), "landed": 0, "cameBack": 0}, "trend": {"medianGateSeconds": 250, "p90GateSeconds": 400}},
            "health": {"verdict": "good", "level": health.OK, "label": "All good", "sentence": "All is well.",
                       "signs": [health.sign("progress", health.OK, "testing 2 entries", "Testing 2")],
                       "forecast": {"waiting": 2, "clearsAt": 900.0}, "findings": []},
            "worker": True, "held": None, "round": round_, "waiting": list(waiting), "recent": [], "ungated": [],
            "flow": {"agents": [], "macs": [], "back": None}, "attention": list(attention), **changes}


GATES = [{"role": "batch", "lane": "gate", "mac": "this Mac", "began": 50.0, "phase": "testing", "entries": ["a1"], "log": "r1-gate.log"},
         {"role": "stacked", "lane": "lint", "began": 60.0, "waiting": "a Mac", "entries": ["a1", "a2"]}]
ITEMS = [{"level": "danger", "title": "Held", "text": "The queue is held for the owner"},
         {"level": "warning", "title": "Came back", "at": 40.0, "text": "Zero", "entry": "a0", "session": "s1", "log": "r0-gate.log",
          "reason": "Its gate failed.", "detail": "its gate failed: fix it"},
         {"level": "notice", "title": "Flaky", "at": 30.0, "text": "t.T.test_x", "issue": "https://x/y/issues/7"}]
LINES = [{"panel": "farm", "title": "Macs", "text": "short of memory", "level": "warning"},
         {"panel": "history", "title": "Day", "text": "fine", "level": "plain"},
         {"panel": "queue", "title": "Needs you", "text": "held", "level": "danger"}]


def full():
    return answer(waiting(), [dict(one) for one in GATES], attention=ITEMS, lines=LINES)


def sections(found, session=None, several=False):
    """{id: section} of the answer found, for one repository or, several, for every repository with it as alpha."""
    done = queue.finish("alpha", found, session)
    if several: done = queue.combine([("alpha", done, None)], 1000.0, session)
    return {one["id"]: one for one in done["sections"]}


def nested(value):
    """Every object inside value, with the key each is under."""
    found = []
    def walk(key, one):
        if isinstance(one, dict):
            found.append((key, one))
            for name, inside in one.items(): walk(name, inside)
        elif isinstance(one, list):
            for inside in one: walk(key, inside)
    walk(None, value)
    return found


class Sections(unittest.TestCase):
    def test_a_vm_lane_stopped_while_it_waited_for_a_mac_asks_for_no_cleanup(self):
        said = now.environment({"kind": "clean-vm", "profile": "reader", "state": "not-started", "outcome": "no-verdict",
                                "dispatch": "a" * 32})
        self.assertEqual(said, "Requested VM reader · Stopped before a VM started · dispatch aaaaaaaa · No verdict")

    def test_a_run_sent_to_a_vms_mac_says_that_its_original_is_checked_and_an_unknown_one_still_says_so(self):
        sent = {"kind": "clean-vm", "profile": "reader", "physicalHost": "worker", "dispatch": "a" * 32}
        for record, said in (
                ({"state": "sent"}, "VM reader on worker · Sent, not seen there yet · dispatch aaaaaaaa"),
                ({"state": "waiting", "reason": "Awaiting admission"},
                 "Waiting for VM reader on worker · Awaiting admission · dispatch aaaaaaaa"),
                ({"state": "checking"}, "VM reader on worker · Checking the original VM · dispatch aaaaaaaa"),
                ({"state": "unknown", "reason": "Awaiting attempt observation", "next": "qk doctor --check-only"},
                 "Requested VM reader on worker · Placement unknown · Awaiting attempt observation · dispatch aaaaaaaa · "
                 "qk doctor --check-only")):
            with self.subTest(record["state"]): self.assertEqual(now.environment({**sent, **record}), said)

    def test_guest_links_and_completed_receipts_are_scoped_to_the_entry(self):
        from test_support.environment_views import receipt
        guest = {"kind": "clean-vm", "state": "disposing", "profile": "a" * 63, "attempt": "b" * 32,
                 "physicalHost": "worker", "parentId": "hardware", "profileRevision": 2, "elapsedSeconds": 85}
        found = full()
        found["round"]["gates"][0]["isolation"] = guest
        found["recent"] = [queue.entry({"id": "settled", "state": "landed", "agentSession": "s1",
                                        "environmentAttempts": [receipt()]})]
        for several in (True, False):
            mine = sections(found, "s1", several)["queue"]
            link = mine["groups"][0]["gates"][0]["environment"]
            self.assertEqual(link["link"], now.to_admission("alpha", "hardware", "b" * 32))
            self.assertIn("Verifying disposal · 1m 25s", link["text"])
            self.assertIn("Disposal confirmed", mine["finished"][0]["facts"][0])
            other = sections(found, "s2", several)["queue"]
            self.assertNotIn("finished", other)
            self.assertNotIn(guest["profile"], json.dumps(other))

    def test_they_are_plain_json_with_no_markup_styles_or_addresses_of_the_dashboards(self):
        for several in (False, True):
            with self.subTest(several=several):
                found = list(sections(full(), several=several).values())
                self.assertEqual(json.loads(json.dumps(found, allow_nan=False)), found)
                for key, one in nested(found):
                    self.assertEqual({"class", "html", "href", "style", "tag_name"} & set(one), set())
                    if key == "link": self.assertEqual(set(one) - {"to"}, LINKS[one["to"]])
                    if "as" in one: self.assertTrue(set(one) == {"at", "as"} and one["as"] in TIMES, one)
                # A subject that looks like markup is text as it is; nothing else does.
                self.assertEqual(set(re.findall(r"</?\w+>", json.dumps(found))), {"<b>", "</b>"})
                self.assertNotIn("/r/alpha", json.dumps(found))
                self.assertEqual([one["id"] for one in found], ["verdict", "attention", "queue"])

    def test_owner_inbox_prioritizes_owner_holds_and_labels_session_send_backs(self):
        from queuekeeper import recovery
        failures = [{"kind": "send-back", "entry": "a", "state": "failed", "at": 40.0, "log": "gate.log",
                     "subject": "Failed gate", "reason": "Test failed.", "recovery": recovery.for_entry({"id": "a", "state": "failed", "why": "test failed: fix it"})}]
        alpha = queue.finish("alpha", answer(actionableOutcomes=failures, attention=ITEMS))
        beta = queue.finish("beta", answer(actionableOutcomes=[{"kind": "hold", "reason": "Inspect Mac.",
                                                                   "recovery": recovery.for_hold("for the owner: inspect Mac")}]))
        found = queue.combine([("alpha", alpha, None), ("beta", beta, None), ("gamma", None, "unreadable")])["ownerInbox"]
        self.assertEqual(found["summary"], "2 outcomes · 1 queue could not be read")
        self.assertEqual([row["title"] for row in found["rows"]], ["Owner · Held", "Session · Came back"])
        self.assertEqual([row["repository"] for row in found["rows"]], ["beta", "alpha"])
        # Each says why once, in its short form; the whole message is a link away.
        self.assertEqual([(row["text"], row["reason"]) for row in found["rows"]], [("", "Inspect Mac."), ("Failed gate", "Test failed.")])
        self.assertNotIn("fix it", json.dumps(found))
        self.assertEqual(found["rows"][1]["links"][-1]["link"], now.to_log("alpha", "gate.log"))
        self.assertIn("qk queue doctor", found["rows"][0]["detail"]["text"])
        self.assertEqual(now.owner_inbox([])["empty"], "No outstanding outcomes.")
        self.assertIsNone(queue.combine([("alpha", alpha, None)], session="s1")["ownerInbox"])

    def test_the_queue_lists_gates_and_entries_front_to_back(self):
        found = sections(full())["queue"]
        self.assertEqual((found["heading"], found["summary"]), ("Queue", "2 testing · 2 waiting"))
        testing, following = found["groups"]
        self.assertEqual((testing["heading"], testing["summary"], following["heading"], following["summary"]),
                         ("Testing now", "2 entries in 2 runs", "Waiting", "2 entries · in the order it is taken"))
        batch, stacked = testing["gates"]
        self.assertEqual((batch["title"], batch["facts"], batch["time"]), ("Current batch", ["gate", "testing", "this Mac"], {"at": 50.0, "as": "since"}))
        self.assertEqual(batch["bar"], {"from": 50.0, "low": 250, "high": 400, "lateAt": 450.0,
                                    "text": ["Usually 4m–7m (", {"at": 450.0, "as": "time"}, ")"],
                                    "usual": "usually 4–7m", "due": ["ends ~", {"at": 450.0, "as": "time"}], "brief": "testing"})
        # Only the gate lane has a usual range here, and a gate that waits says so rather than its phase.
        self.assertEqual((stacked["title"], stacked["facts"], "bar" in stacked), ("Testing ahead", ["lint", "Waiting"], False))
        # An entry tested in the batch and ahead of it is shown once, by the first gate that tests it.
        self.assertEqual((batch["entries"], batch["shows"], stacked["entries"], stacked["shows"]), (["a1"], ["a1"], ["a1", "a2"], ["a2"]))
        one = testing["rows"][0]
        self.assertEqual((one["pill"], one["title"], one["link"]), ({"text": "testing", "tone": "active"}, "Add <b>bold</b>",
                         {"to": "entry", "repository": "alpha", "entry": "a1"}))
        self.assertEqual(one["facts"], ["a1", ["lands ", "about ", {"at": 3600, "as": "minute"}, " to ", {"at": 7200, "as": "minute"}]])
        self.assertEqual([(row["id"], row["place"], row["title"]) for row in following["rows"]], [("a3", 1, "Three"), ("a4", 2, "a4")])
        # Its time with what it is, for a renderer that draws it alone.
        self.assertEqual((one["time"]["as"], one["age"]), ("since", ["queued ", {"at": one["time"]["at"], "as": "ago"}]))
        self.assertNotIn("empty", testing)
        self.assertNotIn("tag", one)

    def test_an_unknown_estimate_is_left_out_of_a_rows_facts_and_said_on_the_entrys_page(self):
        row = sections(full())["queue"]["groups"][1]["rows"][0]
        self.assertEqual((row["facts"], row["landing"], row["landingBrief"]), (["a3"], "unknown: the queue is held", "can't tell yet"))
        self.assertNotIn("landingBrief", sections(full())["queue"]["groups"][0]["rows"][0])
        facts = {one["label"]: one["text"] for one in now.entry_facts(waiting()[2], "alpha")}
        self.assertEqual((facts["Estimated landing"], facts["Session"]), ("unknown: the queue is held", "s2"))
        self.assertNotIn("Estimated from", facts)
        # A range within one minute is one time.
        self.assertEqual(now.landing({"from": 3600, "to": 3659}), ["about ", {"at": 3600, "as": "minute"}])
        self.assertEqual(now.landing(None), "")

    def test_an_empty_queue_says_so(self):
        for several in (False, True):
            found = sections(answer(), several=several)
            self.assertEqual(set(found), {"verdict", "queue"})
            self.assertEqual([group["empty"] for group in found["queue"]["groups"]],
                             ["Nothing is being tested.", "Nothing is waiting for a round."])
        # A round whose entries are gone still shows its gates, with no line that nothing is tested.
        self.assertNotIn("empty", sections(answer(gates=GATES))["queue"]["groups"][0])

    def test_a_bisect_says_its_halves(self):
        for bisect, said in (({"suspects": 4, "older": 2, "newer": 0}, "bisecting 4 entries: older half 2, newer half waiting for the older"),
                             ({"suspects": 1, "older": 1, "newer": 1}, "bisecting 1 entry: older half 1, newer half 1")):
            found = answer(waiting(), GATES, bisect)
            self.assertEqual(sections(found)["queue"]["groups"][0]["notes"], [said])
            self.assertEqual(sections(found, several=True)["queue"]["groups"][0]["notes"], ["alpha: " + said])

    def test_what_needs_attention_is_the_queues_items_then_the_other_panels_lines_that_press(self):
        found = sections(full())["attention"]
        self.assertEqual((found["heading"], found["summary"]), ("Needs attention", "4 items"))
        self.assertEqual([(row["level"], row["title"]) for row in found["rows"]],
                         [("danger", "Held"), ("warning", "Came back"), ("warning", "Macs"), ("notice", "Flaky")])
        held, back, macs, flaky = found["rows"]
        self.assertEqual((held["text"], "time" in held, held["links"]), ("The queue is held for the owner", False, []))
        self.assertEqual((back["time"], back["reason"], back["detail"]["text"]), ({"at": 40.0, "as": "ago"}, "Its gate failed.", "its gate failed: fix it"))
        self.assertEqual([one["text"] for one in back["links"]], ["Entry", "Log"])
        self.assertEqual(flaky["links"], [{"text": "Issue 7", "link": {"to": "url", "url": "https://x/y/issues/7"}}])
        # A notice needs no one now: it is quiet, with a line a renderer short of room can show in its place.
        self.assertEqual([row.get("quiet", False) for row in found["rows"]], [False, False, False, True])
        self.assertEqual(found["quiet"], "1 flaky test tracked by an issue")
        self.assertEqual(macs["links"], [{"text": "Open", "link": {"to": "panel", "panel": "farm", "repository": "alpha"}}])
        # Where every repository is shown, an item names its own and a shared panel opens for all of them.
        rows = sections(full(), several=True)["attention"]["rows"]
        self.assertEqual((rows[0]["tag"]["repository"], rows[2]["links"][0]["link"]["repository"]), ("alpha", None))
        # A reason that is the whole of it has nothing more to open.
        same = answer(attention=[{**ITEMS[1], "detail": ITEMS[1]["reason"]}])
        self.assertNotIn("detail", sections(same)["attention"]["rows"][0])

    def test_the_quiet_line_counts_the_notices_and_says_whether_an_issue_tracks_each(self):
        flaky = lambda issue=True: {"level": "notice", "title": "Flaky", "text": "t", "links": [
            {"text": "Issue 7", "link": {"to": "url", "url": "https://x/y/issues/7"}}] if issue else []}
        self.assertEqual(now.quiet([flaky(), flaky()]), "2 flaky tests, each tracked by an issue")
        self.assertEqual(now.quiet([flaky(), flaky(issue=False)]), "2 flaky tests")
        self.assertEqual(now.quiet([flaky(), {**flaky(), "title": "Other"}]), "2 notices, each tracked by an issue")

    def test_the_command_asks_no_mac_but_takes_what_is_kept(self):
        from queuekeeper import readings
        from queuekeeper_sections import panes
        readings.store_fleet({"here": {"memory": "normal"}}, {"devices": []}, at=500.0)
        with patch.object(readings, "start") as started:
            source = panes.from_kept([])
        self.assertFalse(started.called)  # asked for no repository, it starts no reading
        self.assertTrue(source.unasked)
        fleet = source.fleet()
        self.assertEqual((fleet.detail, fleet.devices, fleet.at), ({"here": {"memory": "normal"}}, {"devices": []}, 500.0))

    def test_no_worker_and_stuck_are_worded_as_the_queue_panel_says_them(self):
        items = health.attention({"waiting": [{"id": "a"}], "round": {"gates": {"batch": {"lane": "gate", "stuck": "silent"}}}}, [], 1000.0)
        rows = sections(answer(attention=items))["attention"]["rows"]
        self.assertEqual([(row["title"], row["text"]) for row in rows],
                         [("No worker", "1 waiting with no worker; `qk queue resume` starts one"), ("Stuck", "The batch gate: silent")])

    def test_the_verdict_has_its_forecast_and_signs(self):
        found = sections(full())["verdict"]
        self.assertEqual((found["level"], found["label"], found["summary"], found["text"]),
                         ("ok", "All good", "Testing 2 entries. 2 more waiting.", "All is well."))
        self.assertEqual(found["forecast"], {"heading": "Forecast", "text": ["Clears about ", {"at": 900.0, "as": "time"}],
                                             "bar": {"to": 900.0, "late": False, "from": 50.0}})
        sign, = found["signs"]
        self.assertEqual((sign["title"], sign["text"], sign["detail"], sign["link"]),
                         ("Progress", "Testing 2", "testing 2 entries", {"to": "panel", "panel": "queue", "repository": "alpha"}))
        # A sign that is fine is quiet, since the verdict says so already; one that is not is not.
        self.assertTrue(sign["quiet"])
        loud = full()
        loud["health"] = {**loud["health"], "signs": [health.sign("progress", health.WARNING, "stalled", "Stalled")]}
        self.assertNotIn("quiet", sections(loud)["verdict"]["signs"][0])
        slow = full()
        slow["health"] = {**slow["health"], "level": "warning", "forecast": {"waiting": 2, "clearsAt": 20.0}}
        # Slower than usual: around, and late; and with nothing left of the forecast there is no share to fill.
        self.assertEqual(sections(slow)["verdict"]["forecast"], {"heading": "Forecast", "text": ["Clears around ", {"at": 20.0, "as": "time"}],
                                                                 "bar": {"to": 20.0, "late": True}})
        self.assertNotIn("forecast", sections({**full(), "health": {**full()["health"], "forecast": None}})["verdict"])
        unjudged = sections({**full(), "health": None})["verdict"]
        self.assertEqual((unjudged["heading"], unjudged["text"], "label" in unjudged), ("Testing 2 entries", "2 more waiting.", False))

    def test_every_repositorys_pieces_name_their_own(self):
        done = [(name, queue.finish(name, full()), None) for name in ("alpha", "beta")]
        found = {one["id"]: one for one in queue.combine(done, 1000.0)["sections"]}
        self.assertEqual(found["verdict"]["summary"], "2 repositories · 4 testing · 4 waiting")
        testing, following = found["queue"]["groups"]
        # A repository may have two gates, so the title names its role too, which the facts then leave out.
        self.assertEqual([(gate["title"], gate["mark"], gate["facts"][0]) for gate in testing["gates"]],
                         [("alpha · Current batch", "alpha", "gate"), ("alpha · Testing ahead", "alpha", "lint"),
                          ("beta · Current batch", "beta", "gate"), ("beta · Testing ahead", "beta", "lint")])
        self.assertEqual({row["tag"]["text"] for row in testing["rows"]}, {"alpha", "beta"})
        # A place is an entry's in its own repository's queue.
        self.assertEqual([(row["repository"], row["place"]) for row in following["rows"]], [("alpha", 1), ("beta", 1), ("alpha", 2), ("beta", 2)])
        self.assertEqual(following["summary"], "4 entries · oldest first, each in its own repository's queue")

    def test_a_repository_that_cannot_be_read_is_named_in_the_verdict_and_its_error_is_kept_for_needs_attention(self):
        error = "`git rev-parse --path-format=absolute --git-common-dir` exited 128: fatal: not a git repository (or any of the parent directories): .git"
        parts = [("alpha", queue.finish("alpha", full()), None), ("proj", None, error), ("probe", None, "it timed out")]
        found = {one["id"]: one for one in queue.combine(parts, 1000.0)["sections"]}
        text = found["verdict"]["text"]
        # The verdict names them in one clause and never quotes a command or its error.
        self.assertIn("proj and probe cannot be read.", text)
        self.assertNotIn("git", text)
        rows = {row.get("repository"): row for row in found["attention"]["rows"] if row["title"] == "Cannot read"}
        self.assertEqual((rows["proj"]["reason"], rows["proj"]["detail"]["text"]), ("Its folder is no longer a Git checkout.", error))
        self.assertEqual((rows["probe"]["reason"], rows["probe"]["tag"]["repository"]), ("It timed out", "probe"))

    def test_every_repositorys_row_has_its_last_settled_entries_and_the_days_count(self):
        settled = [{"id": f"r{index}", "state": state, "settled": 900.0 - index, "subject": str(index)}
                   for index, state in enumerate(["landed", "removed", "failed", "landed", "conflict", "landed", "landed"])]
        found = full()
        found["recent"] = settled
        found["overview"]["counts"].update(landed=9, cameBack=2)
        row, = queue.combine([("alpha", queue.finish("alpha", found), None)], 1000.0)["repositories"]
        # Newest first, only what landed or came back, queue.LANDED of them, each naming its repository.
        self.assertEqual([(one["id"], one["repository"]) for one in row["recent"]],
                         [("r0", "alpha"), ("r2", "alpha"), ("r3", "alpha"), ("r4", "alpha"), ("r5", "alpha")])
        self.assertEqual(row["settledToday"], 11)

    def test_the_flow_map_is_drawn_from_a_queue_answer(self):
        found = full()
        found["flow"] = {"agents": [{"name": "Claude", "waiting": 2, "testing": 2}], "back": {"id": "a0", "agent": "Claude"},
                         "macs": [{"name": "this Mac", "gates": ["batch"]}]}
        one = flows.model(queue.finish("alpha", found), "alpha")
        self.assertEqual(one["queues"], [{"name": "alpha", "waiting": 2, "testing": 2, "held": False, "worker": True}])
        self.assertEqual((one["agents"][0]["queues"], one["back"]["repository"], one["landed"], one["moving"]), (["alpha"], "alpha", 0, True))
        self.assertEqual(one["macs"], [{"name": "this Mac", "gates": [{"repository": "alpha", "role": "batch"}]}])
        self.assertEqual([(gate["role"], gate["repository"], gate["round"]) for gate in one["gates"]],
                         [("batch", "alpha", "r1"), ("stacked", "alpha", "r1")])
        every = flows.model(queue.combine([(name, queue.finish(name, found), None) for name in ("alpha", "beta")], 1000.0))
        self.assertEqual([one["name"] for one in every["queues"]], ["alpha", "beta"])
        self.assertEqual([(gate["repository"], gate["round"]) for gate in every["gates"]],
                         [("alpha", "r1"), ("alpha", "r1"), ("beta", "r1"), ("beta", "r1")])
        self.assertEqual((every["landed"], every["moving"]), (0, True))

    def test_a_session_has_its_own_entries_their_gates_and_what_concerns_every_session(self):
        for several in (False, True):
            with self.subTest(several=several):
                found = sections(full(), "s2", several)
                testing, following = found["queue"]["groups"]
                self.assertEqual([row["id"] for group in (testing, following) for row in group["rows"]], ["a2", "a3"])
                self.assertEqual({row["session"] for row in testing["rows"] + following["rows"]}, {"s2"})
                self.assertEqual([gate["id"] for gate in testing["gates"]], ["stacked"])
                self.assertEqual(found["queue"]["summary"], "1 testing · 1 waiting")
                self.assertEqual(found["queue"]["brief"], "1 testing · 1 waiting")
                # One entry with an estimate says when it may land; none says so.
                self.assertEqual(sections(full(), "s1", several)["queue"]["brief"], "1 testing · 1 waiting")
                self.assertEqual(sections(full(), "another", several)["queue"]["brief"], "no entries")
                # The place is still the one in the whole queue, and the verdict is the whole queue's.
                self.assertEqual(sections(full(), "s1", several)["queue"]["groups"][1]["rows"][0]["place"], 2)
                self.assertEqual(found["verdict"], sections(full(), None, several)["verdict"])
                # s1's entry that came back is not s2's to see; the hold is.
                titles = [row["title"] for row in found["attention"]["rows"]]
                self.assertEqual(("Held" in titles, "Came back" in titles), (True, False))
                self.assertIn("Came back", [row["title"] for row in sections(full(), "s1", several)["attention"]["rows"]])
                none = sections(full(), "another", several)["queue"]
                self.assertEqual([group["empty"] for group in none["groups"]],
                                 ["None of this session's entries is being tested.", "None of this session's entries waits for a round."])

    def test_a_sessions_one_entry_says_when_it_may_land_and_the_whole_queue_has_no_brief(self):
        alone = [one for one in waiting() if one["id"] == "a1"]
        self.assertEqual(sections(answer(alone), "s1")["queue"]["brief"],
                         ["1 testing", " · lands ", "about ", {"at": 3600, "as": "minute"}, " to ", {"at": 7200, "as": "minute"}])
        self.assertNotIn("brief", sections(full())["queue"])

    def test_a_usual_range_is_said_as_briefly_as_it_reads(self):
        self.assertEqual([now.short_range(low, high) for low, high in ((1080, 1200), (720, 740), (3600, 3900), (20, 50))],
                         ["18–20m", "12m", "1h–1h 5m", "<1m–1m"])

    def test_a_gates_page_says_its_facts_and_what_testing_ahead_means(self):
        facts = {one["label"]: one for one in now.gate_facts(GATES[0], "alpha")}
        self.assertEqual((facts["Status"]["text"], facts["Elapsed"]["text"]), ("Running", {"at": 50.0, "as": "since"}))
        self.assertEqual(facts["Output"]["link"], {"to": "log", "repository": "alpha", "log": "r1-gate.log"})
        self.assertNotIn("Waiting for", facts)
        self.assertEqual([len(now.gate_notes(gate)) for gate in GATES], [0, 1])

    def test_a_fixed_duration_reads_as_a_ticking_one(self):
        self.assertEqual([now.span(seconds) for seconds in (0, 45, 250, 3900, 90061)], ["0s", "45s", "4m 10s", "1h 5m", "1d 1h"])


class FromAQueue(test_dashboard.Fixture):
    def test_a_real_queues_answer_has_the_sections_and_is_filtered_by_the_requests_session(self):
        for name in ("one", "two"):
            self.commit(f"{name}.txt", name)
            self.add(name)
        state = mq.snapshot(self.repo)
        for entry, session in zip(state["waiting"], ("s1", "s2")): entry["agentSession"] = session
        self.one.snapshot = lambda: state
        of = lambda found: next(one for one in found["sections"] if one["id"] == "queue")["groups"][1]["rows"]
        self.assertEqual([row["session"] for row in of(queue.data(self.one, {}))], ["s1", "s2"])
        self.assertEqual([row["session"] for row in of(queue.data(self.one, {"session": "s2"}))], ["s2"])
        self.assertEqual([row["place"] for row in of(queue.everywhere({"project": self.one}, {"session": "s2"}))], [2])
        json.dumps(queue.data(self.one, {}), allow_nan=False)


if __name__ == "__main__": unittest.main()
