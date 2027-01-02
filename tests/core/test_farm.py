"""farm: the Macs beside this one that take work, as their owner adds, renames, pauses and removes them."""
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- isolates this module's host state as every test module's
from queuekeeper import cli, farm, farm_drain, farm_restart, mac_setup, offload_host, remote, resources

STUDIO = {"id": "AAAA-1", "name": "Studio"}
MINI = {"id": "BBBB-2", "name": "Mini"}


class FarmCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        environment = patch.dict(os.environ, {"HEAVY_SLOT_DIR": folder.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name in (offload_host.OWNER, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"): os.environ.pop(name, None)
        self.macs = {"studio.local": STUDIO, "mini.local": MINI}

    def join(self, ssh, *, inspect=False, expected=None):
        if ssh not in self.macs: raise remote.Unreachable(f"{ssh} cannot be reached", f"wake {ssh}")
        if expected: self.assertEqual(expected, self.macs[ssh]["id"])
        return dict(self.macs[ssh])

    def add(self, ssh, name=None, here="HERE-0"):
        return farm.add(ssh, name, join=self.join, here=here)[0]


class DowntimeTests(FarmCase):
    def test_remote_round_trip_keeps_the_senders_rule_with_the_same_name(self):
        self.add("studio.local")
        local = ["downtime", "Studio"]
        window = ["add", "trip", "--start", "2027-01-01T00:00", "--end", "2027-01-02T00:00", "--zone", "UTC"]
        self.assertEqual(farm.main(local + window), 0)
        before = farm.path().read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            def receive(host, words):
                with patch.dict(os.environ, {"HEAVY_SLOT_DIR": folder}):
                    return farm.main(words[1:])

            with patch.object(remote, "toolkit_qk", side_effect=receive):
                self.assertEqual(farm.main(local + ["--remote", *window]), 0)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(farm.main(local + ["--remote"]), 0)
                self.assertIn("trip", output.getvalue())
                self.assertEqual(farm.main(local + ["remove", "trip", "--remote"]), 0)
                self.assertEqual(farm.main(local + ["remove", "trip", "--remote"]), 2)
        self.assertEqual(farm.path().read_bytes(), before)

    def test_remote_schedule_is_the_receivers_here_schedule(self):
        self.add("studio.local")
        before = farm.path().read_bytes()
        target = ["downtime", "Studio", "--remote"]
        window = ["add", "office", "--days", "fri", "--start", "09:00", "--end", "17:00",
                  "--zone", "UTC", "--reason", "owner's desk"]
        with patch.object(remote, "toolkit_qk", return_value=0) as send:
            forwarded = ["add", "office", "--zone=UTC", "--start=09:00", "--end=17:00", "--days=fri",
                         "--reason=owner's desk"]
            for action, expected in ((window, forwarded), ([], ["list"]), (["list"], ["list"]),
                                     (["remove", "office"], ["remove", "office"])):
                self.assertEqual(farm.main(["downtime", "Studio", *action, "--remote"]), 0)
                send.assert_called_once_with("studio.local", ["farm", "downtime", "here", *expected])
                send.reset_mock()
            send.return_value = 255
            self.assertEqual(farm.main(target), 255)
            send.reset_mock()
            for name in ("here", "unknown"):
                self.assertEqual(farm.main(["downtime", name, "--remote"]), 2)
            send.assert_not_called()
        self.assertEqual(farm.path().read_bytes(), before)

    def test_manual_pause_survives_schedule_and_removal(self):
        self.add("studio.local")
        args = ["downtime", "Studio"]
        window = ["add", "holiday", "--start", "2020-01-01T00:00", "--end", "2100-01-01T00:00", "--zone", "UTC"]
        self.assertEqual(farm.main(args + window), 0)
        self.assertFalse(farm.destinations())
        self.assertIn("holiday", farm.resting()["studio.local"])
        farm.pause("Studio", "repair")
        self.assertEqual(farm.main(args + ["remove", "holiday"]), 0)
        self.assertIn("repair", farm.resting()["studio.local"])
        farm.resume("Studio")
        self.assertTrue(farm.destinations())
        self.assertEqual(farm.main(["downtime", "here", *window]), 0)
        self.assertTrue(offload_host.locally_paused())
        self.assertEqual(farm.main(["downtime", "here", "remove", "holiday"]), 0)
        self.assertFalse(offload_host.locally_paused())

    def test_spring_forward_and_overlap(self):
        weekly = dict(days=["sun"], start="01:00", end="04:00", zone="America/New_York", reason=None)
        once = dict(days=[], start="2026-03-08T07:30", end="2026-03-08T09:00", zone="UTC", reason=None)
        rules = {"weekly": weekly, "once": once}
        def at(hour):
            return offload_host.scheduled_downtime(rules, datetime(2026, 3, 8, hour, tzinfo=timezone.utc))
        self.assertIsNone(at(5))
        self.assertIn("09:00", at(6))
        self.assertIn("once", at(8))
        self.assertIsNone(at(9))


class RegistryTests(FarmCase):
    def test_no_file_is_a_farm_with_no_mac(self):
        self.assertEqual((farm.read(), farm.destinations(), remote.configured()), ([], (), None))

    def test_a_mac_is_added_under_its_own_name_or_the_one_given_and_tried_in_the_order_added(self):
        first, second = self.add("studio.local"), self.add("mini.local", "render-box")
        self.assertEqual((first["name"], first["id"], first["ssh"], first["state"]),
                         ("Studio", "AAAA-1", "studio.local", farm.ACTIVE))
        self.assertEqual(second["name"], "render-box")
        self.assertEqual(farm.destinations(), ("studio.local", "mini.local"))
        self.assertEqual((remote.configured(), farm.destinations()), ("studio.local", ("studio.local", "mini.local")))
        # A name reaches its Mac whatever its case; an SSH destination the farm does not name is itself.
        self.assertEqual(farm.destination("RENDER-BOX"), "mini.local")
        self.assertEqual(farm.destination("elsewhere.local"), "elsewhere.local")
        self.assertEqual((farm.named("mini.local"), farm.named("elsewhere.local")), ("render-box", "elsewhere.local"))
        self.assertEqual(remote.chosen("Studio"), "studio.local")

    def test_a_mac_is_added_once_and_never_this_mac_or_one_that_cannot_be_reached(self):
        self.add("studio.local")
        self.macs["studio-wifi.local"] = STUDIO
        for ssh, name, here, said in [
                ("studio.local", None, "HERE-0", "the farm has already"),
                # The same Mac by another route, which its hardware UUID tells.
                ("studio-wifi.local", "other", "HERE-0", "reaches Studio, which the farm has already"),
                ("mini.local", "studio", "HERE-0", "already has a Mac named Studio"),
                ("mini.local", None, "BBBB-2", "reaches this Mac"),
                ("mini.local", "none", "HERE-0", "cannot name a Mac"),
                ("mini.local", "-dash", "HERE-0", "cannot name a Mac"),
                ("-oProxyCommand=evil", None, "HERE-0", "is not an SSH destination")]:
            with self.subTest(ssh=ssh, name=name), self.assertRaisesRegex(ValueError, said):
                self.add(ssh, name, here)
        with self.assertRaises(remote.Unreachable): self.add("away.local")
        self.macs["blank.local"] = {"id": None, "name": "Blank"}
        with self.assertRaisesRegex(ValueError, "hardware UUID"): self.add("blank.local")
        self.assertEqual([mac["name"] for mac in farm.read()], ["Studio"])

    def test_a_renamed_mac_keeps_its_identity_and_its_place(self):
        self.add("studio.local"), self.add("mini.local")
        self.assertEqual(farm.rename("studio", "Desk")["id"], "AAAA-1")
        self.assertEqual([(mac["name"], mac["ssh"]) for mac in farm.read()],
                         [("Desk", "studio.local"), ("Mini", "mini.local")])
        # Its own name in another case is no clash; another Mac's is.
        self.assertEqual(farm.rename("desk", "DESK")["name"], "DESK")
        with self.assertRaisesRegex(ValueError, "already has a Mac named Mini"): farm.rename("DESK", "mini")
        with self.assertRaisesRegex(ValueError, r"no Mac named Studio \(its Macs: DESK, Mini\)"): farm.rename("Studio", "x")

    def test_a_paused_mac_takes_no_work_until_it_is_resumed(self):
        self.add("studio.local"), self.add("mini.local")
        mac, before = farm.pause("Studio", "its disk is being replaced")
        self.assertEqual((mac["pausedBecause"], before), ("its disk is being replaced", None))
        self.assertEqual((remote.configured(), farm.destinations()), ("mini.local", ("mini.local",)))
        self.assertIn("paused (its disk is being replaced; by no named session, ", farm.line(farm.find("studio")))
        # Named, it is still reached, as setup and a check of it need.
        self.assertEqual(remote.chosen("Studio"), "studio.local")
        self.assertNotIn("pausedBecause", farm.resume("Studio"))
        self.assertEqual(farm.destinations(), ("studio.local", "mini.local"))

    def test_a_removed_mac_is_gone_unless_work_this_mac_sent_still_runs_there(self):
        self.add("studio.local"), self.add("mini.local")
        with self.assertRaisesRegex(ValueError, r"Studio still runs work this Mac sent it \(run-7\).*qk farm pause Studio"):
            farm.remove("studio", running=lambda ssh: ["run-7"] if ssh == "studio.local" else [])
        self.assertEqual(len(farm.read()), 2)
        self.assertEqual(farm.remove("studio")["name"], "Studio")
        self.assertEqual([mac["name"] for mac in farm.read()], ["Mini"])
        with self.assertRaisesRegex(ValueError, "no Mac named Studio"): farm.find("Studio")
        # It can be added again, last in the order.
        self.add("studio.local")
        self.assertEqual(farm.destinations(), ("mini.local", "studio.local"))

    def test_a_file_that_is_no_farm_stops_what_reads_it(self):
        farm.path().parent.mkdir(parents=True, exist_ok=True)
        for text in ["", "[]", '{"version": 2, "macs": []}', '{"version": 1, "macs": [{"name": "x"}]}',
                     '{"version": 1, "macs": [{"name": "a", "ssh": "h", "state": "asleep"}]}',
                     json.dumps({"version": 1, "macs": [{"name": "a", "ssh": "h", "state": "active"},
                                                        {"name": "A", "ssh": "i", "state": "active"}]})]:
            with self.subTest(text):
                farm.path().write_text(text)
                with self.assertRaisesRegex(ValueError, "farm.json"): remote.configured()

    def test_no_mac_to_reach_is_refused(self):
        with self.assertRaisesRegex(ValueError, "qk farm add DESTINATION"): remote.chosen()

    def test_only_a_live_dispatcher_s_run_counts_as_running_there(self):
        records = remote.dispatch_records()
        records.mkdir(parents=True)
        start = remote.resources.process_start(os.getpid())
        for journal, host, pid, began in [("live", "studio.local", os.getpid(), start), ("dead", "studio.local", os.getpid(), "long ago"),
                                          ("other", "mini.local", os.getpid(), start)]:
            (records / f"{journal}.json").write_text(json.dumps({"journal": journal, "host": host, "pid": pid, "start": began}))
        (records / "torn.json").write_text("{")
        self.assertEqual(remote.running_on("studio.local"), ["live"])


class PauseRecordTests(FarmCase):
    """Who paused a farm Mac, why and when, kept until it is resumed (vocaro/queuekeeper#427)."""
    AT = datetime(2026, 11, 30, 13, 39, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.add("studio.local"), self.add("mini.local")

    def qk(self, *arguments, owner=""):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": owner}): return CommandTests.qk(self, *arguments)

    def test_the_session_is_the_one_qk_devices_would_name(self):
        for environment, owner in (({offload_host.OWNER: "a", "CODEX_THREAD_ID": "b", "CLAUDE_CODE_SESSION_ID": "c"}, "a"),
                                   ({"CODEX_THREAD_ID": "b", "CLAUDE_CODE_SESSION_ID": "c"}, "b"),
                                   ({"CLAUDE_CODE_SESSION_ID": "c"}, "c"), ({}, None)):
            with self.subTest(environment), patch.dict(os.environ, environment):
                status, output, error = CommandTests.qk(self, "pause", "studio")
                self.assertEqual((status, error), (0, ""))
                self.assertIn(f"paused (no reason given; by {owner or 'no named session'}, ", output)
                self.assertEqual(farm.find("Studio")[farm.PAUSE]["owner"], owner)
                self.assertEqual(CommandTests.qk(self, "resume", "studio")[1], "Resumed Studio  active  ssh studio.local\n")
                self.assertEqual(set(farm.find("Studio")), {"id", "name", "ssh", "state", "added"})

    def test_every_other_change_to_the_farm_keeps_the_record(self):
        farm.pause("Studio", "gate pass\non the workstation", owner="flexolio", now=self.AT)
        kept = {"reason": "gate pass on the workstation", "owner": "flexolio", "at": "2026-11-30T13:39:00Z"}
        self.macs["third.local"] = {"id": "CCCC-3", "name": "Third"}
        with farm.changing() as macs: farm.find("mini", macs)["foreground"] = True
        for change in (lambda: self.add("third.local"), lambda: farm.rename("Studio", "Desk"), lambda: farm.pause("Mini"),
                       lambda: farm.resume("Mini"), lambda: farm.mark_foreground("Mini", mark=lambda ssh, on: {}),
                       lambda: farm.keep_device_record("Desk"), lambda: farm.remove("Third")):
            change()
            self.assertEqual(json.loads(farm.path().read_text())["macs"][0][farm.PAUSE], kept)
        self.assertEqual(json.loads(self.qk("list", "--json")[1])["macs"][0][farm.PAUSE], kept)
        self.assertIn("Desk  paused (gate pass on the workstation; by flexolio, 2026-11-30T13:39:00Z)  ssh studio.local\n",
                      self.qk("list")[1])

    def test_a_second_pause_keeps_the_first_ones_record_and_says_so(self):
        self.qk("pause", "studio", "--reason", "gate pass", owner="first")
        kept = farm.find("Studio")
        for words, owner in (((), "second"), (("--reason", "mine"), "second"), (("--reason", "mine"), ""), ((), "first")):
            with self.subTest(words=words, owner=owner):
                status, output, error = self.qk("pause", "studio", *words, owner=owner)
                self.assertEqual((status, error), (0, ""))
                self.assertIn("Already paused: Studio  paused (gate pass; by first, ", output)
                self.assertIn("this one is not recorded", output)
                self.assertEqual(farm.find("Studio"), kept)
        status, output, error = self.qk("pause", "studio", "--reason", "disk swap", owner="first")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Changed the reason it is paused, which was gate pass: Studio  paused (disk swap; by first, ", output)
        self.assertEqual(farm.find("Studio")[farm.PAUSE]["at"], kept[farm.PAUSE]["at"])

    def rewrite(self, change):
        """Change Studio in the farm file as an earlier Queuekeeper, which knows nothing of PAUSE, would."""
        found = json.loads(farm.path().read_text())
        change(found["macs"][0])
        farm.path().write_text(json.dumps(found))

    def test_a_pause_an_earlier_queuekeeper_made_says_that_it_was_not_recorded(self):
        self.rewrite(lambda mac: mac.update(state="paused"))
        self.assertIn("Studio  paused (who paused it, why and when were not recorded)  ssh", self.qk("list")[1])
        # It stays so: the session that paused it again is not known to be the one that stopped the work.
        self.assertIn("Already paused: Studio", self.qk("pause", "studio", "--reason", "mine", owner="second")[1])
        self.assertNotIn(farm.PAUSE, farm.find("Studio"))
        self.rewrite(lambda mac: mac.update(pausedBecause="on loan"))
        self.assertIn("Studio  paused (on loan; who paused it and when were not recorded)  ssh", self.qk("list")[1])

    def test_a_later_pause_by_an_earlier_queuekeeper_is_not_put_down_to_the_first_session(self):
        for reason in (None, "gate pass"):
            for again in (None, "its own"):
                with self.subTest(reason=reason, again=again):
                    farm.pause("Studio", reason, owner="first")

                    def resumed(mac):
                        mac["state"] = "active"
                        mac.pop("pausedBecause", None)
                    self.rewrite(resumed)
                    self.assertNotIn(farm.PAUSE, farm.find("Studio"))

                    def paused(mac):
                        mac["state"] = "paused"
                        mac.pop("pausedBecause", None)
                        if again: mac["pausedBecause"] = again
                    self.rewrite(paused)
                    self.assertEqual(farm.pause_record(farm.find("Studio")),
                                     {"recorded": False, "reason": again, "owner": None, "at": None})
                    farm.resume("Studio")

    def test_a_record_of_another_shape_is_no_record(self):
        for found in ("first", {"owner": "first"}, {"reason": None, "owner": 7, "at": "2026-11-30T13:39:00Z"}):
            with self.subTest(found):
                self.rewrite(lambda mac: mac.update(state="paused", pausedBecause="", pause=found))
                self.assertFalse(farm.pause_record(farm.find("Studio"))["recorded"])

    def test_doctor_names_each_paused_mac(self):
        farm.pause("Studio", "gate pass", owner="flexolio", now=self.AT)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(remote, "compare_hosts", return_value={"host": None, "errors": [], "unchecked": [],
                                                                    "pythonCrashes": {}}), \
                patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                patch.object(cli, "source_identity", return_value={}), \
                patch.object(offload_host, "host_health", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            Path(directory, "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                "integration": "direct-main", "lanes": {"gate": {"command": ["true"], "timeout": 60}}}))
            cli.main(["--project", directory, "doctor"])
        self.assertEqual([warning for warning in json.loads(output.getvalue())["warnings"] if "is paused" in warning],
                         ["Studio is paused (gate pass; by flexolio, 2026-11-30T13:39:00Z) and is offered no work until "
                          "`qk farm resume Studio`"])


class FarmPauseTests(FarmCase):
    def setUp(self):
        super().setUp()
        self.add("studio.local")
        self.add("mini.local")
        self.folders = {}
        for ssh in self.macs:
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            self.folders[ssh] = folder.name
        self.away = set()
        operator = patch.object(offload_host, "environment_operator")
        operator.start()
        self.addCleanup(operator.stop)

    def receive(self, host, request, timeout):
        if host in self.away: raise remote.Unavailable("offline")
        with patch.dict(os.environ, {"HEAVY_SLOT_DIR": self.folders[host]}), \
                patch.object(offload_host, "hardware_id", return_value=self.macs[host]["id"]):
            return offload_host.answer(request)

    def command(self, *args, expected=0):
        with patch.object(remote, "ask", side_effect=self.receive), \
                patch.object(offload_host, "hardware_id", return_value="HERE-0"), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            self.assertEqual(cli.main(list(args)), expected, output.getvalue())
        return output.getvalue()

    def test_three_macs_drain_and_keep_independent_pauses(self):
        farm.pause("Mini", "repair")
        original = farm.path().read_bytes()
        with resources.Admission("running", timeout=2):
            report = self.command("pause", "--why", "network repair")
            for target in ("here", "Studio", "Mini"): self.assertIn(target + ": paused", report)
            self.assertIn("network repair", report)
        self.command("pause")
        for directory in [os.environ["HEAVY_SLOT_DIR"], *self.folders.values()]:
            with patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
                with self.assertRaisesRegex(TimeoutError, "farm paused"):
                    with resources.Admission("new", timeout=0): self.fail("admitted")
        self.command("resume")
        self.command("resume")
        self.assertEqual(farm.path().read_bytes(), original)
        for directory in [os.environ["HEAVY_SLOT_DIR"], *self.folders.values()]:
            with patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
                self.assertFalse(offload_host.farm_pauses())
                with resources.Admission("again", timeout=2): pass

    def test_partial_change_can_be_retried_even_after_removal(self):
        self.away.add("mini.local")
        self.assertIn("Mini: offline", self.command("pause", expected=1))
        self.assertTrue(offload_host.locally_paused())
        self.away.clear()
        self.command("pause")
        farm.remove("Mini")
        self.away.add("mini.local")
        self.assertIn("Partial resume", self.command("resume", expected=1))
        self.assertTrue(offload_host.locally_paused())
        self.away.clear()
        self.assertIn("Mini: farm pause lifted", self.command("resume"))
        self.assertFalse(offload_host.locally_paused())

    def test_an_independent_stop_and_manual_pause_survive_resume(self):
        offload_host.local_pause().touch()
        with patch.object(offload_host, "hardware_id", return_value="HERE-0"):
            offload_host.change_farm_pause("HERE-0", "elsewhere", "independent")
        self.command("pause")
        self.assertIn("independent", self.command("resume"))
        self.assertEqual(offload_host.farm_pauses(), {"elsewhere": "independent"})
        self.assertTrue(offload_host.local_pause().exists())

    def test_a_waiter_already_asking_keeps_its_place_until_resume(self):
        with patch.object(offload_host, "hardware_id", return_value="HERE-0"):
            def change(reason):
                offload_host.change_farm_pause("HERE-0", "HERE-0", reason)

            admission = resources.Admission("waiting", timeout=10)
            attempt = admission._attempt
            turns = []

            def attempt_again():
                if not turns: change("repair")
                admitted = attempt()
                turns.append(admitted)
                if not admitted:
                    self.assertIn("repair", admission.waiting)
                    change(None)
                return admitted

            with patch.object(admission, "_attempt", side_effect=attempt_again), patch.object(admission, "poll", .01):
                with admission: self.assertEqual(turns, [False, True])

    def test_a_lane_cannot_change_the_farm(self):
        with patch.object(offload_host, "environment_operator", side_effect=ValueError("only the operator")):
            self.assertIn("only the operator", self.command("pause", expected=1))
            self.assertFalse(offload_host.farm_pauses())

    def test_wrong_mac_is_never_changed(self):
        self.macs["mini.local"] = {"id": "NEW", "name": "Mini"}
        self.assertIn("identity", self.command("pause", expected=1))
        with patch.dict(os.environ, {"HEAVY_SLOT_DIR": self.folders["mini.local"]}):
            self.assertFalse(offload_host.farm_pauses())


class CommandTests(FarmCase):
    def qk(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error, \
                patch.object(remote, "join", side_effect=self.join), \
                patch.object(mac_setup, "ac_power") as power, \
                patch.object(offload_host, "hardware_id", return_value="HERE-0"):
            status = cli.main(["farm", *arguments])
            if arguments[:1] == ("add",) and status == 0:
                power.assert_called_once_with(arguments[1], self.macs[arguments[1]]["id"], plan=False)
        return status, output.getvalue(), error.getvalue()

    def test_pause_here_drains_and_keeps_the_farm_available(self):
        self.add("studio.local")
        with resources.Admission("running", timeout=2):
            self.assertEqual(self.qk("pause", "here")[0], 0)
            self.assertIn("paused", self.qk("list")[1])
            self.assertEqual(len(farm.active()), 1)
            self.assertIn("paused", remote.spare(offload_host.capacity(), "here"))
        with self.assertRaisesRegex(TimeoutError, "paused"):
            with resources.Admission("another project", timeout=0):
                self.fail("paused Mac took work")
        self.assertEqual(self.qk("resume", "here")[0], 0)
        with resources.Admission("after resume", timeout=2):
            pass

    def test_the_owner_adds_lists_renames_pauses_resumes_and_removes_a_mac(self):
        self.assertEqual(self.qk(), (0, "The farm has no Mac beside this one: add one with `qk farm add DESTINATION`\n", ""))
        self.macs["studio.local"] = {**STUDIO, "moved": True, "from": "/Users/o/Development/build-host",
                                     "to": "/Users/o/Development/queuekeeper-farm", "linked": "/Users/o/Development/build-host"}
        status, output, error = self.qk("add", "studio.local")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(output.splitlines(), [
            "Added Studio  active  ssh studio.local",
            "Moved /Users/o/Development/build-host there to /Users/o/Development/queuekeeper-farm, with its checkouts",
            "Linked /Users/o/Development/build-host there to it, for build state that still names the old path",
            "Next, give it the tools the lanes need: `qk farm setup Studio`",
            "If lanes may take its screen, say so in its settings: `qk farm foreground Studio`"])
        self.assertEqual(self.qk("add", "mini.local", "--name", "render")[0], 0)
        self.assertEqual(self.qk("rename", "render", "Render-Box"), (0, "render is now Render-Box\n", ""))
        status, output, error = self.qk("pause", "render-box", "--reason", "on loan")
        self.assertEqual((status, error), (0, ""))
        self.assertRegex(output, r"\APaused Render-Box  paused \(on loan; by no named session, [-0-9T:]+Z\)  ssh mini\.local\n\Z")
        self.assertEqual(self.qk("list")[1], "Studio  active  ssh studio.local\n" + output.removeprefix("Paused "))
        self.assertEqual([(mac["name"], mac["state"]) for mac in json.loads(self.qk("list", "--json")[1])["macs"]],
                         [("Studio", "active"), ("Render-Box", "paused")])
        self.assertEqual(self.qk("resume", "Render-Box")[1], "Resumed Render-Box  active  ssh mini.local\n")
        status, output, error = self.qk("remove", "studio")
        self.assertEqual((status, error), (0, ""))
        self.assertIn(f"Removed Studio. Its checkouts stay on it, under ~/{remote.ROOT}", output)
        self.assertEqual(self.qk("list")[1], "Render-Box  active  ssh mini.local\n")

    def test_the_owner_marks_a_mac_for_foreground_work_in_that_macs_own_settings(self):
        """The foreground mark alone, on any Mac (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): a Mac
        takes foreground work when its own settings say so, which `qk farm foreground NAME` writes there. Until then
        the mark was in this Mac's farm.json, and while it marked none the farm's first Mac took foreground work."""
        self.macs["studio.local"], self.macs["mini.local"] = STUDIO, MINI
        marks = {}

        def ask(host, request, **options):
            if host == "away.local": raise remote.Unreachable(f"{host} cannot be reached", f"wake {host}")
            marks[host] = request["markForeground"]
            return {"mac": host, "takes": {"foreground": marks[host]}, "file": f"/Users/o/{host}/mac-settings.json"}

        reading = lambda host, **options: {"takes": {"foreground": marks.get(host, False)}}
        self.qk("add", "studio.local")
        self.qk("add", "mini.local")
        with patch.object(remote, "ask", side_effect=ask), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=reading):
            # No Mac's settings say so: none takes foreground work, the farm's first Mac no more than another.
            self.assertEqual(remote.foreground_hosts(), ())
            status, output, error = self.qk("foreground", "mini")
            self.assertEqual((status, error), (0, ""))
            self.assertEqual(output.splitlines(), [
                f"{MINI['name']} takes foreground work, by its settings (/Users/o/mini.local/mac-settings.json)",
                f"Foreground lanes now go to: {MINI['name']}"])
            self.assertEqual((marks, remote.foreground_hosts()), ({"mini.local": True}, ("mini.local",)))
            # The mark is the Mac's, and this Mac's farm.json holds none; one an earlier toolkit left is taken out.
            self.assertNotIn("foreground", farm.find("mini"))
            with farm.changing() as macs: farm.find("studio", macs)["foreground"] = True
            self.qk("foreground", "studio")
            self.assertNotIn("foreground", farm.find("studio"))
            self.assertEqual(remote.foreground_hosts(), ("studio.local", "mini.local"))
            self.assertEqual(self.qk("list")[1], "Studio  active  ssh studio.local\nMini  active  ssh mini.local\n")
            # A marked Mac that is paused takes none, and the mark comes off with --off.
            self.qk("pause", "studio")
            self.assertEqual(remote.foreground_hosts(), ("mini.local",))
            self.qk("resume", "studio")
            output = self.qk("foreground", "mini", "--off")[1]
            self.assertIn(f"{MINI['name']} takes no foreground work, by its settings", output)
            self.assertIn("Foreground lanes now go to: Studio\n", output)
            # The Mac this runs on is marked as any other is, in its own settings.
            status, output, error = self.qk("foreground", "here")
            self.assertEqual((status, error), (0, ""))
            here = offload_host.mac_settings()
            self.assertEqual((here["takes"]["foreground"], here["set"]), (True, ["foreground"]))
            self.assertEqual(output.splitlines(), [f"This Mac takes foreground work, by its settings ({here['file']})",
                                                   "Foreground lanes now go to: Studio, this Mac"])
            self.assertIn("Foreground lanes now go to: Studio\n", self.qk("foreground", "this", "--off")[1])
            self.assertFalse(offload_host.mac_settings()["takes"]["foreground"])
        # A Mac that cannot be reached is not marked, and one that is no Mac of the farm is refused.
        self.macs["away.local"] = {"id": "AWAY-1", "name": "Away"}
        self.qk("add", "away.local")
        with patch.object(remote, "ask", side_effect=ask), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=reading):
            status, output, error = self.qk("foreground", "away")
            self.assertEqual((status, output), (2, ""))
            self.assertIn("away.local cannot be reached", error)
            status, output, error = self.qk("foreground", "nobody")
            self.assertEqual(status, 2)
            self.assertIn("the farm has no Mac named nobody", error)

    def test_the_owner_keeps_a_simulator_runtime_on_a_mac_in_that_macs_own_settings(self):
        """`qk farm keep-runtime` (vocaro/queuekeeper#729): list, add and remove, here and on another Mac."""
        self.macs["studio.local"] = STUDIO
        self.qk("add", "studio.local")
        path = offload_host.mac_settings()["file"]
        Path(path).write_text(json.dumps({"labels": ["gpu"], "later": 1}))
        self.assertEqual(self.qk("keep-runtime", "here"),
                         (0, f"This Mac keeps no simulator runtimes, by its settings ({path})\n", ""))
        kept = f"This Mac keeps these simulator runtimes, by its settings ({path}):\n  24B5110a: Qualified for a test\n"
        self.assertEqual(self.qk("keep-runtime", "here", "24B5110a", "--reason", " Qualified for a test "), (0, kept, ""))
        self.assertEqual(self.qk("keep-runtime", "here"), (0, kept, ""))
        # What else the file says stays.
        self.assertEqual(json.loads(Path(path).read_text()),
                         {"labels": ["gpu"], "later": 1, "keepRuntimes": {"24B5110a": "Qualified for a test"}})
        said = []
        self.assertEqual(resources.limits_main([], out=said.append), 0)
        self.assertIn("keeps simulator runtimes: 24B5110a (Qualified for a test)", said)
        self.assertIn("keeps no simulator runtimes", self.qk("keep-runtime", "here", "24B5110a", "--off")[1])
        self.assertEqual(json.loads(Path(path).read_text()), {"labels": ["gpu"], "later": 1})
        for words, why in ((("24B5110a",), "Give --reason"), (("24B5110a", "--off", "--reason", "x"), "--off takes no --reason"),
                           (("--off",), "Give the runtime's BUILD"), (("iOS 27.2", "--reason", "x"), "is no runtime build")):
            with self.subTest(words):
                status, output, error = self.qk("keep-runtime", "here", *words)
                self.assertEqual((status, output), (2, ""))
                self.assertIn(why, error)
        # Another Mac answers with its own program, which this Mac sends it.
        sent = []
        def ask(host, request, **options):
            sent.append((host, request))
            done = subprocess.run([sys.executable, "-I", offload_host.__file__, json.dumps(request)], capture_output=True,
                                  text=True, timeout=host_isolation.stretched(30))
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)
        with patch.object(remote, "ask", side_effect=ask):
            status, output, error = self.qk("keep-runtime", "studio", "24B5110a", "--reason", "Qualified")
            self.assertEqual((status, error), (0, ""))
            self.assertIn("Studio keeps these simulator runtimes", output)
            self.assertIn("24B5110a: Qualified", self.qk("keep-runtime", "studio")[1])
            Path(path).write_text("{")
            status, output, error = self.qk("keep-runtime", "studio", "24B5110a", "--off")
        self.assertEqual(sent[:2], [("studio.local", {"keepRuntime": {"build": "24B5110a", "reason": "Qualified"}}),
                                    ("studio.local", {"keepRuntime": {}})])
        self.assertEqual((status, output), (2, ""))
        self.assertIn("Studio's settings were not changed: Invalid Mac settings", error)
        self.assertEqual(Path(path).read_text(), "{")

    def test_a_refusal_says_why_and_changes_nothing(self):
        status, output, error = self.qk("add", "away.local")
        self.assertEqual((status, output), (2, ""))
        self.assertEqual(error, "qk farm: away.local cannot be reached\nqk farm: to fix it, wake away.local\n")
        self.assertEqual(self.qk("pause", "nobody")[0], 2)
        self.assertFalse(farm.path().exists())

    def test_what_a_mac_left_unmoved_or_unrepaired_is_said(self):
        self.macs["studio.local"] = {**STUDIO, "moved": False, "left": "~/Development/build-host stays while a run holds it"}
        self.assertIn("Not moved there: ~/Development/build-host stays while a run holds it\n", self.qk("add", "studio.local")[1])
        self.macs["mini.local"] = {**MINI, "moved": True, "from": "a", "to": "b", "unrepaired": ["source.git: no"]}
        self.assertIn("A checkout there was not repaired: source.git: no\n", self.qk("add", "mini.local")[1])


class DeviceRecordTests(FarmCase):
    """Which Mac's device record keeps physical-device reservations: this Mac's unless farm.json names another (the
    owner's decision, 2026-11-27, vocaro/queuekeeper#211)."""

    def record(self, deferred=None, physical=()):
        return patch.object(offload_host, "device_record", return_value={"path": "/r.json", "deferredTo": deferred,
                                                                         "physical": list(physical)})

    qk = CommandTests.qk

    def setUp(self):
        super().setUp()
        self.add("studio.local")
        self.add("mini.local")

    def test_this_mac_keeps_it_unless_the_farm_names_another_which_follows_a_rename(self):
        self.assertIsNone(farm.device_record())
        with self.record():
            self.assertEqual(self.qk("device-record"), (0, "Device record: kept by this Mac\n", ""))
            status, output, error = self.qk("device-record", "studio")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Device record: kept by Studio", output)
        self.assertIn("make it match with `qk devices defer Studio`", output)
        self.assertEqual(farm.device_record()["ssh"], "studio.local")
        # The Macs, their order and their states are as they were; a rename and a pause keep the setting.
        self.assertEqual(farm.destinations(), ("studio.local", "mini.local"))
        farm.rename("Studio", "Desk")
        farm.pause("Mini")
        self.assertEqual(farm.device_record()["name"], "Desk")
        self.assertEqual(json.loads(farm.path().read_text())[farm.DEVICE_RECORD], {"id": "AAAA-1", "name": "Desk"})
        with self.record(deferred="Desk"):
            self.assertIn("Device record: kept by Desk", self.qk("list")[1])
            self.assertEqual(json.loads(self.qk("list", "--json")[1])[farm.DEVICE_RECORD], "Desk")
            status, output, _ = self.qk("device-record", "here")
        self.assertEqual(status, 0)
        self.assertIn("make it match with `qk devices defer --end`", output)
        self.assertIsNone(farm.device_record())
        self.assertNotIn(farm.DEVICE_RECORD, json.loads(farm.path().read_text()))

    def test_the_keeper_moves_only_while_this_macs_record_holds_no_physical_device(self):
        with self.record(physical=["iPhone"]):
            status, _, error = self.qk("device-record", "studio")
        self.assertEqual(status, 2)
        self.assertIn("holds the physical device of iPhone: release it before Studio keeps the record", error)
        self.assertIsNone(farm.device_record())

    def test_the_keeper_is_not_removed_and_a_setting_that_names_no_mac_stops_what_reads_it(self):
        with self.record(): self.qk("device-record", "studio")
        status, _, error = self.qk("remove", "studio")
        self.assertEqual(status, 2)
        self.assertIn("Studio keeps the farm's device record: name another keeper first", error)
        found = json.loads(farm.path().read_text())
        found[farm.DEVICE_RECORD] = {"id": "GONE-9", "name": "Gone"}
        farm.path().write_text(json.dumps(found))
        with self.assertRaisesRegex(ValueError, "the device record is kept by .*Gone.*, which is no Mac of the farm"):
            farm.device_record()
        with self.assertRaises(remote.Unavailable): remote.device_keeping("mini.local", "Here")

    def test_a_run_defers_another_macs_record_to_the_keeper_and_sets_up_nothing_on_the_keeper(self):
        # The setup is whichever platform plugin provides the device slot now, so it is read at the time.
        setup = lambda mac: remote.plugins.DEVICES.remote_setup(mac)
        self.assertEqual(remote.device_keeping("studio.local", "Here"), ("Here", setup("Here")))
        with self.record(): self.qk("device-record", "studio")
        self.assertEqual(remote.device_keeping("studio.local", "Here"), (None, []))
        self.assertEqual(remote.device_keeping("mini.local", "Here"), ("Studio", setup("Studio")))

    def doctor(self, host, ours, theirs):
        report = {"errors": [], "unchecked": []}
        remote.compare_device_records(report, host, {"name": "Here", "deviceRecord": ours}, {"deviceRecord": theirs})
        return report

    def test_doctor_holds_every_record_to_the_keeper(self):
        none = {"deferredTo": None, "physical": []}
        # This Mac keeps it: as before the setting.
        self.assertEqual(self.doctor("studio.local", none, {"deferredTo": "Here", "physical": []}),
                         {"errors": [], "unchecked": []})
        with self.record(): self.qk("device-record", "studio")
        # The keeper holds devices and defers to no Mac; this Mac and every other defer to it.
        keeper = {"deferredTo": None, "physical": ["iPad"]}
        self.assertEqual(self.doctor("studio.local", {"deferredTo": "Studio", "physical": []}, keeper),
                         {"errors": [], "unchecked": []})
        self.assertEqual(self.doctor("mini.local", {"deferredTo": "Studio", "physical": []},
                                     {"deferredTo": "Studio", "physical": []}), {"errors": [], "unchecked": []})
        errors = self.doctor("studio.local", {"deferredTo": None, "physical": ["iPhone"]},
                             {"deferredTo": "Here", "physical": []})["errors"]
        self.assertEqual(len(errors), 3, errors)
        self.assertIn("this Mac's device record defers physical devices to no Mac, but the farm names Studio", errors[0])
        self.assertIn("`devices defer Studio` here", errors[0])
        self.assertIn("this Mac's device record holds the physical device of iPhone, which only Studio's", errors[1])
        self.assertIn("studio.local's device record defers physical devices to Here, but the farm names it as the "
                      "Mac whose record keeps them", errors[2])
        errors = self.doctor("mini.local", {"deferredTo": "Studio", "physical": []},
                             {"deferredTo": "Here", "physical": ["iPad"]})["errors"]
        self.assertIn("mini.local's device record holds the physical device of iPad, which only Studio's", errors[0])
        self.assertIn("defers physical devices to Here, not the farm's keeper (Studio)", errors[1])
        self.assertIn("`devices defer Studio --replace` there", errors[1])


class LaneFitTests(FarmCase):
    """`qk doctor` warns of a lane no Mac of the farm takes by its own settings: its labels, or its kind of work
    (remote.unplaceable_lanes, vocaro/queuekeeper#224). A Mac that cannot be read is unknown, never one that lacks."""
    LANES = {"build": {"command": ["true"]},
             "gate": {"command": ["true"], "resource": "exclusive", "wholeHost": True},
             "suite": {"command": ["true"], "wholeHost": True},
             "unity": {"command": ["true"], "labels": ["unity-license"]},
             "story": {"command": ["true"], "model": True},
             "screen": {"command": ["true"], "foreground": True},
             "parts": {"command": ["true"], "resource": "self", "labels": ["unity-license"]}}

    qk = CommandTests.qk

    def setUp(self):
        super().setUp()
        self.add("studio.local"), self.add("mini.local")
        self.asked = []

    def settings(self, file, takes=None, labels=()):
        return {"takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False, **(takes or {})},
                "takesSet": sorted(takes or {}), "labels": list(labels), "settingsFile": f"/Users/o/{file}/mac-settings.json"}

    def warnings(self, here, there, lanes=None):
        def read(host):
            self.asked.append(host)
            if isinstance(there[host], Exception): raise there[host]
            return there[host]
        return remote.unplaceable_lanes({"lanes": lanes or self.LANES}, read_here=lambda: here, read_there=read)

    def test_a_lane_no_mac_takes_is_named_with_what_it_needs_and_what_each_mac_has(self):
        here = self.settings("here", {"wholeHost": False, "model": False})
        there = {"studio.local": self.settings("studio", {"wholeHost": False}, ["apple-m5-max"]),
                 "mini.local": self.settings("mini", {"wholeHost": False, "exclusive": False})}
        found = {warning.split(":")[0]: warning for warning in self.warnings(here, there)}
        # Each Mac is read once, however many lanes ask, all at once and so in no set order.
        self.assertEqual(sorted(self.asked), ["mini.local", "studio.local"])
        self.assertEqual(sorted(found), ["screen", "suite", "unity"])
        self.assertEqual(found["unity"],
            "unity: the lane needs a Mac of the farm that has the label unity-license, and none does, so the lane "
            "cannot run: this Mac lacks the label unity-license that the work needs (its labels: none, by its settings "
            "(/Users/o/here/mac-settings.json)); Studio lacks the label unity-license that the work needs (its labels: "
            "apple-m5-max, by its settings (/Users/o/studio/mac-settings.json)); Mini lacks the label unity-license "
            "that the work needs (its labels: none, by its settings (/Users/o/mini/mac-settings.json)); give a Mac what "
            "the lane needs in its mac-settings.json, or correct the lane")
        self.assertIn("suite: the lane needs a Mac of the farm that takes whole-host gates, and none does", found["suite"])
        self.assertIn("Studio takes no whole-host gates, by its settings (/Users/o/studio/mac-settings.json)", found["suite"])
        self.assertIn("takes foreground work, and none does", found["screen"])
        self.assertIn("or `qk farm foreground NAME` for foreground work", found["screen"])
        # The positive controls beside them: Studio takes exclusive work and this Mac's limits model runs aside,
        # Studio and Mini take them; an ordinary heavy lane and a self lane are never judged.
        for name in ("gate", "story", "build", "parts"): self.assertNotIn(name, found)
        # A lane, and a group by its lanes', that needs labels and a kind says both, and each Mac's labels.
        lanes = {"group": {"parallel": ["unity", "suite"], "wholeHost": True, "resource": "exclusive"},
                 "unity": self.LANES["unity"], "suite": self.LANES["suite"]}
        there["mini.local"] = self.settings("mini", {"exclusive": False}, ["unity-license"])
        [group] = [warning for warning in self.warnings(here, there, lanes) if warning.startswith("group")]
        self.assertIn("the lane needs a Mac of the farm that takes exclusive work and has the label unity-license", group)
        self.assertIn("Mini takes no exclusive work, by its settings (/Users/o/mini/mac-settings.json) (its labels: "
                      "unity-license)", group)

    def test_a_lane_some_mac_takes_is_not_named_and_nothing_is_read_when_no_lane_needs_it(self):
        here = self.settings("here")
        there = {"studio.local": self.settings("studio", {"foreground": True}),
                 "mini.local": self.settings("mini", labels=["unity-license"])}
        self.assertEqual(self.warnings(here, there), [])
        # A project whose lanes need nothing a Mac may decline asks no Mac at all.
        self.asked.clear()
        self.assertEqual(self.warnings(here, there, {"build": self.LANES["build"], "parts": self.LANES["parts"]}), [])
        self.assertEqual(self.asked, [])

    def test_a_mac_that_cannot_be_read_is_unknown_and_never_said_to_lack(self):
        here = self.settings("here")
        # Mini cannot be reached, and Studio's toolkit reports no settings, as one before them.
        there = {"studio.local": {"slots": 3, "slotsMax": 9, "busy": []},
                 "mini.local": remote.Unreachable("mini.local cannot be reached", "wake it")}
        unity, screen = sorted(self.warnings(here, there), reverse=True)
        self.assertIn("screen: the lane needs a Mac of the farm that takes foreground work, and none that could be "
                      "read does, so it runs only if Studio or Mini does", screen)
        self.assertTrue(unity.startswith("unity: the lane needs a Mac of the farm that has the label unity-license, "
                                         "and none that could be read does, so it runs only if Studio or Mini does: "
                                         "this Mac lacks the label unity-license"), unity)
        self.assertIn("whether Studio takes it is unknown: its toolkit does not report its settings", unity)
        self.assertIn("whether Mini takes it is unknown: mini.local cannot be reached", unity)
        self.assertNotIn("Mini lacks", unity)
        self.assertNotIn("Studio lacks", unity)
        # One Mac that is read and takes it is enough, whatever the others.
        there["studio.local"] = self.settings("studio", {"foreground": True}, labels=["unity-license"])
        self.assertEqual(self.warnings(here, there), [])
        # This Mac's own settings that cannot be read are unknown too.
        there["studio.local"] = self.settings("studio", {"foreground": True})
        [unity] = self.warnings("Invalid Mac settings: /x is not JSON", there)
        self.assertIn("whether this Mac takes it is unknown: Invalid Mac settings: /x is not JSON", unity)

    def test_the_macs_are_read_at_once_so_doctor_waits_about_one_read_not_their_sum(self):
        # vocaro/queuekeeper#224, the owner's decision of 2026-11-19: a Mac that is asleep must not make doctor slow.
        self.macs["air.local"] = {"id": "CCCC-3", "name": "Air"}
        self.add("air.local")
        here, there = self.settings("here"), {host: self.settings(host, {"foreground": True}, ["unity-license"])
                                              for host in ("studio.local", "mini.local", "air.local")}
        def slow(host):
            time.sleep(0.5)
            return there[host]
        began = time.monotonic()
        found = remote.unplaceable_lanes({"lanes": self.LANES}, read_here=lambda: here, read_there=slow, limit=5)
        elapsed = time.monotonic() - began
        self.assertEqual(found, [])
        self.assertLess(elapsed, 1.2, "three reads of 0.5 s each took their sum, not one read")
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertEqual(remote.SETTINGS_TIMEOUT, 10)

    def test_a_mac_that_does_not_answer_in_time_is_unknown_and_never_said_to_lack(self):
        here = self.settings("here")
        released = threading.Event()
        self.addCleanup(released.set)
        def read(host):
            if host == "mini.local":
                released.wait(30)  # asleep: it answers only after doctor stops waiting
                return self.settings("mini", {"foreground": True}, ["unity-license"])
            return self.settings("studio")
        began = time.monotonic()
        unity, screen = sorted(remote.unplaceable_lanes({"lanes": self.LANES}, read_here=lambda: here,
                                                        read_there=read, limit=0.3), reverse=True)
        self.assertLess(time.monotonic() - began, 2)
        self.assertIn("so it runs only if Mini does", unity)
        self.assertIn("whether Mini takes it is unknown: it did not answer in 0.3s", unity)
        self.assertIn("Studio lacks the label unity-license", unity)
        self.assertNotIn("Mini lacks", unity)
        self.assertIn("whether Mini takes it is unknown: it did not answer in 0.3s", screen)
        self.assertNotIn("Mini takes no", screen)

    def test_a_lane_that_stays_here_is_judged_by_this_macs_settings_alone(self):
        lanes = {"local": {"command": ["true"], "here": "it reads this Mac's keychain", "labels": ["unity-license"]},
                 "screen": {"command": ["true"], "here": "it uses this Mac's display", "foreground": True}}
        there = {"studio.local": self.settings("studio", labels=["unity-license"]), "mini.local": self.settings("mini")}
        [local] = self.warnings(self.settings("here"), there, lanes)
        self.assertTrue(local.startswith("local: the lane needs this Mac, where the lane says it runs, that has the "
                                         "label unity-license, and none does"), local)
        self.assertNotIn("Studio", local)
        # Its foreground runs within the owner's window whatever the settings say, so it is not judged by them.
        self.assertFalse(any(warning.startswith("screen") for warning in self.warnings(self.settings("here"), there, lanes)))
        self.assertEqual(self.warnings(self.settings("here", labels=["unity-license"]), there, lanes), [])

    def test_doctor_warns_of_the_lane_by_this_macs_own_settings_file(self):
        (offload_host.admission_directory() / offload_host.MAC_SETTINGS).write_text(json.dumps({"labels": ["other"]}))
        with farm.changing() as macs: macs.clear()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(remote, "compare_hosts", return_value={"host": None, "errors": [], "unchecked": [],
                                                                    "pythonCrashes": {}}), \
                patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                patch.object(cli, "source_identity", return_value={}), \
                patch.object(offload_host, "host_health", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            Path(directory, "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                "integration": "direct-main", "lanes": {"gate": {"command": ["true"], "timeout": 60},
                                                        "unity": {"command": ["true"], "timeout": 60,
                                                                  "labels": ["unity-license"]}}}))
            cli.main(["--project", directory, "doctor"])
        warnings = json.loads(output.getvalue())["warnings"]
        [unity] = [warning for warning in warnings if warning.startswith("unity:")]
        self.assertIn("this Mac lacks the label unity-license that the work needs (its labels: other, by its "
                      f"settings ({offload_host.admission_directory() / offload_host.MAC_SETTINGS}))", unity)
        self.assertFalse([warning for warning in warnings if warning.startswith("gate:")])


class AdoptRootTests(unittest.TestCase):
    """A Mac joining the farm moves the directory it kept under its earlier name, with its checkouts in use again."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.old, self.new = self.home / offload_host.EARLIER_ROOT, self.home / remote.ROOT

    def git(self, *arguments):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        done = subprocess.run(["git", *arguments], capture_output=True, text=True, env=environment)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def warm(self):
        """A repository under the earlier root with a commit and one checkout of it in slot 0."""
        source, repository = self.home / "source", self.old / "repositories/source.git"
        self.git("init", "--quiet", str(source))
        (source / "file.txt").write_text("warm\n")
        self.git("-C", str(source), "add", "file.txt")
        self.git("-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "one")
        self.git("clone", "--quiet", "--bare", str(source), str(repository))
        checkout = self.old / "checkouts/source/0/source"
        self.git("--git-dir", str(repository), "worktree", "add", "--detach", "--quiet", str(checkout), "HEAD")
        (self.old / "git-credentials").write_text("token\n")
        return self.git("-C", str(source), "rev-parse", "HEAD")

    def test_the_directory_moves_whole_and_its_checkouts_work_where_they_now_are(self):
        commit = self.warm()
        found = offload_host.adopt_root(remote.ROOT, home=self.home)
        self.assertEqual(found, {"moved": True, "from": str(self.old), "to": str(self.new), "linked": str(self.old)})
        # The old path stays as a link, for build state that recorded it, such as Xcode's of a package's artifacts.
        self.assertTrue(self.old.is_symlink())
        self.assertEqual(self.old.resolve(), self.new)
        self.assertEqual((self.old / "checkouts/source/0/source/file.txt").read_text(), "warm\n")
        self.assertEqual((self.new / "git-credentials").read_text(), "token\n")
        checkout = self.new / "checkouts/source/0/source"
        self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), commit)
        self.assertEqual(self.git("-C", str(checkout), "status", "--porcelain"), "")
        listed = self.git("--git-dir", str(self.new / "repositories/source.git"), "worktree", "list", "--porcelain")
        self.assertIn(f"worktree {checkout}", listed)
        self.assertNotIn("prunable", listed)
        # Asked again, as a Mac added again is, there is nothing left to move.
        self.assertEqual(offload_host.adopt_root(remote.ROOT, home=self.home), {"moved": False})
        # A Mac moved before the link was made is given it when it is added again, and one with no checkouts is not.
        self.old.unlink()
        self.assertEqual(offload_host.adopt_root(remote.ROOT, home=self.home), {"moved": False, "linked": str(self.old)})
        self.assertEqual(self.old.resolve(), self.new)
        self.old.unlink()
        shutil.rmtree(self.new / "checkouts")
        self.assertEqual(offload_host.adopt_root(remote.ROOT, home=self.home), {"moved": False})
        self.assertFalse(self.old.is_symlink())

    def test_an_unrelated_earlier_directory_is_not_moved(self):
        self.old.mkdir(parents=True)
        (self.old / "notes.txt").write_text("keep")
        found = offload_host.adopt_root(remote.ROOT, home=self.home)
        self.assertFalse(found["moved"])
        self.assertIn("does not have a recognizable earlier farm layout", found["left"])
        self.assertEqual((self.old / "notes.txt").read_text(), "keep")
        self.assertFalse(self.new.exists())

    def test_nothing_moves_onto_a_directory_that_exists_or_from_under_a_run(self):
        self.warm()
        self.new.mkdir(parents=True)
        found = offload_host.adopt_root(remote.ROOT, home=self.home)
        self.assertEqual(found["moved"], False)
        self.assertIn("exists already", found["left"])
        self.new.rmdir()
        start = remote.resources.process_start(os.getpid())
        (self.old / "checkouts/source/0.lock").write_text(json.dumps({"pid": os.getpid(), "start": start}))
        found = offload_host.adopt_root(remote.ROOT, home=self.home)
        self.assertEqual(found["moved"], False)
        self.assertIn(f"while a run holds a checkout in it (process {os.getpid()})", found["left"])
        self.assertTrue(self.old.is_dir())
        # A lock whose run has ended, as every used slot keeps, holds nothing back.
        (self.old / "checkouts/source/0.lock").write_text(json.dumps({"pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970"}))
        self.assertTrue(offload_host.adopt_root(remote.ROOT, home=self.home)["moved"])

    def test_a_mac_says_which_mac_it_is_as_it_joins(self):
        with patch.dict(os.environ, {offload_host.HARDWARE_VARIABLE: "CCCC-3"}), \
                patch.object(offload_host, "mac_name", return_value="Loft"), \
                patch.object(offload_host.Path, "home", return_value=self.home):
            self.assertEqual(offload_host.answer({"join": {"root": remote.ROOT}}), {"id": "CCCC-3", "name": "Loft", "moved": False})


class DrainTests(FarmCase):
    """`qk farm pause NAME --wait`, with the receiver's own answer (farm_restart.call) and reading faked."""
    DRAINED, WAITING = {"status": "drained"}, {"status": "waiting", "message": farm_restart.ADMISSIONS_LEFT}
    GATE = {"label": "gate", "pid": 41, "heldSeconds": 720, "process": "running", "origin": {"repository": "reader"}}
    LANE = {"label": "ui lane", "pid": 42, "waitedSeconds": 65}

    def setUp(self):
        super().setUp()
        self.add("studio.local")
        self.sent, self.record, self.answers, self.readings = [], {"devices": {}}, [], []
        for target, name, value in (
                (farm_restart, "identity", lambda: "HERE-0"), (farm_restart, "call", self.call),
                (remote, "running_on", lambda host: self.sent), (remote, "admissions_there", self.read),
                (offload_host, "device_record_whole", lambda: self.record), (farm_drain, "POLL", 0)):
            patched = patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def call(self, mac, request, **_):
        self.assertEqual((mac["name"], request["phase"]), ("Studio", "plan"))  # it asks, and never applies
        return self.next(self.answers)

    def read(self, host):
        found = self.next(self.readings)
        return {"holders": [], "waiters": [], "checkpoints": [], **found}

    @staticmethod
    def next(found):
        """The next of found, the last again and again; an exception is raised and a function called."""
        one = found.pop(0) if len(found) > 1 else found[0]
        if callable(one): one = one()
        if isinstance(one, Exception): raise one
        return one

    def qk(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            status = cli.main(["farm", "pause", "Studio", *arguments])
        return status, output.getvalue(), error.getvalue()

    def test_a_mac_in_service_is_paused_and_the_wait_ends_once_it_has_drained(self):
        self.answers, self.readings = [self.WAITING, self.WAITING, self.DRAINED], [{"holders": [self.GATE], "waiters": [self.LANE]}]
        status, output, error = self.qk("--reason", "moving it", "--wait")
        self.assertEqual(status, 0)
        self.assertRegex(output, r"\APaused Studio  paused \(moving it; .*\n"
                                 r"Studio has drained: .* until `qk farm resume Studio`\n\Z")
        self.assertEqual(error.count("running for 12m"), 1, error)  # said once while nothing changes
        self.assertIn("gate, PID 41 (from repository reader)", error)
        self.assertIn("(0s): 1 running and 1 waiting there\n", error)
        self.assertIn("waiting for 1m", error)
        self.assertEqual(farm.find("Studio")["state"], farm.PAUSED)

    def test_a_mac_already_paused_keeps_its_record_and_is_waited_for(self):
        farm.pause("Studio", "other work", owner="other")
        before, self.answers = farm.pause_record(farm.find("Studio")), [self.DRAINED]
        status, output, _ = self.qk("--reason", "mine", "--wait")
        self.assertEqual((status, farm.pause_record(farm.find("Studio"))), (0, before))
        self.assertIn("Already paused", output)

    def test_one_still_busy_at_the_limit_ends_75_naming_what_runs_and_stays_paused(self):
        self.answers, self.readings = [self.WAITING], [{"holders": [self.GATE], "waiters": [self.LANE]}]
        status, output, _ = self.qk("--wait", "--limit", "0", "--json")
        found = json.loads(output)
        self.assertEqual((status, found["status"], found["mac"]), (75, "busy", "Studio"))
        self.assertEqual([(one["label"], one["pid"], one["seconds"], one["from"]) for one in found["running"]],
                         [("gate", 41, 720, "repository reader")])
        self.assertEqual([(one["label"], one["seconds"]) for one in found["waiting"]], [("ui lane", 65)])
        self.assertEqual(farm.find("Studio")["state"], farm.PAUSED)

    def test_work_this_mac_sent_and_reservations_it_keeps_hold_the_wait(self):
        self.answers, self.readings = [self.DRAINED], [{}]
        self.sent = ["journal"]
        self.assertEqual(self.qk("--wait", "--limit", "0")[0], 75)
        self.sent, self.record = [], {"devices": {"iPad": {"state": "reserved", "ownerChatID": "session 9",
                                                          "reservedAt": "2026-12-24T08:00:00Z"}}}
        status, output, _ = self.qk("--wait", "--limit", "0")
        self.assertEqual(status, 75)
        self.assertIn("iPad held by session 9 since 2026-12-24T08:00:00Z", output)

    def test_one_resumed_during_the_wait_ends_1_and_is_not_paused_again(self):
        def resumed():
            farm.resume("Studio")
            return self.DRAINED
        self.answers = [self.WAITING, resumed]
        self.readings = [{"holders": [self.GATE]}]
        status, output, _ = self.qk("--wait")
        self.assertEqual((status, farm.find("Studio")["state"]), (1, farm.ACTIVE))
        self.assertIn("was resumed during the wait", output)

    def test_one_out_of_reach_is_never_taken_for_drained_and_is_asked_again(self):
        away = farm_restart.Unconfirmed("advice", "ssh: no route")
        self.answers, self.readings = [away], [remote.Unreachable("studio.local did not answer", "wake it")]
        status, output, _ = self.qk("--wait", "--limit", "0")
        self.assertEqual(status, 75)
        self.assertIn("did not confirm by the limit that it has drained: studio.local did not answer.", output)
        self.answers = [away, self.DRAINED]
        self.assertEqual(self.qk("--wait")[0], 0)

    def test_an_entry_that_will_not_end_by_itself_ends_the_wait_with_its_recovery(self):
        for process, more, why in (("ended", {}, "its process has ended"), ("unknown", {}, "cannot be checked"),
                                   ("running", {"stranded": True}, "it is uncertain")):
            with self.subTest(process=process):
                orphan = {**self.GATE, "process": process, **more}
                # While other work runs, the wait goes on; once only the orphan is left, it ends.
                self.answers = [self.WAITING]
                self.readings = [{"holders": [orphan, {**self.GATE, "pid": 43}]}, {"holders": [orphan], "waiters": [self.LANE]},
                                 {"holders": [orphan]}]
                status, output, error = self.qk("--wait")
                self.assertEqual(status, 1)
                self.assertIn("will not drain by itself", output)
                self.assertIn(why, error)
                self.assertIn("`qk admissions recover 41 --host studio.local`", error)

    def test_a_wait_that_cannot_be_judged_is_refused_before_the_mac_is_paused(self):
        for arguments in (("--limit", "5"), ("--json",), ("--wait", "--limit", "-1"), ("--wait", "--limit", "nan")):
            with self.subTest(arguments=arguments): self.assertEqual(self.qk(*arguments)[0], 2)
        with patch.object(farm, "device_record", return_value={"id": "THIRD", "name": "third"}):
            self.assertEqual(self.qk("--wait")[0], 2)
        self.assertEqual(farm.find("Studio")["state"], farm.ACTIVE)

    def test_a_pause_without_the_wait_asks_no_mac(self):
        self.assertEqual(self.qk()[0], 0)  # self.answers is empty, so a question would fail


class OfflineTests(FarmCase):
    """remote.offline: which failure to read a Mac is a deliberate absence. connection() itself runs."""

    def judge(self, name="studio.invalid", port="22", *, state=farm.PAUSED, sent=(), lost=None, error=None, **settings):
        with patch.object(remote, "ssh_settings", return_value={"hostname": name, "port": str(port), **settings}), \
                patch.object(remote, "running_on", return_value=list(sent)), \
                patch.object(remote, "local_network_lost", return_value=lost):
            return remote.offline({"name": "Studio", "ssh": "studio.local", "state": state},
                                  error or remote.Unreachable("studio.local did not answer", "wake it"))

    def test_only_a_paused_mac_that_is_away_with_none_of_this_macs_work_is_offline(self):
        self.assertEqual(self.judge(), ("studio.local did not answer", None))
        self.assertEqual(self.judge(state=farm.ACTIVE), (None, None))
        self.assertEqual(self.judge(error=remote.Misconfigured("login refused", "fix it")), (None, None))
        self.assertEqual(self.judge(error=remote.Unavailable("no reading")), (None, None))
        for more, why in (({"sent": ["journal"]}, "1 run this Mac sent there"), ({"lost": "macOS denies it"}, "macOS denies it"),
                          ({"proxyjump": "bastion"}, "through a proxy")):
            away, said = self.judge(**more)
            self.assertIsNone(away)
            self.assertIn(why, said)

    def test_a_mac_whose_port_takes_or_refuses_a_connection_is_there(self):
        with socket.create_server(("127.0.0.1", 0)) as listening:
            port = listening.getsockname()[1]
            self.assertIn("still answers", self.judge("127.0.0.1", port)[1])
        self.assertIn("still answers", self.judge("127.0.0.1", port)[1])  # closed now, so refused

    def test_counting_a_missed_gate_reconnect_needs_silence_from_ssh_and_every_address(self):
        host = "studio.local"
        self.add(host)
        farm.pause("Studio", "going away")
        down = "ssh: connect to host studio.local port 22: Host is down"
        silent = {"addresses": [{"outcome": "No route to host"}, {"outcome": "no answer in 1 s"}]}
        with patch.object(remote, "connection", return_value=silent) as probe, \
                patch.object(remote, "local_network_lost", return_value=None) as denied:
            for failure in ("ssh: connect to host studio.local port 22: Connection refused",
                            "Host key verification failed.", "Connection timed out during banner exchange",
                            "client_loop: send disconnect: Broken pipe"):
                self.assertFalse(remote.paused_gate_unreachable(host, failure), failure)
            probe.assert_not_called()
            for failure in (down, "ssh: connect to host studio.local port 22: Operation timed out",
                            "ssh: connect to host studio.local port 22: No route to host"):
                self.assertTrue(remote.paused_gate_unreachable(host, failure), failure)
            denied.return_value = "macOS denies it"
            with patch.object(remote, "off_local_network", return_value=False):
                self.assertFalse(remote.paused_gate_unreachable(host, down))
            denied.return_value = None
            for answer in ("connected", "Connection refused", "Operation not permitted", "Network is down"):
                probe.return_value = {"addresses": [*silent["addresses"], {"outcome": answer}]}
                self.assertFalse(remote.paused_gate_unreachable(host, down), answer)
            for unknown in ({"unchecked": "proxy"}, {"unresolved": "unknown host"}, {"addresses": []}):
                probe.return_value = unknown
                self.assertFalse(remote.paused_gate_unreachable(host, down), unknown)
            probe.side_effect = OSError("cannot open a socket")
            self.assertFalse(remote.paused_gate_unreachable(host, down))


if __name__ == "__main__":
    unittest.main()


class RestartTests(FarmCase):
    def test_cancel_before_receiver_apply_preserves_pause(self):
        self.add("studio.local")
        with patch.object(farm_restart, "identity", return_value="HERE-0"), \
                patch.object(farm_restart, "call", return_value={"status": "waiting", "message": "busy"}) as call, \
                patch.object(remote, "running_on", return_value=[]):
            self.assertEqual(farm.main(["restart", "Studio", "--apply", "--wait", "0"]), 75)
            self.assertEqual(farm.find("Studio")["state"], farm.PAUSED)
            self.assertIsNotNone(farm.find("Studio").get("restart"))
            self.assertEqual(farm.main(["restart", "Studio", "--cancel"]), 0)
            self.assertEqual(call.call_count, 1)
            self.assertIsNone(farm.find("Studio").get("restart"))
            self.assertEqual(farm.find("Studio")["state"], farm.PAUSED)

    def test_verified_restart_preserves_prior_pause(self):
        self.add("studio.local")
        farm.pause("Studio", "other work", owner="other")
        original = farm.pause_record(farm.find("Studio"))
        with patch.object(farm_restart, "identity", return_value="HERE-0"), \
                patch.object(farm_restart, "call", side_effect=[{"status": "drained"}, {"status": "requested"},
                                                              {"status": "complete"}]), \
                patch.object(remote, "running_on", return_value=[]), \
                patch.object(offload_host, "device_record_whole", return_value={"devices": {}}):
            self.assertEqual(farm.main(["restart", "Studio", "--apply"]), 75)
            with self.assertRaisesRegex(ValueError, "maintenance operation"):
                farm.resume("Studio")
            self.assertEqual(farm.main(["restart", "Studio", "--verify"]), 0)
        self.assertEqual(farm.pause_record(farm.find("Studio")), original)

    def test_a_restart_waits_for_shared_devices_and_not_for_this_macs_simulators(self):
        self.add("studio.local")
        holder = {"pid": 7, "start": "then"}
        simulator = {"state": "reserved", "activeRun": False, "device": "F2AD39EE-E8CF-445E-ABC4-5E59E515CA20",
                     offload_host.HOLDER: holder, offload_host.ALONE: True}
        phone = {"state": "reserved", "activeRun": False, "device": "00008122-001D48AE118A801C"}
        record = {"devices": {"Pool iPhone 1": simulator}}
        with patch.object(farm_restart, "identity", return_value="HERE-0"), \
                patch.object(farm_restart, "call", side_effect=[{"status": "drained"}, {"status": "requested"},
                                                              {"status": "complete"}]) as call, \
                patch.object(remote, "running_on", return_value=[]), \
                patch.object(offload_host, "device_record_whole", side_effect=lambda: record):
            self.assertEqual(farm.main(["restart", "Studio", "--apply"]), 75)
            self.assertEqual(call.call_count, 2)
            for name, held in (("a device", phone), ("a marked device", {**simulator, offload_host.PHYSICAL_DEVICE: True}),
                               ("a legacy device with a holder", {**phone, offload_host.HOLDER: holder}),
                               ("the foreground", {"state": "reserved", "activeRun": True}), ("an unreadable entry", None)):
                with self.subTest(held=name):
                    record = {"devices": {"Pool iPhone 1": simulator, "other": held}}
                    self.assertEqual(farm.main(["restart", "Studio", "--verify"]), 75)
                    self.assertEqual(call.call_count, 2)
            record = {"devices": {"Pool iPhone 1": simulator}, "queues": {"iPad": [{"pid": 8}]}}
            self.assertEqual(farm.main(["restart", "Studio", "--verify"]), 75)
            record = {"devices": {"Pool iPhone 1": simulator}, "queues": {"iPad": []}}
            self.assertEqual(farm.main(["restart", "Studio", "--verify"]), 0)
        self.assertEqual(farm.find("Studio")["state"], farm.ACTIVE)
        self.assertTrue(farm_restart.devices_held(record))  # the restarting Mac's own simulators still count there

    def test_relogin_needs_same_boot_and_different_login(self):
        old = {"logout": True, "boot": "first", "login": 5}
        self.assertFalse(farm_restart.changed(old, "first", {"login": 5}))
        self.assertFalse(farm_restart.changed(old, "second", {"login": 6}))
        self.assertFalse(farm_restart.changed(old, "first", {"login": None}))
        self.assertTrue(farm_restart.changed(old, "first", {"login": 6}))


    def test_receiver_records_one_graceful_request_and_verifies_actual_return(self):
        from types import SimpleNamespace
        request = {"version": 1, "phase": "apply", "parent": "RECEIVER", "sender": "SENDER",
                   "id": "a" * 32, "profile": None, "logout": False, "automatic": True,
                   "retryAttended": False}
        current = {"login": 42, "user": farm_restart.pwd.getpwuid(os.getuid()).pw_name,
                   "uid": os.getuid(), "state": "unlocked"}
        reading = {"state": "observed", "holders": [], "waiters": [], "checkpoints": [],
                   "limits": {"slotsMax": 2}, "unattributed": []}
        with patch.object(farm_restart, "identity", return_value="RECEIVER"), \
                patch.object(offload_host, "hardware_id", return_value="RECEIVER"), \
                patch.object(farm_restart, "boot", return_value="old") as boot, \
                patch.object(farm_restart, "console", return_value=current) as console, \
                patch.object(offload_host, "admissions_now", return_value=reading), \
                patch.object(offload_host, "output", return_value="FileVault is Off."), \
                patch.object(offload_host, "device_record_whole", return_value={"devices": {}}), \
                patch.object(farm_restart, "checkout_root", return_value=Path(os.environ["HEAVY_SLOT_DIR"]) / "checkouts"), \
                patch.object(farm_restart, "LIMIT", 0), \
                patch.object(farm_restart.subprocess, "run", return_value=SimpleNamespace(returncode=0,
                    stdout=json.dumps({"problems": [], "keychain": {"status": "unlocked"}}))) as run, \
                patch.object(offload_host, "memory_level", return_value=1), \
                patch.object(os, "getloadavg", return_value=(0.0, 0.0, 0.0)):
            expired = farm_restart.receiver(request)
            self.assertEqual(expired["status"], "requested")
            self.assertIn("dismiss any outstanding prompt", expired["message"])
            self.assertIn("--apply --retry-attended", expired["message"])
            self.assertTrue(offload_host.maintenance_pending())
            repeated = farm_restart.receiver(request)
            self.assertEqual(repeated["status"], "requested")
            self.assertIn("Do not repeat an automatic request", repeated["message"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/osascript", "-e",
                                                    'tell application "System Events" to restart'])
            verify = dict(request, phase="verify", automatic=False)
            with self.assertRaisesRegex(ValueError, "change has not been observed"):
                farm_restart.receiver(verify)
            boot.return_value = "new"
            console.return_value = dict(current, user="other")
            with self.assertRaisesRegex(ValueError, "original SSH account"):
                farm_restart.receiver(verify)
            console.return_value = current
            self.assertEqual(farm_restart.receiver(verify)["status"], "complete")
            self.assertFalse(offload_host.maintenance_pending())
            self.assertEqual(farm_restart.receiver(request)["status"], "complete")
            self.assertEqual(run.call_count, 3)
            self.assertIn("readiness.py", run.call_args_list[1].args[0][1])
            self.assertIn("restart_check()", run.call_args.args[0][-1])

    def test_new_pause_during_maintenance_survives_verify(self):
        self.add("studio.local")
        with patch.object(farm_restart, "identity", return_value="HERE-0"), \
                patch.object(farm_restart, "call", side_effect=[{"status": "drained"}, {"status": "requested"},
                                                              {"status": "complete"}]), \
                patch.object(remote, "running_on", return_value=[]), \
                patch.object(offload_host, "device_record_whole", return_value={"devices": {}}):
            self.assertEqual(farm.main(["restart", "Studio", "--apply"]), 75)
            farm.pause("Studio", "other hold", owner="another session")
            self.assertEqual(farm.main(["restart", "Studio", "--verify"]), 0)
        self.assertEqual(farm.find("Studio")["state"], farm.PAUSED)
        self.assertEqual(farm.pause_record(farm.find("Studio"))["owner"], "another session")
