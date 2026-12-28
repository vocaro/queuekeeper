"""Which of this Mac and a farm Mac gets a lane that needs a declared toolchain (vocaro/queuekeeper#706)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import host_isolation  # noqa: F401
from test_support import apple_host  # noqa: F401
from queuekeeper import merge_queue as mq, remote, resources
from queuekeeper.config import load
from test_support.remote_farm import RemoteCase, commit_all, git

shard_by = "class"

# A Mac has the tool while the folder $2 holds a file named for it: there, for the Mac whose home is $1, or here.
HAS_TOOL = 'if [ "$HOME" = "$1" ]; then mac=there; else mac=here; fi; test -e "$2/$mac"'


class ToolchainPlacement(RemoteCase):
    """This Mac and the farm's `fake`, which is offered a lane first, with a toolkit and records of its own. The lane
    writes which of them ran it, and fails on a change that holds bad."""
    def setUp(self):
        super().setUp()
        base = self.project.parent
        self.ran = base / "ran"
        # Each test's own: tests that run at once must not give and take one another's tool.
        self.tools = base / "tools"
        self.tools.mkdir()
        declared = {"tools": {"tools": {"tool": {"verify": {
            "command": ["sh", "-c", HAS_TOOL, "sh", str(self.home), str(self.tools)]}}}}}
        command = [sys.executable, "-c", (
            "import os, sys\nfrom pathlib import Path\n"
            f"with open({str(self.ran)!r}, 'a') as ran:\n"
            f"    ran.write('there ' if os.environ['HOME'] == {str(self.home)!r} else 'here ')\n"
            "print('Ran 1 tests')\n"
            "sys.exit(1 if Path('bad').exists() else 0)")]
        self.settings = {"schemaVersion": 1, "name": "Example", "toolchains": declared,
                         "queue": {"followLandings": False},
                         "lanes": {"gate": {"parallel": ["part"]}, "part": {"command": command, "labels": ["tools"]}}}
        (self.project / "queuekeeper.json").write_text(json.dumps(self.settings))
        commit_all(self.project)
        git(self.project, "branch", "-M", "main")
        git(self.project, "config", "user.name", "Test")
        git(self.project, "config", "user.email", "test@example.com")
        origin = base / "origin.git"
        git(self.project, "clone", "-q", "--bare", ".", str(origin))
        git(self.project, "remote", "add", "origin", str(origin))
        git(self.project, "fetch", "-q", "origin")
        self.said = StringIO()
        for change in (patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(self.toolkit)}), patch.object(mq.Queue, "start"),
                       patch.object(mq.Worker, "settle", return_value=None)):
            change.start()
            self.addCleanup(change.stop)

    def tool(self, *places):
        """Give the tool to the Macs places, here or there, and to no other."""
        for place in ("here", "there"):
            if place in places: (self.tools / place).touch()
            else: (self.tools / place).unlink(missing_ok=True)

    def gates(self):
        return self.ran.read_text().split() if self.ran.exists() else []

    def change(self, branch, *files):
        git(self.project, "switch", "-q", "-c", branch, "origin/main")
        for name in files or (branch,): (self.project / name).write_text(branch)
        commit_all(self.project)

    def land(self, *branches, rounds=1):
        with contextlib.redirect_stdout(self.said):
            entries = [mq.add(self.project, branch) for branch in branches]
            worker = mq.Worker(mq.Queue(self.project))
            for _ in range(rounds):
                worker.round()
                states = [mq.Queue(self.project).read(entry)["state"] for entry in entries]
                if not set(states) & {"queued", "testing"}: break
        return states

    def suite_failing(self, where):
        """Land a gate that is one unittest suite, whose only test fails on the Mac where, here or there, once the
        project holds bad."""
        settings = {**self.settings, "lanes": {"gate": {"command": ["qk", "unittest", "-s", "tests"],
                                                        "labels": ["tools"]}}}
        git(self.project, "switch", "-q", "-C", "main", "origin/main")
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        (self.project / "tests").mkdir(exist_ok=True)
        (self.project / "tests/test_place.py").write_text(
            "import os, unittest\n\n\nclass Place(unittest.TestCase):\n    def test_place(self):\n"
            f"        place = 'there' if os.environ['HOME'] == {str(self.home)!r} else 'here'\n"
            f"        with open({str(self.ran)!r}, 'a') as ran: ran.write(place + ' ')\n"
            f"        self.assertFalse(place == {where!r} and os.path.exists('bad'))\n")
        commit_all(self.project)
        git(self.project, "push", "-q", "origin", "main")
        git(self.project, "fetch", "-q", "origin")

    def test_a_mac_whose_tools_pass_gates_with_no_label_and_a_failing_change_never_lands(self):
        for places in (("here",), ("there",), ("here", "there")):
            with self.subTest(places=places):
                self.tool(*places)
                good, wrong = "good-" + "-".join(places), "wrong-" + "-".join(places)
                self.change(good)
                self.change(wrong, "bad")
                before = len(self.gates())
                self.assertEqual(self.land(good, wrong, rounds=8), ["landed", "failed"], self.said.getvalue())
                self.assertLessEqual(set(self.gates()[before:]), set(places), self.said.getvalue())
                self.assertNotIn("bad", git(self.project, "ls-tree", "--name-only", "origin/main").split())

    def test_while_no_mac_has_the_tools_nothing_runs_or_lands_and_no_change_is_blamed(self):
        self.tool()
        self.change("good")
        self.assertEqual(self.land("good", rounds=8), ["failed"], self.said.getvalue())
        [entry] = mq.Queue(self.project).all()
        self.assertTrue(entry["noVerdict"], entry)
        self.assertEqual(self.gates(), [])

    def test_a_failed_test_is_rerun_only_on_a_mac_whose_tools_pass(self):
        # It would pass on the other Mac, which lacks the tool.
        for where in ("here", "there"):
            with self.subTest(where=where):
                self.tool(where)
                self.suite_failing(where)
                self.change(f"data-{where}", "bad", "data")
                before = len(self.gates())
                self.assertEqual(self.land(f"data-{where}", rounds=8), ["failed"], self.said.getvalue())
                self.assertGreater(len(self.gates()[before:]), 1, "the gate, and the rerun of its test")
                self.assertEqual(set(self.gates()[before:]), {where}, self.said.getvalue())

    def test_the_last_check_rules_a_mac_out_and_a_missing_one_does_not(self):
        eligible = remote.Eligibility(self.project, load(self.project), lane="gate")
        for host, reading in (("fake", remote.capacity_there("fake")), (None, remote.settings_here())):
            with self.subTest(host=host):
                self.tool()
                self.assertIsNone(eligible.known(host, reading))
                self.assertIn("tools: tool:", eligible.refusal(host, reading))
                self.assertIn("tools: tool:", eligible.known(host, reading))
                self.tool("here", "there")
                self.assertIsNone(eligible.refusal(host, reading))
                self.assertIsNone(eligible.known(host, reading))

    def test_a_rerun_that_no_admission_places_needs_this_macs_tools(self):
        self.change("one")
        worker, config = mq.Worker(mq.Queue(self.project)), load(self.project)
        worker.failed_lane = "gate"
        self.tool("there")
        self.assertIn("tools: tool:", str(worker.unjudged_here(config)))
        self.tool("here")
        self.assertIsNone(worker.unjudged_here(config))
        worker.failed_lane = "unknown"
        self.assertIsNone(worker.unjudged_here(config))

    def test_the_only_mac_that_can_take_a_lane_gives_no_verdict_when_it_is_busy_away_or_refuses(self):
        self.tool("there")
        for error, status in ((remote.Busy("fake did not take it"), resources.BUSY),
                              (remote.Unavailable("another project's repository"), resources.BUSY),
                              (remote.Unreachable("fake", "wake it"), resources.BUSY),
                              (remote.NoLocalNetwork("no access", "start another"), remote.LOST_ACCESS),
                              (remote.Misconfigured("fake could not prepare", "repair it"), remote.MISCONFIGURED)):
            for place in ("there_lane", "foreground_lane"):
                with self.subTest(error=type(error).__name__, place=place), \
                        patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), patch.object(remote, "execute", side_effect=error):
                    if place == "foreground_lane": self.foreground()
                    found, output, said = self.run_here("gate" if place == "there_lane" else "screen")
                    self.assertEqual(found, status, output + said)
        self.assertEqual(self.gates(), [])

    def foreground(self):
        """Add the lane screen, which takes the screen of `fake` and needs the tool."""
        self.mac_settings("FAKE_SLOTS", takes={"foreground": True})
        self.settings["lanes"]["screen"] = {"command": ["true"], "foreground": True, "labels": ["tools"]}
        (self.project / "queuekeeper.json").write_text(json.dumps(self.settings))

    def test_a_foreground_lane_goes_to_no_mac_without_its_tools(self):
        self.foreground()
        self.tool("here")
        with patch.object(remote, "execute", side_effect=AssertionError("sent")):
            status, output, error = self.run_here("screen")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("tools: tool:", error)

    def test_a_provision_lane_that_ran_and_failed_there_stops_the_lane_whatever_its_exit(self):
        self.tool("there")
        # A command's own 75 is no missing admission (vocaro/queuekeeper#711).
        for ends, status, words in ((resources.BUSY, remote.MISCONFIGURED, "could not provision its checkout: the provision "
                                                                           "lane exited 75"),
                                    (3, remote.MISCONFIGURED, "could not provision its checkout"),
                                    (4, remote.MISCONFIGURED, "could not provision its checkout")):
            with self.subTest(ends=ends):
                self.settings["lanes"]["provision"] = {"command": [sys.executable, "-c", f"raise SystemExit({ends})"]}
                (self.project / "queuekeeper.json").write_text(json.dumps(self.settings))
                commit_all(self.project)
                found, output, error = self.run_here("gate")
                self.assertEqual(found, status, output + error)
                self.assertIn(words, error)
        self.assertEqual(self.gates(), [])

    def test_the_queue_blames_no_change_and_stops_trying_while_the_only_mac_is_busy(self):
        """vocaro/queuekeeper#711: each round ends with no verdict, as many as the queue allows."""
        self.tool("there")
        self.impatient_toolkit()
        self.settings["queue"]["noVerdictRuns"] = 2
        git(self.project, "switch", "-q", "-C", "main", "origin/main")
        self.provision_with("pass")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["queue"] = self.settings["queue"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        git(self.project, "push", "-q", "origin", "main")
        self.change("good")
        with self.busy_mac():
            self.assertEqual(self.land("good", rounds=8), ["failed"], self.said.getvalue())
        [entry] = mq.Queue(self.project).all()
        self.assertTrue(entry["noVerdict"], entry)
        self.assertIn("in 2 runs in a row, the last with exit 75", self.said.getvalue())
        self.assertNotIn(remote.UNPROVISIONED, self.said.getvalue())
        self.assertEqual(self.gates(), [])
        # The control: the same change lands once that Mac is free.
        self.assertEqual(self.land("good", rounds=8), ["landed"], self.said.getvalue())
        self.assertEqual(set(self.gates()), {"there"})

    def test_the_owner_keeps_a_projects_a_toolchains_or_a_lanes_work_off_a_mac(self):
        self.tool("here", "there")
        for kind, name in (("toolchains", "tools"), ("projects", "Example"), ("lanes", "Example/gate"),
                           ("lanes", "Example/part")):
            with self.subTest(kind=kind, name=name):
                before = len(self.gates())
                found = remote.exclude("fake", kind, name, "kept for class")
                self.assertEqual(found["excludes"][kind], {name: "kept for class"})
                status, output, error = self.run_here("gate")
                self.assertEqual((status, self.gates()[before:]), (0, ["here"]), output + error)
                self.assertIn("kept for class", error)
                self.assertEqual(remote.exclude("fake", kind, name, None)["excludes"][kind], {})
        # A lane without a toolchain, offered to the one other Mac at once.
        self.settings["lanes"]["plain"] = {"command": ["true"]}
        (self.project / "queuekeeper.json").write_text(json.dumps(self.settings))
        commit_all(self.project)
        self.assertEqual(self.run_here("--offload-only", "plain")[0], 0)
        remote.exclude("fake", "lanes", "Example/plain", "kept for class")
        with patch.object(remote, "execute", side_effect=AssertionError("sent")):
            status, output, error = self.run_here("--offload-only", "plain")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("kept for class", error)
        remote.exclude("fake", "lanes", "Example/other", "kept for class")
        status, output, error = self.run_here("gate")
        self.assertEqual((status, self.gates()[-1]), (0, "there"), output + error)
