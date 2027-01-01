"""The merge queue against real Git repositories: gates that reach no verdict and settling on a farm Mac."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_logs, agent_results, config as configuration, events, merge_queue as mq, offload_host
import host_isolation
from host_isolation import stretched

from test_support import farm as farm_fixture
from test_support.queue import Fixture, run
from test_support.queue_parts import BUSY_CPU

shard_by = "class"


class NoVerdict(Fixture):
    @contextlib.contextmanager
    def no_verdict_for(self, runs, status="3"):
        """The gate gives no verdict, exiting status, for its first runs runs, and passes after."""
        self.status.write_text(status)
        real = mq.Worker.gate
        def gate(worker, *arguments):
            result = real(worker, *arguments)
            if self.gates() >= runs: self.status.unlink(missing_ok=True)
            return result
        with patch.object(mq.Worker, "gate", gate): yield

    def test_a_lane_that_merely_exits_as_a_lost_local_network_does_counts_and_ends_no_worker(self):
        """The negative control of historical issue 300: only the worker's own answer ends it, or a lane exiting 69
        would end worker after worker with nothing to bound them. The lane exits so under a real qk run."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.no_verdict_for(1, str(mq.remote.LOST_ACCESS)), \
                patch.object(mq.remote, "local_network_lost", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn(f"no verdict (exit {mq.remote.LOST_ACCESS}), run 1 of at most {mq.NO_VERDICT_RUNS}", said.getvalue())
        self.assertNotIn("exits, holding nothing", said.getvalue())

    def test_a_retry_names_the_admission_refusal_before_the_last_attempt(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        refusal = ("gate not run on this Mac (fixture): Resource queue busy on fixture: "
                   "it waits behind a whole-host lane holding the host: another gate; waited 5400s; nothing ran")
        Path(f"{self.status}.screen").write_text(f"queuekeeper: {refusal}\n")
        with self.no_verdict_for(1, str(mq.resources.BUSY)), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertRegex(said.getvalue(), rf"no verdict \(exit 75\).*run 1 of at most {mq.NO_VERDICT_RUNS}: not run: ")
        self.assertIn(f"not run: {refusal}", said.getvalue())

    def test_unmeasured_batch_comes_back_and_later_entries_still_land(self):
        self.commit("a", "a")
        self.commit("b", "b")
        [first] = self.add("a")
        real = mq.Worker.gate
        attempted = []

        def gate(worker, *arguments, **options):
            attempted.append(worker.gating)
            result = real(worker, *arguments, **options)
            if self.gates() == 1:
                later.extend(self.add("b"))
            if self.gates() == mq.NO_VERDICT_RUNS:
                self.status.unlink()
            return result

        later = []
        self.status.write_text("3")
        with patch.object(mq.Worker, "gate", gate), patch.object(mq.Worker, "stack"), patch("builtins.print"):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS + 1)
        self.assertIsNone(mq.Queue(self.repo).held())
        entry = self.state(first)
        self.assertEqual(entry["state"], "failed")
        self.assertEqual(self.state(later[0])["state"], "landed")
        self.assertNotIn("a", self.main_files())
        self.assertIn("b", self.main_files())
        self.assertEqual(attempted, [(first,)] * mq.NO_VERDICT_RUNS + [(later[0],)])
        why = entry["why"]
        self.assertIn(f"the lanes gave no verdict in 3 runs in a row, the last with exit 3 on this Mac "
                      f"({offload_host.mac_name()}), unmeasured, with no test its log names, the most "
                      "queue.noVerdictRuns allows (3)", why)
        self.assertIn("gate takes one shared slot of heavy-work admission", why)
        out = agent_results.entry_result(mq.Queue(self.repo), entry)
        self.assertEqual(out["failure"]["category"], "gate-no-verdict")
        self.assertEqual(out["recovery"]["reasonCode"], "entry-no-verdict")
        log = agent_logs.selected(out["artifacts"], "queue-doctor-log")
        self.assertIn("qk queue doctor:", Path(log["path"]).read_text())

    def test_a_lane_that_ran_out_of_disk_space_holds_at_once_and_blames_nobody(self):
        """vocaro/queuekeeper#162: a run again would fill the same disk, so the first such run holds, for a session to
        free space; the entry waits and is not sent back. Under a real qk run, the lane says what qk run says."""
        self.status.write_text("3")
        Path(f"{self.status}.screen").write_text(f"{mq.lane_results.OUT_OF_SPACE}gate on this Mac (Fixture-Mac): the "
                                                 "volume of /System/Volumes/Data has 1.0 GiB free")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "queued")
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith("for a session, not the owner: a lane ran out of disk space"), held)
        self.assertIn("gate on this Mac (Fixture-Mac): the volume of /System/Volumes/Data has 1.0 GiB free", held)
        self.assertIn("no entry is sent back", held)
        # The fixture project holds its copy of the launcher, which the hold names (vocaro/queuekeeper#339).
        self.assertIn("free space with `python3 scripts/qk disk --delete`, or by removing what `python3 scripts/qk disk` "
                      "lists, then resume the queue", held)
        # Space freed and the queue resumed, the entry lands.
        self.status.unlink()
        Path(f"{self.status}.screen").unlink()
        with patch.object(mq.Queue, "start"), patch("builtins.print"): mq.resume(self.repo)
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_the_disk_full_hold_of_a_project_without_the_launcher_copy_names_the_installed_qk(self):
        """vocaro/queuekeeper#339: a project that dropped scripts/qk (vocaro/queuekeeper#20) acts on the hold with the
        installed qk, since `python3 scripts/qk` names a file it does not have."""
        self.status.write_text("3")
        Path(f"{self.status}.screen").write_text(f"{mq.lane_results.OUT_OF_SPACE}gate on this Mac (Fixture-Mac): the "
                                                 "volume of /System/Volumes/Data has 1.0 GiB free")
        self.commit("a", "a")
        [identifier] = self.add("a")
        (self.repo / "scripts/qk").unlink()
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "queued")
        held = mq.Queue(self.repo).held()
        self.assertIn("free space with `qk disk --delete`, or by removing what `qk disk` lists, then resume the queue",
                      held)
        self.assertNotIn("scripts/qk", held)

    def test_a_lane_that_waited_for_disk_space_says_so_in_its_no_verdict(self):
        worker = mq.Worker(mq.Queue(self.repo))
        log = self.base / "gate.log"
        log.write_text("queuekeeper: gate waits: this Mac (studio) is short of disk space: the volume of / has 7.0 GiB "
                       "free\nqueuekeeper: gate not run on this Mac (studio): this Mac (studio) is short of disk space: "
                       "the volume of / has 7.0 GiB free\n")
        self.assertEqual(worker.no_verdict_cause(75, log),
                         "not run: gate not run on this Mac (studio): this Mac (studio) is short of disk space: the volume "
                         "of / has 7.0 GiB free")
        # A wait for disk space is distinct from running out during execution.
        self.assertIsNone(worker.out_of_space(3, log))
        self.assertIsNone(worker.out_of_space(75, log))

    def test_only_an_unmeasured_heavy_lane_that_shares_its_mac_is_pointed_at_exclusive_admission(self):
        """vocaro/queuekeeper#28: admission looks only at a run's start, so heavy work admitted beside a heavy lane
        afterwards can void a timing in it. A lane that holds its Mac, a self lane, which admits its own parts, a run
        that ran nothing or reached its limit, and no lane at all get no such hint."""
        worker = mq.Worker(mq.Queue(self.repo))
        worker.lane_now = ("gate", time.time(), ())
        lanes = lambda gate: {"lanes": {"gate": gate}}
        self.assertIn("`qk admit --here --exclusive`", worker.shared_timing(3, lanes({"command": ["true"]})))
        self.assertIn("gate takes one shared slot", worker.shared_timing(3, lanes({"resource": "heavy"})))
        self.assertIn("gate takes one shared slot", worker.shared_timing(3, lanes({"resource": "light"})))
        for gate in ({"resource": "exclusive"}, {"resource": "self"}, {"wholeHost": True}, {"resource": "nonsense"}):
            with self.subTest(gate=gate): self.assertEqual(worker.shared_timing(3, lanes(gate)), "")
        self.assertEqual(worker.shared_timing(3, {"lanes": {}}), "")
        for status in (mq.resources.BUSY, mq.remote.MISCONFIGURED, mq.remote.LOST_ACCESS):
            with self.subTest(status=status): self.assertEqual(worker.shared_timing(status, lanes({})), "")
        worker.timed_out = "gate reached its limit: 7200s"
        self.assertEqual(worker.shared_timing(3, lanes({})), "")
        worker.timed_out, worker.lane_now = None, None
        self.assertEqual(worker.shared_timing(3, lanes({})), "")

    def test_no_verdict_is_retried_up_to_the_bound_and_lands_when_a_retry_passes(self):
        # Keep the default bound for an unmeasured lane. The other exit statuses need one
        # no-verdict run each to prove they also retry and land on the last allowed run.
        for status, bound in (("3", mq.NO_VERDICT_RUNS), ("75", 2), ("78", 2)):
            with self.subTest(status=status):
                start = self.gates()
                self.commit(f"a{status}", f"a{status}")
                [identifier] = self.add(f"a{status}")
                with patch.object(mq, "NO_VERDICT_RUNS", bound), self.no_verdict_for(start + bound - 1, status), \
                        contextlib.redirect_stdout(io.StringIO()) as said:
                    self.assertEqual(self.work(), 0)
                self.assertEqual(self.gates() - start, bound)
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertIsNone(mq.Queue(self.repo).held())
                for attempt in range(1, bound):
                    self.assertIn(f"no verdict (exit {status}), run {attempt} of at most {bound}", said.getvalue())

    LOCKED = ("queuekeeper: screen: locked (console user t, CGSSessionScreenIsLocked yes, IOConsoleLocked no) on this Mac "
              "(Fixture-Mac) at 01:58:02")
    UNLOCKED = ("queuekeeper: screen: unlocked (console user t, CGSSessionScreenIsLocked absent, IOConsoleLocked no) on this "
                "Mac (Fixture-Mac) at 01:39:20")

    @contextlib.contextmanager
    def commands(self):
        """The commands the worker runs, each lane's qk run among them."""
        real, ran = mq.processes.run, []
        def recorded(command, *arguments, **options):
            ran.append(list(command))
            return real(command, *arguments, **options)
        with patch.object(mq.processes, "run", recorded): yield ran

    def lane_runs(self, ran):
        """The qk run commands of ran: the fixture's project has no preflight lane, so these are the lanes judged."""
        return [command for command in ran if command[:3] == ["python3", "scripts/qk", "run"]]

    def test_a_run_a_locked_screen_voided_does_not_count_and_the_next_goes_only_to_an_unlocked_mac(self):
        """historical issue 293, the owner's decision of 2026-11-08: more runs than the bound, each unmeasured behind
        a locked screen, hold nothing; each run after one goes to qk run --unlocked-screen. The first, undeclared,
        is judged by its log's last screen reading; each later one, which queuekeeper reads the screen for, by its receipt's
        screenAfter, from a recording that reads unlocked as the run starts and locked once the lane has run."""
        screen = Path(f"{self.status}.screen")
        screen.write_text(f"{self.UNLOCKED}\n{self.LOCKED}\n")
        screens = Path(__file__).resolve().parents[1] / "mac_desktop/fixtures/ScreenState"
        recording = self.base / "screen.plist"
        real = mq.Worker.gate
        def unlocked_at_start(worker, *arguments, **options):
            shutil.copy(screens / "this-mac-unlocked.plist", recording)
            return real(worker, *arguments, **options)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.dict(os.environ, {offload_host.SCREEN_RECORDING: str(recording),
                                     "FIXTURE_LOCK_DURING_RUN": str(screens / "this-mac-locked-idle.plist")}), \
                patch.object(mq.Worker, "gate", unlocked_at_start), self.no_verdict_for(mq.NO_VERDICT_RUNS + 1), \
                self.commands() as ran, contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS + 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("no verdict (exit 3) on this Mac", said.getvalue())
        self.assertEqual(said.getvalue().count("gate ran behind a locked screen"), mq.NO_VERDICT_RUNS + 1)
        self.assertIn(f"gate ran behind a locked screen, the last reading {self.LOCKED[len("queuekeeper: "):]}, which queue.noVerdictRuns "
                      "does not count; its next run goes only to a Mac whose screen reads unlocked", said.getvalue())
        self.assertRegex(said.getvalue(), r"gate ran behind a locked screen, the last reading screen: locked \(console "
                         r"user owner, CGSSessionScreenIsLocked yes, IOConsoleLocked no\) on this Mac \(\S+\) at ")
        self.assertNotIn("of at most", said.getvalue())
        runs = self.lane_runs(ran)
        self.assertEqual(runs[0], ["python3", "scripts/qk", "run", "gate"])
        self.assertEqual(runs[1:], [["python3", "scripts/qk", "run", "--unlocked-screen", "gate"]] * (len(runs) - 1))
        self.assertIn("gate: only on a Mac whose screen reads unlocked", said.getvalue())
        # Each such run is journaled, and `qk queue doctor` suggests that the lane declare what it needs, once, by lane
        # (vocaro/queuekeeper#383); a lane that says either value is left alone.
        locked = events.read(mq.Queue(self.repo).directory, kinds=("gate.screen-locked",))
        self.assertEqual([(event["lane"], event["declared"]) for event in locked],
                         [("gate", False)] * (mq.NO_VERDICT_RUNS + 1))
        [hint] = mq.screen_hints(self.repo)
        self.assertRegex(hint, r"^gate ended unmeasured behind a locked screen \d+ times in the last 14 days and does "
                               r"not say \"unlockedScreen\": .*\"unlockedScreen\": true.*\"unlockedScreen\": false$")
        for declared in (True, False):
            config = self.config()
            config["lanes"]["gate"]["unlockedScreen"] = declared
            self.assertEqual(mq.screen_hints(self.repo, config), [])
        self.assertEqual(mq.screen_hints(self.repo, at=time.time() + 15 * 86400), [])
        with patch.object(mq, "SCREEN_HINT_RUNS", 1000): self.assertEqual(mq.screen_hints(self.repo), [])

    def test_a_run_whose_last_reading_is_unlocked_or_that_ran_nothing_still_counts(self):
        """The negative controls: an unmeasured run whose last reading is unlocked, and a run that exits 75 or 78
        with a lock in its log, as one that waited out the overflow for an unlocked Mac does, count as before."""
        # A bound of one distinguishes a counted run from a screen-related exemption immediately.
        screen = Path(f"{self.status}.screen")
        for status, said_screen in (("3", f"{self.LOCKED}\n{self.UNLOCKED}\n"), ("75", f"{self.LOCKED}\n"),
                                    ("78", f"{self.LOCKED}\n")):
            with self.subTest(status=status):
                start = self.gates()
                screen.write_text(said_screen)
                self.commit(f"a{status}", f"a{status}")
                [identifier] = self.add(f"a{status}")
                with patch.object(mq, "NO_VERDICT_RUNS", 1), self.no_verdict_for(start + 1, status), \
                        self.commands() as ran, contextlib.redirect_stdout(io.StringIO()) as said:
                    self.assertEqual(self.work(), 0)
                self.assertEqual(self.gates() - start, 1)
                self.assertEqual(self.state(identifier)["state"], "failed")
                self.assertIn("the most queue.noVerdictRuns allows (1)", self.state(identifier)["why"])
                self.assertNotIn("locked screen", said.getvalue())
                self.assertTrue(all("--unlocked-screen" not in command for command in self.lane_runs(ran)))

    def test_the_receipts_screen_after_decides_over_the_log(self):
        """The last reading: a fresh receipt's screenAfter, which queuekeeper writes once a lane that depends on the screen
        ends unmeasured; else the log's last `screen:` line. A receipt older than the run is not the run's."""
        receipt = self.base / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True)
        log = self.base / "gate.log"
        log.write_text(f"{self.UNLOCKED}\n")
        began = time.time() - 60
        worker = type("Runner", (), {"checkout": self.base, "lane_now": ("gate", began, ())})()
        locked = {"state": "locked", "user": "t", "CGSSessionScreenIsLocked": True, "IOConsoleLocked": False,
                  "mac": "Fixture-Mac", "at": "01:58:02"}
        receipt.write_text(json.dumps({"screenAfter": locked}))
        self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.LOCKED[len("queuekeeper: "):]))
        receipt.write_text(json.dumps({"screenAfter": {**locked, "state": "unknown", "reason": "no console"}}))
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))
        receipt.write_text(json.dumps({"screenAfter": {**locked, "state": "unlocked"}}))
        log.write_text(f"{self.LOCKED}\n")
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))
        # A receipt from before the run: the log decides.
        os.utime(receipt, (began - 10, began - 10))
        self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.LOCKED[len("queuekeeper: "):]))
        self.assertIsNone(mq.Worker.screen_locked(worker, 75, log))
        self.assertIsNone(mq.Worker.screen_locked(worker, 78, log))
        log.write_text("no reading\n")
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))

    FAR_LOCKED = {"state": "locked", "user": "t", "CGSSessionScreenIsLocked": True, "IOConsoleLocked": False,
                  "mac": "Far-Mac", "at": "01:58:02"}
    FAR_READING = ("screen: locked (console user t, CGSSessionScreenIsLocked yes, IOConsoleLocked no) on "
                   "Far-Mac at 01:58:02")

    def dispatch_receipt(self, screen_after=None, **result):
        """What remote.execute writes to a dispatch's source.json: the lane's own receipt, which holds screenAfter, sits
        under result, as offload_host returns it from another Mac; nothing at the top level says the screen."""
        lane = {"outcome": "unmeasured", **({} if screen_after is None else {"screenAfter": screen_after})}
        return {"ranOn": "second Mac", "mac": "Far-Mac", "host": "far-mac", "lane": "gate",
                "result": {"exitStatus": 3, "outcome": "unmeasured", "receipt": lane, **result}}

    def farm_mac_run(self):
        """(a worker whose last gate began a minute ago, the source.json of that gate's dispatch, the log) laid out where
        the real remote.dispatch finds them."""
        began = time.time() - 60
        ran = (self.base / ".build/queuekeeper/remote" / mq.remote.DISPATCHES / "gate"
               / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
        ran.mkdir(parents=True)
        worker = type("Runner", (), {"checkout": self.base, "lane_now": ("gate", began, ())})()
        return worker, ran / "source.json", self.base / "gate.log"

    def test_a_farm_macs_reading_under_its_dispatchs_result_decides_over_the_log(self):
        """The lane's receipt from another Mac is under the dispatch's result, so the last reading is there."""
        worker, receipt, log = self.farm_mac_run()
        receipt.write_text(json.dumps(self.dispatch_receipt(self.FAR_LOCKED)))
        for said in ("no reading\n", f"{self.UNLOCKED}\n"):
            with self.subTest(log=said):
                log.write_text(said)
                self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.FAR_READING))
        log.write_text(f"{self.LOCKED}\n")
        for state in ("unlocked", "unknown"):
            with self.subTest(state=state):
                receipt.write_text(json.dumps(self.dispatch_receipt({**self.FAR_LOCKED, "state": state})))
                self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))
        # No admission and a host's configuration ran nothing, whatever the receipt reads.
        receipt.write_text(json.dumps(self.dispatch_receipt(self.FAR_LOCKED)))
        self.assertIsNone(mq.Worker.screen_locked(worker, 75, log))
        self.assertIsNone(mq.Worker.screen_locked(worker, 78, log))

    def test_a_dispatch_receipt_without_a_usable_reading_leaves_the_local_receipt_and_the_log(self):
        """A malformed or stale dispatch receipt says nothing: the local receipt, else the log's last line, decides.
        A screenAfter at a dispatch's top level is not where one is written, and is not read."""
        worker, receipt, log = self.farm_mac_run()
        base = self.dispatch_receipt()
        malformed = [{**base, "result": value} for value in (None, "text", 7, [])] \
            + [{**base, "result": {"exitStatus": 3, "receipt": value}} for value in (None, "text", 7, [])] \
            + [{**base, "result": {"exitStatus": 3}}, {"host": "far-mac"}, base] \
            + [self.dispatch_receipt(value) for value in ("locked", 7, [], {}, {"state": ""})] \
            + [{**base, "screenAfter": self.FAR_LOCKED}]
        local = self.base / ".build/queuekeeper/gate/source.json"
        local.parent.mkdir(parents=True)
        for shape in malformed:
            with self.subTest(shape=shape):
                receipt.write_text(json.dumps(shape))
                local.unlink(missing_ok=True)
                log.write_text(f"{self.LOCKED}\n")
                self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.LOCKED[len("queuekeeper: "):]))
                log.write_text(f"{self.UNLOCKED}\n")
                self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))
                local.write_text(json.dumps({"screenAfter": {**self.FAR_LOCKED, "mac": "Fixture-Mac"}}))
                self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.LOCKED[len("queuekeeper: "):]))
        # A dispatch receipt from before the run is not the run's.
        local.unlink(missing_ok=True)
        log.write_text(f"{self.UNLOCKED}\n")
        receipt.write_text(json.dumps(self.dispatch_receipt(self.FAR_LOCKED)))
        os.utime(receipt, (worker.lane_now[1] - 10, worker.lane_now[1] - 10))
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))

    def test_a_local_receipt_is_read_at_its_top_level_only(self):
        """A run on this Mac has no dispatch; its receipt holds screenAfter at the top level, and a result in it is
        not a dispatch's."""
        receipt = self.base / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True)
        log = self.base / "gate.log"
        log.write_text(f"{self.UNLOCKED}\n")
        worker = type("Runner", (), {"checkout": self.base, "lane_now": ("gate", time.time() - 60, ())})()
        here = {**self.FAR_LOCKED, "mac": "Fixture-Mac"}
        nested = {"result": {"receipt": {"screenAfter": here}}}
        receipt.write_text(json.dumps(nested))
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))
        receipt.write_text(json.dumps({**nested, "screenAfter": here}))
        self.assertEqual(mq.Worker.screen_locked(worker, 3, log), ("gate", self.LOCKED[len("queuekeeper: "):]))
        receipt.write_text(json.dumps({**nested, "screenAfter": {**here, "state": "unlocked"}}))
        self.assertIsNone(mq.Worker.screen_locked(worker, 3, log))

    @contextlib.contextmanager
    def gated_on_farm_mac(self, reading):
        """Every gate reports a dispatch to another Mac whose receipt, written once the lane has run, reads reading,
        and whose run.log holds what the lane printed, while this Mac's own screen reads unlocked for qk run
        --unlocked-screen. The dispatch's results appear once each lane's qk run has ended, as remote.execute
        returns them; remote.dispatch only looks them up, as the real one does. The gate's watch and samplers look
        it up while the lane runs, which a busy host makes them do once a lane outlasts WATCH_POLL: here they look
        all through every lane, so the verdict cannot depend on when they do (vocaro/queuekeeper#17)."""
        screens = Path(__file__).resolve().parents[1] / "mac_desktop/fixtures/ScreenState"
        recording = self.base / "screen.plist"
        shutil.copy(screens / "this-mac-unlocked.plist", recording)
        ran = self.base / "dispatches/far"
        ran.mkdir(parents=True)
        real = mq.processes.run
        def returned(command, *arguments, cwd=None, **options):
            try: return real(command, *arguments, cwd=cwd, **options)
            finally:
                if list(command[:3]) == ["python3", "scripts/qk", "run"]:
                    with contextlib.suppress(FileNotFoundError):
                        (Path(cwd) / ".build/queuekeeper" / command[-1] / "run.log").rename(ran / "run.log")
                    (ran / "source.json").write_text(json.dumps(self.dispatch_receipt(reading)))
        with patch.dict(os.environ, {offload_host.SCREEN_RECORDING: str(recording)}), \
                patch.object(mq.processes, "run", returned), \
                patch.object(mq.remote, "dispatch", return_value=(ran, "far-mac")), \
                patch.object(mq, "WATCH_POLL", 0.01), patch.object(mq, "BUSY_SAMPLE", 0.01):
            yield

    def test_a_farm_mac_run_its_receipt_reads_locked_does_not_count_and_the_next_needs_an_unlocked_mac(self):
        """With no `screen:` line in the log, only the reading under the dispatch's result can say the screen was
        locked: more runs than the bound hold nothing, and each after the first goes to qk run --unlocked-screen."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gated_on_farm_mac(self.FAR_LOCKED), self.no_verdict_for(mq.NO_VERDICT_RUNS + 1), \
                self.commands() as ran, contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        # The worker's log says which run went otherwise.
        # A gate that exits before its lane counts leaves only its log to say why (vocaro/queuekeeper#472).
        logs = "".join(f"\n## {log.name}\n{log.read_text(errors='replace')}"
                       for log in sorted(mq.Queue(self.repo).logs.glob("*-gate.log")))
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS + 2, said.getvalue() + logs)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn(f"gate ran behind a locked screen, the last reading {self.FAR_READING}, which "
                      "queue.noVerdictRuns does not count", said.getvalue())
        self.assertNotIn("of at most", said.getvalue())
        runs = self.lane_runs(ran)
        self.assertEqual(runs[0], ["python3", "scripts/qk", "run", "gate"])
        self.assertEqual(runs[1:], [["python3", "scripts/qk", "run", "--unlocked-screen", "gate"]] * (len(runs) - 1))

    def test_a_farm_mac_run_its_receipt_reads_unlocked_counts_though_its_log_says_locked(self):
        """The negative control: the receipt's last reading wins over a log line saying locked, so the run counts."""
        Path(f"{self.status}.screen").write_text(f"{self.LOCKED}\n")
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gated_on_farm_mac({**self.FAR_LOCKED, "state": "unlocked"}), self.commands() as ran, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("the most queue.noVerdictRuns allows (3)", self.state(identifier)["why"])
        self.assertNotIn("locked screen", said.getvalue())
        self.assertTrue(all("--unlocked-screen" not in command for command in self.lane_runs(ran)))
        self.status.unlink()

    def test_a_worker_that_takes_over_keeps_the_lanes_that_need_an_unlocked_screen(self):
        queue = mq.Queue(self.repo)
        self.assertNotIn("unlocked", mq.Worker(queue).progress())
        worker = mq.Worker(queue, {"limit": None, "suspects": 0, "no_verdicts": 1, "unlocked": ["gate"]})
        self.assertEqual(worker.unlocked, {"gate"})
        self.assertEqual(worker.progress()["unlocked"], ["gate"])
        self.assertIs(mq.Beside(worker).unlocked, worker.unlocked)

    @contextlib.contextmanager
    def gates_that(self, steps, then=None):
        """Each gate in turn does what steps says, and every gate past them passes: "locked", unmeasured with a screen
        that reads unlocked at the start and locks during the run; "began locked", which reads locked from the first;
        "unmeasured", with a screen unlocked throughout; "waited", exit 75, as a run that waits out the overflow for
        an unlocked Mac does; and "passed", a verdict. then, if given, is called once the gate at its step has run."""
        screens = Path(__file__).resolve().parents[1] / "mac_desktop/fixtures/ScreenState"
        recording, during = self.base / "screen.plist", self.base / "during.plist"
        screen = Path(f"{self.status}.screen")
        locked, unlocked = screens / "this-mac-locked-idle.plist", screens / "this-mac-unlocked.plist"
        status = {"locked": "3", "began locked": "3", "unmeasured": "3", "waited": "75"}
        said = {"locked": f"{self.UNLOCKED}\n{self.LOCKED}\n", "began locked": f"{self.LOCKED}\n"}
        real, gated = mq.Worker.gate, []
        def gate(worker, *arguments, **options):
            step = steps[len(gated)] if len(gated) < len(steps) else "passed"
            gated.append(step)
            shutil.copy(unlocked, recording)
            shutil.copy(locked if step in said else unlocked, during)
            screen.write_text(said.get(step, f"{self.UNLOCKED}\n"))
            if step in status: self.status.write_text(status[step])
            else: self.status.unlink(missing_ok=True)
            result = real(worker, *arguments, **options)
            if then and len(gated) - 1 == then[0]: then[1]()
            return result
        with patch.dict(os.environ, {offload_host.SCREEN_RECORDING: str(recording),
                                     "FIXTURE_LOCK_DURING_RUN": str(during)}), patch.object(mq.Worker, "gate", gate):
            yield gated

    def test_the_fifth_locked_run_in_a_row_sends_back_the_batch(self):
        """historical issue 293, the owner's decision of 2026-11-09: the cap on the runs queue.noVerdictRuns does
        not count. The send-back names the lane, the screen reading and the Mac."""
        self.assertEqual(mq.LOCKED_SCREEN_RUNS, 5)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gates_that(["locked"] * mq.LOCKED_SCREEN_RUNS), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 5)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertNotIn("a", self.main_files())
        held = self.state(identifier)["why"]
        self.assertTrue(held.startswith("gate ended behind a screen that locked during "
                                        "the run in 5 runs in a row, the last reading screen: locked ("), held)
        self.assertRegex(held, r"the last reading screen: locked \(console user owner, CGSSessionScreenIsLocked "
                         r"yes, IOConsoleLocked no\) on this Mac \(\S+\) at \S+, the most LOCKED_SCREEN_RUNS allows "
                         r"\(5\); see ")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("4 such runs in a row, and 5 send the batch back", said.getvalue())
        self.assertNotIn("the most queue.noVerdictRuns allows", held)

    def test_four_locked_runs_in_a_row_hold_nothing(self):
        """The negative control of the fifth: the run after the fourth passes, and the entry lands."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gates_that(["locked"] * (mq.LOCKED_SCREEN_RUNS - 1)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 5)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_run_that_began_behind_the_lock_is_not_counted_toward_the_cap(self):
        """The owner's condition: unlocked at its start and locked by its end. The first run, not placed and locked
        from its first reading, is not one of the five; the five placed after it are."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gates_that(["began locked"] + ["locked"] * mq.LOCKED_SCREEN_RUNS), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 6)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("LOCKED_SCREEN_RUNS does not count it either", said.getvalue())
        self.assertIn("in 5 runs in a row", self.state(identifier)["why"])

    def test_a_verdict_between_locked_runs_starts_the_cap_again(self):
        """A pass is a verdict: four locked runs on each side of it, eight in all, hold nothing. The second entry
        arrives once the first's passing gate has run, so that one worker goes on, with its count, to gate it."""
        self.commit("a", "a"); self.commit("b", "b")
        [first] = self.add("a")
        arrived = []
        steps = ["locked"] * 4 + ["passed"] + ["locked"] * 4
        with self.gates_that(steps, (4, lambda: arrived.extend(self.add("b")))) as gated, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(gated, steps + ["passed"])
        self.assertEqual(said.getvalue().count("4 such runs in a row"), 2)
        self.assertNotIn("5 such runs", said.getvalue())
        self.assertEqual([self.state(identifier)["state"] for identifier in (first, *arrived)], ["landed", "landed"])

    def test_a_no_verdict_of_another_cause_starts_the_cap_again_and_still_counts_as_before(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        steps = ["locked"] * 4 + ["unmeasured"] + ["locked"] * 4
        with self.gates_that(steps), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), len(steps) + 1)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("no verdict (exit 3), run 1 of at most 3", said.getvalue())
        self.assertEqual(said.getvalue().count("4 such runs in a row"), 2)
        self.assertNotIn("5 such runs", said.getvalue())

    def test_a_run_that_waited_for_an_unlocked_mac_neither_adds_to_the_cap_nor_ends_it(self):
        """Exit 75 from a lane sent only to an unlocked Mac ran nothing: the row goes on across it, so three locked
        runs, the wait and two more send back at the fifth locked run, the sixth gate. The wait counts toward noVerdictRuns."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.gates_that(["locked"] * 3 + ["waited"] + ["locked"] * 2), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 6)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("in 5 runs in a row", self.state(identifier)["why"])
        self.assertIn("no verdict (exit 75), run 1 of at most 3", said.getvalue())

    def test_whether_a_run_began_unlocked_is_read_from_its_placement_or_its_first_reading(self):
        worker, log = mq.Worker(mq.Queue(self.repo)), self.base / "gate.log"
        declared = {"lanes": {"gate": {"unlockedScreen": True}}}
        log.write_text(f"{self.UNLOCKED}\n{self.LOCKED}\n")
        self.assertTrue(worker.began_unlocked("gate", log, {}))
        log.write_text(f"{self.LOCKED}\n{self.UNLOCKED}\n")
        self.assertFalse(worker.began_unlocked("gate", log, {}))
        log.write_text("no reading\n")
        self.assertFalse(worker.began_unlocked("gate", log, {}))
        self.assertFalse(worker.began_unlocked("gate", self.base / "no-such.log", {}))
        self.assertFalse(worker.began_unlocked("gate", None, {}))
        self.assertTrue(worker.began_unlocked("gate", log, declared))
        worker.sent_unlocked = True
        self.assertTrue(worker.began_unlocked("gate", log, {}))

    def test_a_bisects_older_half_is_placed_as_any_gate_is_and_so_leaves_a_mac_whose_locked_screen_keeps_its_lane(self):
        """vocaro/queuekeeper#205 and #211: the older half runs with no placement option, so qk run offers it to every
        Mac as it does an ordinary gate, and a lane that needs an unlocked screen goes to a Mac whose screen reads
        unlocked. Until #211 it ran with --here, and left this Mac only by a rule of its own while this Mac's screen
        was locked (Worker.screen_placement)."""
        self.assertFalse(hasattr(mq.Worker, "screen_placement"))
        for name in ("a", "bad", "c", "d"): self.commit(name, name)
        self.add("a", "bad", "c", "d")
        with patch.object(mq, "offerable", lambda config, lanes: None), self.commands() as ran, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        runs = self.lane_runs(ran)
        # The batch, then each older half, with no option; each newer half only where the older half's Mac is not.
        self.assertIn(["python3", "scripts/qk", "run", "gate"], runs)
        self.assertNotIn(["python3", "scripts/qk", "run", "--here", "gate"], runs)
        self.assertIn(["python3", "scripts/qk", "run", "--offload-wait", "gate"], runs)
        self.assertIn("newer half: its lanes wait for admission on a Mac other than the older half's", said.getvalue())

    def test_a_worker_that_takes_over_keeps_its_count_of_locked_runs(self):
        queue = mq.Queue(self.repo)
        self.assertNotIn("locked_screens", mq.Worker(queue).progress())
        worker = mq.Worker(queue, {"limit": None, "suspects": 0, "no_verdicts": 0, "locked_screens": 3})
        self.assertEqual(worker.locked_screens, 3)
        self.assertEqual(worker.progress()["locked_screens"], 3)

    def test_a_failure_is_not_read_as_no_verdict(self):
        self.status.write_text("1")
        self.commit("a", "a")
        [identifier] = self.add("a")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        # Never retried: one gate, and no hold.
        self.assertEqual(self.gates(), 1)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_failure_after_no_verdict_comes_back_and_is_not_retried(self):
        self.status.write_text("3")
        real = mq.Worker.gate
        def gate(worker, *arguments):
            result = real(worker, *arguments)
            self.status.write_text("1")
            return result
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.object(mq.Worker, "gate", gate), patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_verdict_starts_the_count_again(self):
        """Two runs with no verdict, a pass, then two more: no hold, though four gave none."""
        self.commit("a", "a"); self.commit("b", "b")
        [first] = self.add("a")
        with self.no_verdict_for(2), patch("builtins.print"): self.work()
        self.assertEqual(self.state(first)["state"], "landed")
        [second] = self.add("b")
        with self.no_verdict_for(5), patch("builtins.print"): self.work()
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertEqual(self.gates(), 6)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_the_bound_is_mains_queue_no_verdict_runs(self):
        self.assertEqual(mq.NO_VERDICT_RUNS, 3)
        self.assertEqual(mq.no_verdict_runs({}), 3)
        self.assertEqual(mq.no_verdict_runs({"queue": {}}), 3)
        self.assertEqual(mq.no_verdict_runs(self.config()), 3)
        for runs in (1, 5):
            with self.subTest(runs=runs):
                run(self.repo, "git", "fetch", "-q", "origin")
                run(self.repo, "git", "checkout", "-q", "-B", "main", "origin/main")
                config = self.config()
                config["queue"]["noVerdictRuns"] = runs
                self.publish(config, f"Allow {runs} runs with no verdict")
                self.assertEqual(mq.no_verdict_runs(self.config()), runs)
                start = self.gates()
                self.status.write_text("3")
                self.commit(f"a{runs}", f"a{runs}")
                [identifier] = self.add(f"a{runs}")
                with patch("builtins.print"): self.assertEqual(self.work(), 0)
                self.assertEqual(self.gates() - start, runs)
                self.assertEqual(self.state(identifier)["state"], "failed")
                self.assertIn(f"in {runs} run{'' if runs == 1 else 's'} in a row, the last with exit 3", self.state(identifier)["why"])
                self.assertIn(f"the most queue.noVerdictRuns allows ({runs})", self.state(identifier)["why"])
                mq.remove(mq.Queue(self.repo), identifier, quiet=True)

    def test_a_branch_cannot_raise_its_own_bound(self):
        """Read from main, as every queue setting is: a batch that sets 5 still comes back after main's 3."""
        self.status.write_text("3")
        config = self.config()
        config["queue"]["noVerdictRuns"] = 5
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", "raise", "origin/main")
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Raise the bound")
        [identifier] = self.add("raise")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.gates(), 3)
        self.assertEqual(self.state(identifier)["state"], "failed")

    def test_the_setting_must_be_a_positive_integer(self):
        start = {"schemaVersion": 1, "name": "fixture", "integration": "direct-main",
                 "lanes": {"gate": {"command": ["true"]}}}
        for runs in (1, 3, 10):
            with self.subTest(runs=runs):
                configuration.parse(json.dumps({**start, "queue": {"noVerdictRuns": runs}}))
        for runs in (0, -1, 2.5, "3", True, None):
            with self.subTest(runs=runs), self.assertRaisesRegex(ValueError, "queue.noVerdictRuns"):
                configuration.parse(json.dumps({**start, "queue": {"noVerdictRuns": runs}}))

    def test_the_schema_knows_the_setting(self):
        # The schema's queue takes no property it does not list, so a project that set the bound failed it.
        queue = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())["properties"]["queue"]
        self.assertFalse(queue["additionalProperties"])
        self.assertEqual(queue["properties"]["noVerdictRuns"]["type"], "integer")
        self.assertEqual(queue["properties"]["noVerdictRuns"]["minimum"], 1)

    def test_the_reason_explains_why_the_last_run_gave_no_verdict(self):
        worker = mq.Worker(mq.Queue(self.repo))
        log = self.base / "gate.log"
        log.write_text("test_voices (m.Voices) ... skipped 'Unmeasured: the voices were not ready in 500 s'\n"
                       "test_more (m.Voices) ... skipped 'Unmeasured: the voices were not ready in 500 s'\n"
                       "test_more (m.Voices) ... skipped 'Unmeasured: the voices were not ready in 500 s'\n")
        self.assertEqual(worker.no_verdict_cause(3, log),
                         "unmeasured: 2 tests, the first test_voices (m.Voices) ... skipped 'Unmeasured: the voices "
                         "were not ready in 500 s'")
        log.write_text("test_voices (m.Voices) ... skipped 'Unmeasured: " + "x" * 400 + "'\n")
        self.assertEqual(len(worker.no_verdict_cause(3, log).split("the first ", 1)[1]), mq.UNMEASURED_SHOWN)
        self.assertEqual(worker.no_verdict_cause(3, self.base / "missing.log"), "unmeasured, with no test its log names")
        self.assertEqual(worker.no_verdict_cause(75, log), "no admission: the host stayed at capacity")
        self.assertIn("configuration", worker.no_verdict_cause(78, log))
        # A Mac that could not provision its checkout is named, with its provision lane's log (vocaro/queuekeeper#19).
        unprovisioned = ("this Mac (studio) could not provision its checkout: the provision lane exited 4 in /work, so "
                         "gate did not run here; its log is /work/.build/queuekeeper/provision/run.log")
        log.write_text(f"heavy: slot 0\nqueuekeeper: gate not run: {unprovisioned}\nqueuekeeper: to fix it, give this Mac "
                       "what provisioning needs\n")
        self.assertEqual(worker.no_verdict_cause(78, log), unprovisioned)
        self.assertEqual(worker.no_verdict_cause(75, log), "no admission: the host stayed at capacity")
        # A group's member not run for a locked screen gives its reason, quoted in the group's log (#200).
        refusal = ("mac-test-suites not run on this Mac (studio): the lane needs an unlocked screen, and this Mac's is "
                   "locked; release the outer admission before waiting for an unlocked screen and retry")
        log.write_text(f"RUN mac-suites\nNOT RUN mac-suites (2s, status 75): /x/mac-suites.log\n    queuekeeper: "
                       f"screen: locked on this Mac\n    queuekeeper: {refusal}\nqk run gate: not run (exit 75), on this Mac\n")
        self.assertEqual(worker.no_verdict_cause(75, log), f"not run: {refusal}")
        worker.timed_out = "gate reached its limit: after 7200 s"
        self.assertEqual(worker.no_verdict_cause(3, log), "unmeasured: gate reached its limit: after 7200 s")

    TIMED_OUT = "Owned command timed out after 2400s: python3; it and its observed descendants ended"
    NOTHING = "unmeasured, with no test its log names"

    def stopped_worker(self):
        """A worker whose gate stopped at the lane gate a minute ago, the log that names no test, and where the
        lane's receipt goes (#288)."""
        checkout = Path(tempfile.mkdtemp(dir=self.base))
        worker = mq.Worker.__new__(mq.Worker)
        worker.checkout, worker.timed_out, worker.lane_now = checkout, None, ("gate", time.time() - 60, ())
        log = checkout / "gate.log"
        log.write_text("test_last (m.Passed) ... ok\n")
        receipt = checkout / ".build/queuekeeper/gate/source.json"
        receipt.parent.mkdir(parents=True)
        return worker, log, receipt

    def dispatch_of(self, worker, said):
        """Another Mac's dispatch of the worker's gate, whose receipt holds said, or which has none for None."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        run = worker.checkout / f".build/queuekeeper/remote/.dispatches/gate/{stamp}-1"
        run.mkdir(parents=True)
        if said is not None: (run / "source.json").write_text(said)
        return run

    def settle_fault(self, every_attempt):
        """Run a lane that gives no verdict and has a host fault marker on one or every attempt."""
        config = self.config()
        config["plugins"] = ["queuekeeper_apple"]
        config["queue"]["noVerdictRuns"] = 2
        command = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "results = Path(os.environ['QUEUEKEEPER_RESULTS_DIR'])\n"
            f"marker = Path({str(self.status)!r})\n"
            "if marker.exists():\n"
            "    results.mkdir(parents=True, exist_ok=True)\n"
            "    (results / 'toolchain-fault.txt').write_text('stand-in stale toolchain mount')\n"
            f"    if not {every_attempt!r}: marker.unlink()\n"
            "    sys.exit(1)\n"
            "sys.exit(3)\n"
        )
        self.status.touch()
        config["lanes"]["gate"]["command"] = ["python3", "-c", command]
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "failed")
        [failure] = events.read(mq.Queue(self.repo).directory, kinds=["entry.failed"])
        return failure

    def test_verified_host_fault_at_every_attempt_is_recorded_on_send_back(self):
        self.assertEqual(self.settle_fault(every_attempt=True)["failureKind"], "host")

    def test_host_fault_beside_an_unknown_no_verdict_attempt_is_left_unclassified(self):
        self.assertNotIn("failureKind", self.settle_fault(every_attempt=False))

    def test_a_missing_tool_at_the_limit_holds_the_queue_and_sends_nothing_back(self):
        """vocaro/queuekeeper#682: the entry waits, the hold names the Mac and the fix, and once the tool is there and
        the queue resumed the entry lands."""
        config = self.config()
        config["plugins"] = ["queuekeeper_apple"]
        config["queue"]["noVerdictRuns"] = 2
        fault = "swift failed for a tool its Mac lacks. " + "Install it with `stand-in --install`, in full. " * 9 + "The end"
        config["lanes"]["gate"]["command"] = ["python3", "-c", (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"if not Path({str(self.status)!r}).exists(): sys.exit(0)\n"
            f"Path(os.environ['QUEUEKEEPER_RESULTS_DIR'], 'missing-toolchain-fault.txt').write_text({fault!r})\n"
            "sys.exit(1)\n")]
        self.status.touch()
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "queued", said.getvalue())
        self.assertIn("run 1 of at most 2: unmeasured: swift failed for", said.getvalue())
        self.assertEqual(events.read(mq.Queue(self.repo).directory, kinds=["entry.failed"]), [])
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith(f"for a session, not the owner: gate could not run a tool on this Mac "
                                        f"({offload_host.mac_name()}), in the last of 2 runs without a verdict: "), held)
        self.assertIn(fault, held)
        self.assertIn("no entry is sent back", held)
        self.status.unlink()
        with patch.object(mq.Queue, "start"), patch("builtins.print"): mq.resume(self.repo)
        with patch("builtins.print"): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_remote_host_fault_requires_a_terminal_receipt_from_this_attempt_and_head(self):
        worker, _, receipt = self.stopped_worker()
        began = worker.lane_now[1]
        run = self.dispatch_of(worker, None)
        returned = {"stage": "work", "exitStatus": mq.lane_results.UNMEASURED, "stopped": False,
                    "receipt": {"project": {"revision": "tested"}, "outcome": "unmeasured", "hostFault": True}}
        outer = {"head": "tested", "commit": "tested", "dispatched": began + 1, "result": returned}
        source = run / "source.json"
        source.write_text(json.dumps(outer))
        self.assertTrue(mq.gate_host_fault(run, receipt.with_name("run.log"), "tested", began))
        self.assertFalse(mq.gate_host_fault(run, receipt.with_name("run.log"), "another", began))
        self.assertFalse(mq.gate_host_fault(run, receipt.with_name("run.log"), "tested", began + 2))
        for overrides in ({"stage": "provision"}, {"exitStatus": 0}, {"stopped": True}, {"stopped": None},
                          {"error": "result collection failed"}, {"receipt": None}):
            with self.subTest(overrides=overrides):
                source.write_text(json.dumps({**outer, "result": {**returned, **overrides}}))
                self.assertFalse(mq.gate_host_fault(run, receipt.with_name("run.log"), "tested", began))

    def remote_build_cache_fault(self, head, began, **evidence):
        return {"head": head, "commit": head, "dispatched": began + 1, "host": "fixture-remote", "lane": "gate",
                "local": {"name": "Fixture-Sender"}, "result": {
                    "stage": "work", "exitStatus": mq.lane_results.UNMEASURED, "stopped": False,
                    "host": {"name": "Fixture-Receiver"}, "receipt": {
                        "project": {"revision": head}, "outcome": "unmeasured", "hostFault": True,
                        "hostFaultKind": mq.plugins.HOST_BUILD_CACHE, "mac": "Fixture-Receiver",
                        "dispatchedFrom": "Fixture-Sender", **evidence}}}

    def test_a_local_retry_needs_recognized_evidence_from_the_matching_remote_host_and_lane(self):
        worker, _, receipt = self.stopped_worker()
        began = worker.lane_now[1]
        run = self.dispatch_of(worker, None)
        source = run / "source.json"
        evidence = self.remote_build_cache_fault("tested", began)
        read = lambda receiver=("fixture-remote", "gate"): mq.gate_host_fault(
            run, receipt.with_name("run.log"), "tested", began, receiver=receiver)
        source.write_text(json.dumps(evidence))
        self.assertTrue(read())
        self.assertFalse(read(("another-mac", "gate")))
        self.assertFalse(read(("fixture-remote", "another-lane")))
        for changes in ({"hostFaultKind": None}, {"hostFaultKind": "other-host-cause"},
                        {"mac": "Other-Receiver"}, {"dispatchedFrom": "Other-Sender"}):
            with self.subTest(changes=changes):
                source.write_text(json.dumps(self.remote_build_cache_fault("tested", began, **changes)))
                self.assertFalse(read())
        source.write_text(json.dumps({**evidence, "dispatched": began - 1}))
        self.assertFalse(read())

    def remote_faults(self, faulting, **evidence):
        """A remote.dispatch for gates that ran on fixture-remote while faulting(gates so far) says so, each
        returning an exact terminal receipt for its build-cache fault with evidence, and ran here after."""
        dispatch = self.base / "remote-gate"
        dispatch.mkdir(exist_ok=True)

        def remote_dispatch(root, lane, began):
            if lane != "gate" or not faulting(self.gates()): return None, None
            head = run(root, "git", "rev-parse", "HEAD")
            (dispatch / "source.json").write_text(json.dumps(self.remote_build_cache_fault(head, began, **evidence)))
            return dispatch, "fixture-remote"
        return remote_dispatch

    def test_a_confirmed_remote_build_cache_fault_retries_here_and_is_not_counted(self):
        """The owner's decision of 2026-11-27 (#68): a verified host fault of the other Mac leaves
        queue.noVerdictRuns where it was, as a locked screen does."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        settled = []
        def settle(worker, _what, *, macs):
            settled.append(macs()[0])

        with self.no_verdict_for(1), self.commands() as commands, \
                patch.object(mq.remote, "dispatch", side_effect=self.remote_faults(lambda gates: gates == 1)), \
                patch.object(mq.remote, "here_unfit", return_value=None), \
                patch.object(mq.Worker, "settle", settle), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(settled, [[None]])
        self.assertEqual(self.lane_runs(commands), [["python3", "scripts/qk", "run", "gate"],
                                                  ["python3", "scripts/qk", "run", "--here", "gate"]])
        self.assertRegex(said.getvalue(), r"no verdict: gate gave no verdict \(exit 3\) on \S.* for a verified host "
                         r"build-cache fault of that Mac, which queue\.noVerdictRuns does not count \(still 0 of at "
                         rf"most {mq.NO_VERDICT_RUNS}\); 1 such run of this batch, and {mq.HOST_FAULT_RUNS} send it "
                         r"back; its next attempt goes only to this Mac")
        self.assertNotIn("run 1 of at most", said.getvalue())

    def test_a_remote_sigterm_exhausts_the_ordinary_limit_with_its_evidence(self):
        reason = "the run process exited by SIGTERM (sender unknown)"
        result = {"exitStatus": -15, "stage": "work", "stopped": False, "stopReason": reason,
                  "receipt": {"outcome": "failed-or-interrupted", "command": ["python3", "scripts/qk", "unittest"],
                              "error": "Stopped by SIGTERM after its command and observed descendants ended"}}
        dispatch = self.base / "remote-gate"
        dispatch.mkdir()
        (dispatch / "source.json").write_text(json.dumps(self.dispatch_receipt(**result)))
        (dispatch / "run.log").write_text(
            "Ran 1 test in 0.1s\n\nOK\n"
            "queuekeeper unittest: 1 tests (0 skipped) in 2 processes, 2 at a time, 1.2s: "
            "UNMEASURED: 1 of 2 processes not run or not finished (stopped by SIGTERM)\n"
            "Not reached or not finished, 2 of 3 tests in 1 modules (stopped by SIGTERM); the list was not saved\n")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.no_verdict_for(99, str(mq.remote.exit_status(result))), \
                patch.object(mq.remote, "dispatch", return_value=(dispatch, "fixture-remote")), \
                patch.object(mq.Worker, "settle", return_value=None), contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        self.assertEqual(self.gates(), mq.NO_VERDICT_RUNS, said.getvalue())
        entry = self.state(identifier)
        self.assertTrue(entry["noVerdict"])
        self.assertIn(reason, entry["why"])
        self.assertIn("2 tests did not finish", entry["why"])
        self.assertEqual(entry["failedDispatch"]["interruption"]["unfinished"], 2)
        found = agent_results.entry_result(mq.Queue(self.repo), entry)
        self.assertEqual(found["failure"]["category"], "gate-no-verdict")
        self.assertEqual(found["tests"], {"passed": 1, "failed": 0, "skipped": 0, "unmeasured": 2, "ran": 1})
        self.assertNotIn("a", self.main_files())

    def test_an_unattributed_remote_no_verdict_still_counts(self):
        """The negative control: a remote receipt with no recognized host cause counts, and keeps its placement."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.no_verdict_for(1), self.commands() as commands, \
                patch.object(mq.remote, "dispatch",
                             side_effect=self.remote_faults(lambda gates: gates == 1, hostFaultKind=None)), \
                patch.object(mq.remote, "here_unfit", return_value=None), \
                patch.object(mq.Worker, "settle", lambda *_, **__: None), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.lane_runs(commands), [["python3", "scripts/qk", "run", "gate"]] * 2)
        self.assertIn(f"run 1 of at most {mq.NO_VERDICT_RUNS}", said.getvalue())
        self.assertNotIn("does not count", said.getvalue())

    def test_a_mac_that_faults_on_every_run_sends_the_batch_back_at_host_fault_runs(self):
        """The bound on uncounted runs: with this Mac unfit for the lane, each retry goes back to the faulting Mac,
        past queue.noVerdictRuns, until HOST_FAULT_RUNS send the batch back as the host's."""
        self.assertGreater(mq.HOST_FAULT_RUNS, mq.NO_VERDICT_RUNS)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.no_verdict_for(99), \
                patch.object(mq.remote, "dispatch", side_effect=self.remote_faults(lambda gates: True)), \
                patch.object(mq.remote, "here_unfit", return_value="the fixture keeps the lane off this Mac"), \
                patch.object(mq.Worker, "settle", lambda *_, **__: None), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        self.assertEqual(self.gates(), mq.HOST_FAULT_RUNS, said.getvalue())
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said.getvalue())
        self.assertTrue(entry["noVerdict"])
        self.assertEqual(entry["failureKind"], "host")
        self.assertIn(f"in {mq.HOST_FAULT_RUNS} runs of this batch, the most HOST_FAULT_RUNS allows "
                      f"({mq.HOST_FAULT_RUNS})", entry["why"])
        self.assertIn("its next attempt is placed as usual", said.getvalue())

    def test_a_no_verdict_send_back_quotes_the_error_its_own_receipt_records(self):
        """A lane that reached its own limit: the real qk run, its real receipt, and a log that just stops (#288)."""
        config = self.config()
        # This receipt must exercise the timeout, even after the fixture has enough fast holds
        # for a shorter default stall bound.
        config["lanes"]["gate"] = {"command": ["python3", "-c", "import time; time.sleep(120)"], "timeout": 2,
                                    "stall": {"seconds": 1, "action": "report"}}
        config["queue"]["noVerdictRuns"] = 1
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch("builtins.print"): self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        held = self.state(identifier)["why"]
        self.assertIn(f"the last with exit 3 on this Mac ({offload_host.mac_name()}), unmeasured: Owned command timed "
                      "out after 2s: python3", held)
        self.assertNotIn(self.NOTHING, held)

    def test_the_cause_is_the_receipts_error_when_the_log_names_no_test(self):
        worker, log, receipt = self.stopped_worker()
        receipt.write_text(json.dumps({"outcome": "unmeasured", "error": self.TIMED_OUT}))
        self.assertEqual(worker.no_verdict_cause(3, log), f"unmeasured: {self.TIMED_OUT}")
        # An unreadable log says no more than one that names no test.
        self.assertEqual(worker.no_verdict_cause(3, self.base / "missing.log"), f"unmeasured: {self.TIMED_OUT}")
        # Shortened as a test's name is, and kept on the hold's one line.
        receipt.write_text(json.dumps({"error": "first line\n  second " + "x" * 400}))
        said = worker.no_verdict_cause(3, log).removeprefix("unmeasured: ")
        self.assertEqual(len(said), mq.UNMEASURED_SHOWN)
        self.assertTrue(said.startswith("first line second x"), said)
        self.assertTrue(said.endswith("..."), said)

    def test_the_cause_of_a_run_on_the_farm_mac_is_in_the_receipt_that_came_back(self):
        # As remote files it: the lane's own receipt under result, as offload_host read it on another Mac.
        worker, log, _ = self.stopped_worker()
        run = self.dispatch_of(worker, json.dumps({"host": "worker", "result": {
            "exitStatus": 3, "receipt": {"outcome": "unmeasured", "error": self.TIMED_OUT}}}))
        self.assertEqual(worker.no_verdict_cause(3, log), f"unmeasured: {self.TIMED_OUT}")
        # What stopped the run there, where the lane wrote no receipt.
        (run / "source.json").write_text(json.dumps({"host": "worker", "result": {"error": "the checkout is gone"}}))
        self.assertEqual(worker.no_verdict_cause(3, log), "unmeasured: the checkout is gone")

    def test_with_no_receipt_of_this_run_that_says_why_the_cause_is_the_fixed_text(self):
        worker, log, receipt = self.stopped_worker()
        self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)  # no receipt at all
        for said in (b"{not json", b'"a string"', b"[1]", b"null", b"\xff\xfe", b'{"outcome": "unmeasured"}',
                     b'{"error": ""}', b'{"error": "  \\n"}', b'{"error": 7}', b'{"error": null}', b'{"result": "text"}',
                     b'{"result": {"receipt": "text"}}'):
            with self.subTest(said=said):
                receipt.write_bytes(said)
                self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)
        # An earlier run's receipt is not this one's.
        receipt.write_text(json.dumps({"error": self.TIMED_OUT}))
        os.utime(receipt, (worker.lane_now[1] - 10, worker.lane_now[1] - 10))
        self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)
        # A worker that has run no lane has no receipt to read.
        lane_now, worker.lane_now = worker.lane_now, None
        self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)
        # A receipt that is a directory cannot be read either.
        worker.lane_now = lane_now
        receipt.unlink()
        receipt.mkdir()
        self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)

    def test_a_run_on_the_farm_mac_with_an_absent_or_malformed_receipt_gets_the_fixed_text(self):
        for said in (None, "{not json", "[1]", json.dumps({"host": "worker", "result": {"exitStatus": 3}})):
            with self.subTest(said=said):
                worker, log, _ = self.stopped_worker()
                self.dispatch_of(worker, said)
                self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)

    def test_tests_the_log_names_and_the_other_causes_keep_their_words(self):
        worker, log, receipt = self.stopped_worker()
        receipt.write_text(json.dumps({"error": self.TIMED_OUT}))
        log.write_text("test_voices (m.Voices) ... skipped 'Unmeasured: the voices were not ready in 500 s'\n")
        self.assertEqual(worker.no_verdict_cause(3, log), "unmeasured: 1 test, the first test_voices (m.Voices) ... "
                                                          "skipped 'Unmeasured: the voices were not ready in 500 s'")
        self.assertEqual(worker.no_verdict_cause(75, log), "no admission: the host stayed at capacity")
        self.assertIn("configuration", worker.no_verdict_cause(78, log))
        worker.timed_out = "gate reached its limit: after 7200 s"
        self.assertEqual(worker.no_verdict_cause(3, log), "unmeasured: gate reached its limit: after 7200 s")

    VOIDED = ("Unmeasured: RunGroupAwareFractureComponentUnionChecks voided its own measurement (gate exit 3) - 15 "
              "row(s) pass, none fail, but a timing it depends on could not be trusted. Rerun on an idle machine.")

    def test_a_log_that_names_no_test_gives_the_projects_own_reason(self):
        """example-project's gate of 2026-11-12, which said in a line of its own what it could not measure (vocaro/queuekeeper#30)."""
        worker, log, receipt = self.stopped_worker()
        log.write_text("test_last (m.Passed) ... ok\n" + self.VOIDED + "\n" + "done\n")
        self.assertEqual(worker.no_verdict_cause(3, log), f"unmeasured, and its log says: {self.VOIDED}")
        # The last of several, bounded as a test's line is.
        log.write_text(f"Unmeasured: the first\n{self.VOIDED}\nUnmeasured: {'x' * 400}\n")
        said = worker.no_verdict_cause(3, log)
        self.assertTrue(said.startswith("unmeasured, and its log says (3 such lines, the last): Unmeasured: xxx"), said)
        self.assertEqual(len(said.split("the last): ", 1)[1]), mq.UNMEASURED_SHOWN)
        # A test the log reports unmeasured, and an error the receipt records, still come first.
        log.write_text(self.VOIDED + "\ntest_voices (m.Voices) ... skipped 'Unmeasured: the voices were not ready'\n")
        self.assertEqual(worker.no_verdict_cause(3, log), "unmeasured: 1 test, the first test_voices (m.Voices) ... "
                                                          "skipped 'Unmeasured: the voices were not ready'")
        log.write_text(self.VOIDED + "\n")
        receipt.write_text(json.dumps({"error": self.TIMED_OUT}))
        self.assertEqual(worker.no_verdict_cause(3, log), f"unmeasured: {self.TIMED_OUT}")
        # A line of another prefix is not guessed at.
        receipt.unlink()
        log.write_text(self.VOIDED.replace("Unmeasured:", "NON-RUN:") + "\n")
        self.assertEqual(worker.no_verdict_cause(3, log), self.NOTHING)

    def test_the_send_back_and_the_worker_log_quote_the_projects_reason(self):
        """A real qk run of a gate that says why in its own line and exits 3: the worker's no-verdict line, the recorded
        reason and qk queue status quote it (vocaro/queuekeeper#30)."""
        config = self.config()
        config["lanes"]["gate"] = {"command": ["python3", "-c", f"print({self.VOIDED!r}); raise SystemExit(3)"]}
        config["queue"]["noVerdictRuns"] = 2
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.object(mq.Worker, "settle", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.work()
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn(f"no verdict (exit 3), run 1 of at most 2: unmeasured, and its log says: {self.VOIDED}",
                      said.getvalue())
        held = self.state(identifier)["why"]
        self.assertIn(f"the last with exit 3 on this Mac ({offload_host.mac_name()}), unmeasured, and its log says: "
                      f"{self.VOIDED}, the most queue.noVerdictRuns allows (2)", held)
        snapshot, _ = mq.reading(self.repo)
        self.assertIn(self.VOIDED, json.dumps(snapshot))

    BUSY = BUSY_CPU

    def test_a_retry_waits_while_the_load_is_high_and_starts_once_it_drops(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        # The second gate passes only if it starts after the host settled: the load is what voided the first.
        with self.host([self.BUSY, self.BUSY, self.BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(slept, [mq.SETTLE_POLL] * 3)
        self.assertEqual(self.gates(), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        log = said.getvalue()
        self.assertIn("the CPU is 95% busy, at or above HEAVY_BUSY_LIMIT=75%: the lanes run again once the host settles", log)
        self.assertIn(f"the host settled after {3 * mq.SETTLE_POLL}s and 4 looks; one-minute load first 40, highest 40, "
                      "last 3: the lanes run again", log)

    def test_a_retry_whose_host_stays_busy_past_the_bound_sends_back_and_says_why(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.host([self.BUSY]) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(sum(slept), mq.SETTLE_LIMIT)
        self.assertEqual(len(slept), mq.SETTLE_LIMIT // mq.SETTLE_POLL)
        # No second gate: the entry comes back with the reason the Mac could not run it.
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "failed")
        held = self.state(identifier)["why"]
        self.assertIn(f"the lanes gave no verdict in 1 run in a row, the last with exit 3 on this Mac "
                      f"({offload_host.mac_name()}), unmeasured, with no test its log names, and the host did not settle in {mq.SETTLE_LIMIT}s (the CPU is 95% busy, at or above", held)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn(f"the host did not settle in {mq.SETTLE_LIMIT}s and {len(slept) + 1} looks", said.getvalue())
        # A line every SETTLE_REPORT while it waited, not one per look.
        self.assertEqual(said.getvalue().count("still waiting"), mq.SETTLE_LIMIT // mq.SETTLE_REPORT)
        self.pressure.side_effect = None
        self.status.unlink()
        [retry] = self.add("a")
        self.work()
        self.assertEqual(self.state(retry)["state"], "landed")

    def test_every_retry_waits_for_the_host_to_settle(self):
        """Each run after the first starts only once the host settled, never into the load that voided the last."""
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        started = []
        real = mq.Worker.gate
        def gate(worker, *arguments):
            started.append(self.pressure.call_count)
            return real(worker, *arguments)
        with self.host([self.BUSY, None, self.BUSY, self.BUSY, None]) as (slept, said), \
                patch.object(mq.Worker, "gate", gate):
            self.assertEqual(self.work(), 0)
        # The first gate before any look; the second after the second look settled; the third after the fifth.
        self.assertEqual(started, [0, 2, 5])
        self.assertEqual(slept, [mq.SETTLE_POLL] * 3)
        self.assertEqual(self.gates(), 3)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertIn("in 3 runs in a row", self.state(identifier)["why"])
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(said.getvalue().count("settled after"), 2)

    def test_a_failure_comes_back_at_once_without_a_wait(self):
        """Negative control: only no verdict waits for the host. A lane's failure, alone or bisected, never does."""
        self.commit("a", "a"); self.commit("bad", "bad")
        ids = self.add("a", "bad")
        with self.host([self.BUSY]) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "failed"])
        self.assertEqual(slept, [])
        self.assertEqual(self.pressure.call_count, 0)
        self.assertNotIn("settle", said.getvalue())
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_stop_during_the_wait_ends_it_and_leaves_the_entry_waiting(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.host([self.BUSY]) as (slept, _), \
                patch.object(mq.processes, "requested", side_effect=lambda: 15 if slept else None):
            with self.assertRaisesRegex(mq.processes.Interrupted, "waited for the host to settle"): self.work()
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_a_worker_that_died_leaves_its_batch_to_the_next(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        queue = mq.Queue(self.repo)
        queue.mark([queue.read(identifier)], "testing")
        self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_a_held_queue_runs_nothing(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        mq.Queue(self.repo).hold("owner's decision")
        self.work()
        self.assertEqual(self.gates(), 0)
        self.assertEqual(self.state(identifier)["state"], "queued")


# Files, as `qk run` does for a lane another Mac ran, a dispatch record in the checkout's
# .build/queuekeeper/remote/.dispatches/LANE/, named for the second it started unless the receipt names
# one, and holding the receipt that sys.argv[1] holds, if any; then runs lane.py with the rest.
DISPATCHING_LANE = """import json, os, pathlib, runpy, sys, time
receipt = pathlib.Path(sys.argv[1])
if receipt.exists():
    said = json.loads(receipt.read_text())
    name = said.pop("name", None) or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}"
    run = pathlib.Path(".build/queuekeeper/remote/.dispatches/gate") / name
    run.mkdir(parents=True, exist_ok=True)
    if said: (run / "source.json").write_text(json.dumps(said))
sys.argv = ["lane.py", *sys.argv[2:]]
runpy.run_path("lane.py", run_name="__main__")
"""


class FarmMacSettle(Fixture):
    """The settle wait reads the Mac the lane ran on (#140): another Mac, faked at offload_host's answer
    (remote.ask), when the lane's dispatch says it ran there; this Mac otherwise."""
    HOST = "fake-mac"
    LOCAL_BUSY = ("cpu", "the CPU is 95% busy, at or above HEAVY_BUSY_LIMIT=75%")
    THERE_BUSY = {"load": 30.0, "cpuBusy": 90.0, "busyLimit": 75.0, "memory": 1}
    THERE_SETTLED = {"load": 2.0, "cpuBusy": 20.0, "busyLimit": 75.0, "memory": 1}

    def setUp(self):
        super().setUp()
        self.receipt = self.base / "receipt"
        (self.repo / "dispatching.py").write_text(DISPATCHING_LANE)
        run(self.repo, "git", "add", "dispatching.py")
        run(self.repo, "git", "commit", "-qm", "Add the dispatching lane")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        config = self.config()
        config["lanes"]["gate"]["command"] = ["python3", "dispatching.py", str(self.receipt), str(self.counter),
                                              str(self.status)]
        self.publish(config)

    def ran_there(self, **receipt):
        self.receipt.write_text(json.dumps({"host": self.HOST, "ranOn": "second Mac", **receipt}))

    @contextlib.contextmanager
    def farm_mac(self, answers):
        """Another Mac's answers to the pressure request, one per look, the last repeating; an exception
        among them is raised, as remote.ask raises for another Mac it cannot reach. Yields the requests."""
        asked = []
        def ask(host, request, timeout=None):
            if "activeLanding" in request:
                return {"active": False}
            asked.append((host, request))
            said = answers[min(len(asked) - 1, len(answers) - 1)]
            if isinstance(said, Exception): raise said
            return said
        with patch.object(mq.remote, "ask", side_effect=ask): yield asked

    @contextlib.contextmanager
    def passing_after_no_verdict(self):
        """The retry passes: the status file that voided the first gate goes once it has."""
        real = mq.Worker.gate
        def gate(worker, *arguments):
            result = real(worker, *arguments)
            if result[0] == 3: self.status.unlink()
            return result
        with patch.object(mq.Worker, "gate", gate): yield

    def test_a_lane_the_farm_mac_ran_waits_for_that_mac_not_this_one(self):
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        # This Mac stays busy throughout: a wait that read it would hold, not land.
        with self.farm_mac([self.THERE_BUSY, self.THERE_BUSY, self.THERE_SETTLED]) as asked, \
                self.host([self.LOCAL_BUSY]) as (slept, said), self.passing_after_no_verdict():
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 2)
        self.assertEqual(slept, [mq.SETTLE_POLL] * 2)
        self.assertEqual(asked, [(self.HOST, {"pressure": True})] * 3)
        self.assertEqual(self.pressure.call_count, 0)
        log = said.getvalue()
        self.assertIn(f"no verdict (exit 3) from {self.HOST}", log)
        self.assertIn(f"on {self.HOST}, the CPU is 90% busy, at or above HEAVY_BUSY_LIMIT=75% ({self.HOST}'s limit): "
                      f"the lanes run again once {self.HOST} settles", log)
        self.assertIn(f"{self.HOST} settled after {2 * mq.SETTLE_POLL}s and 3 looks; one-minute load first 30, "
                      "highest 30, last 2: the lanes run again", log)

    def test_a_farm_mac_that_stays_busy_is_named_in_the_send_back(self):
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        # This Mac is settled throughout: a wait that read it would run the lanes again at once.
        with self.farm_mac([{"load": 1.0, "cpuBusy": 10.0, "busyLimit": 75.0, "memory": 2}]), self.host([None]) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(sum(slept), mq.SETTLE_LIMIT)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.state(identifier)["state"], "failed")
        self.assertEqual(self.pressure.call_count, 0)
        self.assertIn(f"{self.HOST} did not settle in {mq.SETTLE_LIMIT}s (on {self.HOST}, memory pressure is level 2 "
                      "(warning), not 1 (normal))", self.state(identifier)["why"])

    def test_a_lane_that_ran_here_reads_only_this_mac(self):
        """Negative control: no dispatch record, so another Mac is never asked."""
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.farm_mac([AssertionError("another Mac was asked")]) as asked, \
                self.host([self.LOCAL_BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(asked, [])
        self.assertEqual(self.pressure.call_count, 2)
        self.assertIn("the host settled after", said.getvalue())
        self.assertNotIn(self.HOST, said.getvalue())

    def test_a_dispatch_that_only_prepared_or_started_before_the_lane_reads_this_mac(self):
        """Negative controls: nothing ran on another Mac during this lane's run."""
        for case, receipt in [("prepared", {"stage": "preparation", "outcome": "failed-or-interrupted"}),
                              ("earlier", {"name": "20200101T000000Z-1"})]:
            with self.subTest(case):
                self.status.write_text("3")
                self.ran_there(**receipt)
                self.commit(f"a-{case}", f"a-{case}")
                [identifier] = self.add(f"a-{case}")
                self.pressure.reset_mock()
                with self.farm_mac([AssertionError("another Mac was asked")]) as asked, \
                        self.host([self.LOCAL_BUSY, None], then=self.status.unlink):
                    self.assertEqual(self.work(), 0)
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(asked, [])
                self.assertEqual(self.pressure.call_count, 2)

    def test_a_farm_mac_out_of_reach_falls_back_to_this_macs_reading_saying_so(self):
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        lost = mq.remote.Misconfigured(f"{self.HOST} cannot be reached: ssh: Could not resolve hostname", "wake it")
        # Out of reach at both looks, while this Mac is busy and then settled; asked again at each.
        with self.farm_mac([lost]) as asked, \
                self.host([self.LOCAL_BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(len(asked), 2)
        self.assertEqual(self.pressure.call_count, 2)
        log = said.getvalue()
        self.assertEqual(log.count("cannot be read, so the wait reads this Mac's load instead"), 1)
        self.assertIn(f"{self.HOST}, where the lanes ran, cannot be read, so the wait reads this Mac's load instead: "
                      f"{self.HOST} cannot be reached", log)
        self.assertIn("the host settled after", log)

    def test_a_farm_mac_that_answers_again_is_read_again(self):
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        lost = mq.remote.Unavailable(f"{self.HOST} did not report its load: it answered None")
        with self.farm_mac([lost, self.THERE_SETTLED]), self.host([self.LOCAL_BUSY]) as (slept, said), \
                self.passing_after_no_verdict():
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.pressure.call_count, 1)
        self.assertIn(f"{self.HOST}'s load can be read again: reading it", said.getvalue())
        self.assertIn(f"{self.HOST} settled after {mq.SETTLE_POLL}s and 2 looks", said.getvalue())

    # Before a retry the wait reads the Mac the retry could use, not the one that voided the last run (#253): two
    # fake Macs, the second by its capacity and pressure answers and this one by its capacity and resources.pressure.
    FREE = {"slots": 3, "slotsMax": 3, "busy": [], "busyLimit": 75.0}
    FULL = {"slots": 3, "slotsMax": 3, "busy": [0, 1, 2], "busyLimit": 75.0}

    @contextlib.contextmanager
    def macs(self, there, here):
        """Another Mac whose capacity reads there and this Mac's here, each a reading or a function of nothing."""
        read = lambda found: found() if callable(found) else found
        with farm_fixture.only(self.HOST), \
                patch.object(mq.remote, "capacity_there", side_effect=lambda host: read(there)), \
                patch.object(mq.offload_host, "capacity", side_effect=lambda **_: read(here)):
            yield

    def test_a_loaded_farm_mac_the_retry_would_use_is_waited_for_though_this_mac_voided_the_run(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        # The run was here, and this Mac has settled; the old wait read this Mac and retried at once.
        with self.macs(self.FREE, self.FREE), self.farm_mac([self.THERE_BUSY, self.THERE_SETTLED]) as asked, \
                self.host([None]) as (slept, said), self.passing_after_no_verdict():
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(asked, [(self.HOST, {"pressure": True})] * 2)
        self.assertEqual(self.pressure.call_count, 0)
        log = said.getvalue()
        # Both Macs have room and neither reading gives a busy share, so the farm's Mac comes before this Mac.
        self.assertIn(f"the lanes run next on {self.HOST}, where gate would go: {self.HOST} has the most headroom of "
                      "the Macs with spare capacity, its CPU unread: this Mac its CPU unread", log)
        self.assertIn(f"the lanes run again once {self.HOST} settles", log)

    def test_a_loaded_this_mac_the_retry_would_use_is_waited_for_though_the_farm_mac_voided_the_run(self):
        """2026-11-07's shape: the wait settled worker, and the retry went to this Mac."""
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        # This Mac has the free slot; another Mac voided the run, has none, and reads settled throughout.
        with self.macs(self.FULL, self.FREE), self.farm_mac([self.THERE_SETTLED]) as asked, \
                self.host([self.LOCAL_BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(asked, [])
        self.assertEqual(self.pressure.call_count, 2)
        log = said.getvalue()
        self.assertIn("the lanes run next on this Mac, the one with spare capacity for gate", log)
        self.assertIn("the lanes run again once this Mac settles", log)
        self.assertIn("this Mac settled after", log)

    def test_a_settled_target_does_not_wait_for_the_loaded_mac_it_will_not_use(self):
        """Negative controls, each way round: the Mac that will not take the retry stays loaded."""
        for name, there, here, ran_there, answers, looks, read_here in [
                ("second", self.FREE, self.FREE, False, [self.THERE_SETTLED], [self.LOCAL_BUSY], 0),
                ("this", self.FULL, self.FREE, True, [self.THERE_BUSY], [None], 1)]:
            with self.subTest(name):
                self.status.write_text("3")
                if ran_there: self.ran_there()
                else: self.receipt.unlink(missing_ok=True)
                self.commit(f"a-{name}", f"a-{name}")
                [identifier] = self.add(f"a-{name}")
                self.pressure.reset_mock()
                with self.macs(there, here), self.farm_mac(answers) as asked, self.host(looks) as (slept, said), \
                        self.passing_after_no_verdict():
                    self.assertEqual(self.work(), 0)
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(slept, [])
                self.assertEqual(len(asked), 1 - read_here)
                self.assertEqual(self.pressure.call_count, read_here)
                self.assertNotIn("settles", said.getvalue())

    def test_with_neither_mac_free_the_retry_waits_for_both_since_either_may_admit_it(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.macs(self.FULL, self.FULL), self.farm_mac([self.THERE_SETTLED]) as asked, \
                self.host([self.LOCAL_BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(len(asked), 2)
        self.assertEqual(self.pressure.call_count, 2)
        log = said.getvalue()
        self.assertIn("the lanes run next on whichever Mac admits gate first, since none has spare capacity", log)
        self.assertIn(f"{self.HOST} and this Mac settled after", log)

    def test_the_target_is_read_at_each_look_as_slots_come_and_go(self):
        self.status.write_text("3")
        self.commit("a", "a")
        [identifier] = self.add("a")
        readings = iter([self.FREE, self.FULL])
        # Another Mac has a slot at the first look, loaded, and none at the second, when this Mac has settled.
        with self.macs(lambda: next(readings, self.FULL), self.FREE), self.farm_mac([self.THERE_BUSY]) as asked, \
                self.host([None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, [mq.SETTLE_POLL])
        self.assertEqual(len(asked), 1)
        self.assertEqual(self.pressure.call_count, 1)
        self.assertEqual(said.getvalue().count("the lanes run next on "), 2)

    def test_a_farm_mac_whose_capacity_cannot_be_read_leaves_this_mac_the_retry_goes_to(self):
        self.status.write_text("3")
        self.ran_there()
        self.commit("a", "a")
        [identifier] = self.add("a")
        def away(): raise mq.remote.Unreachable(f"{self.HOST} cannot be reached: it is asleep", "wake it")
        with self.macs(away, self.FREE), self.farm_mac([AssertionError("another Mac was read")]) as asked, \
                self.host([None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(asked, [])
        self.assertIn(f"the lanes run next on this Mac, since {self.HOST}'s capacity cannot be read: {self.HOST} "
                      "cannot be reached: it is asleep", said.getvalue())

    def test_a_lane_that_stays_on_this_mac_reads_only_this_mac(self):
        self.status.write_text("3")
        config = self.config()
        config["lanes"]["gate"]["here"] = "a measurement tied to this Mac"
        self.publish(config)
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.macs(AssertionError, AssertionError), self.farm_mac([AssertionError("another Mac was read")]) as asked, \
                self.host([self.LOCAL_BUSY, None], then=self.status.unlink) as (slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(asked, [])
        self.assertIn("the lanes run next on this Mac, since gate runs only there", said.getvalue())


class FarmMacReading(unittest.TestCase):
    """remote.pressure_there and remote.dispatched alone, and the reading offload_host gives."""

    def test_the_farm_macs_reading_is_judged_by_its_own_limit(self):
        # The load is what the queue logs; the busy share is what judges, so a high load alone refuses nothing.
        # The limit is quoted as that Mac's, and where it is set there when its reading says so, which an older
        # toolkit's does not (vocaro/queuekeeper#29).
        cases = [({"load": 2.0, "cpuBusy": 75.0, "busyLimit": 75.0, "memory": 1},
                  ("cpu", "the CPU is 75% busy, at or above HEAVY_BUSY_LIMIT=75% (fake-mac's limit)")),
                 ({"load": 2.0, "cpuBusy": 91.0, "busyLimit": 90.0, "memory": 1, "limitsFile": "/Users/x/limits.json",
                   "limitsFrom": {"busyLimit": "/Users/x/limits.json"}},
                  ("cpu", "the CPU is 91% busy, at or above HEAVY_BUSY_LIMIT=90% (fake-mac's limit, set in "
                          "/Users/x/limits.json)")),
                 ({"load": 2.0, "cpuBusy": 80.0, "busyLimit": 75.0, "memory": 1, "limitsFile": "/Users/x/limits.json",
                   "limitsFrom": {"busyLimit": "default"}},
                  ("cpu", "the CPU is 80% busy, at or above HEAVY_BUSY_LIMIT=75% (fake-mac's limit, the default, since "
                          "/Users/x/limits.json does not set it)")),
                 ({"load": 66.0, "cpuBusy": 74.9, "busyLimit": 75.0, "memory": 1}, None),
                 ({"load": 2.0, "cpuBusy": 40.0, "busyLimit": 75.0, "memory": 4},
                  ("memory", "memory pressure is level 4 (critical), not 1 (normal)")),
                 ({"load": None, "cpuBusy": 40.0, "busyLimit": 75.0, "memory": None},
                  ("memory", "memory pressure, which must be level 1 (normal), cannot be read")),
                 ({"load": 2.0, "cpuBusy": None, "busyLimit": 75.0, "memory": 1},
                  ("cpu", "the CPU's busy share, which HEAVY_BUSY_LIMIT=75% (fake-mac's limit) bounds, is unavailable")),
                 ({"load": 2.0, "cpuBusy": True, "busyLimit": 75.0, "memory": 1},
                  ("cpu", "the CPU's busy share, which HEAVY_BUSY_LIMIT=75% (fake-mac's limit) bounds, is unavailable"))]
        for answer, expected in cases:
            with self.subTest(answer=answer), patch.object(mq.remote, "ask", return_value=answer) as ask:
                self.assertEqual(mq.remote.pressure_there("fake-mac"), (expected, answer["load"]))
                ask.assert_called_once_with("fake-mac", {"pressure": True}, timeout=mq.remote.CENSUS_TIMEOUT)

    NO_MORE = " and admitted work runs there, so it takes no more"

    def test_a_macs_capacity_is_judged_by_its_slots_its_cpu_and_what_runs_there(self):
        """remote.spare, which qk run judges the Macs by before it chooses one."""
        idle = {"slots": 3, "slotsMax": 5, "busy": [], "load": 2.0, "cpuBusy": 20.0, "busyLimit": 75.0, "wholeHost": [],
                "exclusive": []}
        cases = [
            (idle, {}, None),
            ({**idle, "busy": [0, 1]}, {}, None),
            # With every guaranteed slot busy, a slot beyond them is room where admission would open one
            # (vocaro/queuekeeper#211): under the Mac's CPU limit, and none once every slot is busy.
            ({**idle, "busy": [0, 1, 2]}, {}, None),
            ({**idle, "busy": [0, 1, 2, 3]}, {}, None),
            ({**idle, "busy": [0, 1, 2, 3, 4]}, {}, "every guaranteed slot of another Mac is busy (HEAVY_SLOTS=3)"),
            ({**idle, "busy": [0, 1, 2], "cpuBusy": 75.0}, {},
             "another Mac is busy (CPU 75% busy, at or above its HEAVY_BUSY_LIMIT=75%)" + self.NO_MORE),
            ({**idle, "busy": [0, 1, 2], "cpuBusy": None}, {},
             "every guaranteed slot of another Mac is busy (HEAVY_SLOTS=3), and the CPU busy share of another Mac, which "
             "HEAVY_BUSY_LIMIT=75% (another Mac's limit) bounds, is unavailable"),
            ({**idle, "busy": [3, 4]}, {}, None),
            # A Mac with nothing admitted has room for one job however busy its CPU, as its admission admits the
            # first (the owner's decision, 2026-11-17, vocaro/queuekeeper#211).
            ({**idle, "cpuBusy": 75.0}, {}, None),
            ({**idle, "cpuBusy": 99.6}, {}, None),
            ({**idle, "cpuBusy": None}, {}, None),
            # With admitted work running there it takes no more at or over its limit, with guaranteed slots free or
            # not: the case of 2026-11-07, another Mac at 93% against its 90% with two of four slots free, which then
            # counted as room. Under the limit, or with a share that cannot be read, a free guaranteed slot is room.
            ({**idle, "slots": 4, "busy": [0, 1], "cpuBusy": 93.0, "busyLimit": 90.0}, {},
             "another Mac is busy (CPU 93% busy, at or above its HEAVY_BUSY_LIMIT=90%)" + self.NO_MORE),
            ({**idle, "slots": 4, "busy": [0, 1], "cpuBusy": 89.9, "busyLimit": 90.0}, {}, None),
            ({**idle, "slots": 4, "busy": [0, 1], "cpuBusy": None, "busyLimit": 90.0}, {}, None),
            # A whole-host lane waits for that work to end at any reading, since it runs alone (vocaro/queuekeeper#536).
            ({**idle, "busy": [3], "cpuBusy": 80.0}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 1 beyond the guaranteed ones is busy"),
            ({**idle, "busy": [0, 1, 2], "cpuBusy": 99.6}, {},
             "another Mac is busy (CPU 100% busy, at or above its HEAVY_BUSY_LIMIT=75%)" + self.NO_MORE),
            # The case of historical issue 200: a load of 40 against the old limit of 7.5, with the CPU half idle.
            ({**idle, "load": 40.0, "cpuBusy": 52.0}, {}, None),
            ({**idle, "busy": [0, 1, 2], "wholeHost": ["ExampleLibrary gate"]}, {},
             "another Mac is running a whole-host lane: ExampleLibrary gate"),
            ({**idle, "busy": [0, 1, 2, 3, 4], "exclusive": ["ExampleProject timed"]}, {},
             "exclusive work holds another Mac: ExampleProject timed"),
            # A whole-host lane needs every guaranteed slot; an exclusive one every slot.
            ({**idle, "busy": [0]}, {"whole_host": True},
             "a whole-host lane needs every guaranteed slot of another Mac (HEAVY_SLOTS=3) free, and 1 is busy"),
            # And, since it runs alone, every slot beyond them (vocaro/queuekeeper#536).
            ({**idle, "busy": [3]}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 1 beyond the guaranteed ones is busy"),
            ({**idle, "busy": [3]}, {"exclusive": True},
             "exclusive work needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's limit) free, "
             "and 1 is busy"),
            ({**idle, "busy": [0, 3]}, {"exclusive": True},
             "exclusive work needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's limit) free, "
             "and 2 are busy"),
            ({**idle, "cpuBusy": 80.0}, {"whole_host": True}, None),
            ({**idle, "cpuBusy": 80.0}, {"exclusive": True}, None),
        ]
        for reading, need, expected in cases:
            with self.subTest(reading=reading, need=need):
                self.assertEqual(mq.remote.spare(reading, "another Mac", **need), expected)
        self.assertIsNone(mq.remote.spare({**idle, "cpuBusy": 90.0}, "this Mac"))
        # Beyond the guaranteed slots, the CPU's busy share still bounds the work (KeptSlotsTests).
        self.assertEqual(mq.remote.spare({**idle, "cpuBusy": 90.0, "kept": "ExampleLibrary gate"}, "this Mac"),
                         "this Mac is busy (CPU 90% busy, at or above its HEAVY_BUSY_LIMIT=75%)")
        # A reading that says where the Mac sets its limits has the reason say it too (vocaro/queuekeeper#29).
        sourced = {**idle, "limitsFile": "/Users/x/limits.json",
                   "limitsFrom": {"slotsMax": "/Users/x/limits.json", "busyLimit": "HEAVY_BUSY_LIMIT"}}
        self.assertEqual(mq.remote.spare({**sourced, "cpuBusy": 90.0, "kept": "ExampleLibrary gate"}, "worker"),
                         "worker is busy (CPU 90% busy, at or above its HEAVY_BUSY_LIMIT=75%, set in the "
                         "environment)")
        self.assertEqual(mq.remote.spare({**sourced, "busy": [3]}, "worker", exclusive=True),
                         "exclusive work needs every slot of worker up to HEAVY_SLOTS_MAX=5 (worker's limit, set "
                         "in /Users/x/limits.json) free, and 1 is busy")
        # Another Mac's reading comes from offload_host, which must answer with one; an error there is its
        # owner's to fix, as a limits file admission cannot read refuses every request on that host.
        with patch.object(mq.remote, "ask", return_value=idle) as ask:
            self.assertEqual(mq.remote.capacity_there("fake-mac"), idle)
            ask.assert_called_once_with("fake-mac", {"capacity": True}, timeout=mq.remote.CENSUS_TIMEOUT, unsent=True)
        for answer in [{"load": 1.0}, ["no"], None, {**idle, "busy": "none"}, {**idle, "busyLimit": None}]:
            with self.subTest(answer=answer), patch.object(mq.remote, "ask", return_value=answer):
                with self.assertRaisesRegex(mq.remote.Unavailable, "fake-mac did not report its capacity"):
                    mq.remote.capacity_there("fake-mac")
        with patch.object(mq.remote, "ask", return_value={"error": "Invalid resource limits: x is not JSON"}):
            with self.assertRaisesRegex(mq.remote.Misconfigured, "fake-mac could not read its admission limits: Invalid "
                                                                  "resource limits: x is not JSON"):
                mq.remote.capacity_there("fake-mac")

    def test_the_farm_macs_busy_share_and_limit_are_what_a_gate_records(self):
        for answer, expected in (({"load": 2.0, "cpuBusy": 82.5, "busyLimit": 75, "memory": 1}, (82.5, 75.0)),
                                 ({"load": 2.0, "cpuBusy": None, "busyLimit": 60.0}, (None, 60.0)),
                                 ({"load": 2.0, "cpuBusy": True, "busyLimit": 75.0}, (None, 75.0))):
            with self.subTest(answer=answer), patch.object(mq.remote, "ask", return_value=answer):
                self.assertEqual(mq.remote.busy_there("fake-mac"), expected)
        with patch.object(mq.remote, "ask", return_value={"load": 1.0}):
            with self.assertRaisesRegex(mq.remote.Unavailable, "fake-mac did not report its CPU busy share"):
                mq.remote.busy_there("fake-mac")

    def test_a_gates_busy_reading_is_of_the_mac_it_ran_on_and_none_when_unreadable(self):
        with patch.object(mq.remote, "busy_there", return_value=(90.0, 75.0)) as there:
            self.assertEqual(mq.busy_of("fake-mac"), (90.0, 75.0, "fake-mac"))
            there.assert_called_once_with("fake-mac")
        with patch.object(mq.remote, "busy_there", return_value=(None, 75.0)):
            self.assertIsNone(mq.busy_of("fake-mac"))
        with patch.object(mq.remote, "busy_there", side_effect=mq.remote.Unavailable("gone")):
            self.assertIsNone(mq.busy_of("fake-mac"))
        with patch.object(mq.resources, "cpu_busy", return_value=(40.0, 15.0)) as here, \
                patch.object(mq.resources, "busy_limit", return_value=70.0):
            self.assertEqual(mq.busy_of(None), (40.0, 70.0, "this Mac"))
            self.assertTrue(here.call_args.kwargs["wait"])
        with patch.object(mq.resources, "busy_limit", side_effect=ValueError("bad limits")):
            self.assertIsNone(mq.busy_of(None))

    def test_a_farm_mac_without_a_reading_is_unavailable(self):
        for answer in [{"error": "HEAVY_BUSY_LIMIT is no number: x"}, {"load": 1.0}, {"load": 1.0, "limit": 7.5}, ["no"], None]:
            with self.subTest(answer=answer), patch.object(mq.remote, "ask", return_value=answer):
                with self.assertRaisesRegex(mq.remote.Unavailable, "fake-mac did not report its CPU busy share"):
                    mq.remote.pressure_there("fake-mac")

    def test_the_reading_there_uses_admissions_limit(self):
        from queuekeeper import offload_host, resources
        with patch.dict(os.environ, {"HEAVY_BUSY_LIMIT": "50"}), patch.object(offload_host, "cpu_busy", return_value=30.0):
            read = offload_host.pressure()
            self.assertEqual((read["busyLimit"], read["cpuBusy"]), (resources.busy_limit(), 30.0))
        with patch.dict(os.environ), patch.object(offload_host, "cpu_busy", return_value=30.0):
            os.environ.pop("HEAVY_BUSY_LIMIT", None)
            self.assertEqual(offload_host.pressure()["busyLimit"], resources.busy_limit())
        self.assertIsInstance(read["load"], float)
        with patch.dict(os.environ, {"HEAVY_BUSY_LIMIT": "x"}):
            self.assertIn("error", offload_host.pressure())
        # Answered as a request, not taken for a plan to run.
        done = subprocess.run([sys.executable, str(ROOT / "src/python/queuekeeper/offload_host.py"),
                               json.dumps({"pressure": True})], capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(json.loads(done.stdout.splitlines()[-1])),
                         {"load", "cpuBusy", "busyLimit", "memory", "hardware", "limitsFrom", "limitsFile"})

    def test_only_a_dispatch_that_ran_there_since_the_lane_began_names_its_mac(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        runs = root / ".build/queuekeeper/remote/.dispatches/gate"
        def dispatch(name, receipt):
            (runs / name).mkdir(parents=True)
            if receipt is not None: (runs / name / "source.json").write_text(json.dumps(receipt))
        since = 1_800_000_000.5  # 2027-01-15T08:00:00.5Z
        self.assertIsNone(mq.remote.dispatched(root, "gate", since))
        dispatch("20270115T075959Z-1", {"host": "earlier"})
        self.assertIsNone(mq.remote.dispatched(root, "gate", since))
        # Named for the second it started, which holds since.
        dispatch("20270115T080000Z-2", {"host": "fake-mac"})
        self.assertEqual(mq.remote.dispatched(root, "gate", since), "fake-mac")
        # A later dispatch that only prepared ran nothing there; the one before it did.
        dispatch("20270115T080100Z-3", {"host": "other", "stage": "preparation"})
        self.assertEqual(mq.remote.dispatched(root, "gate", since), "fake-mac")
        # One lost, with no receipt, ran on the configured other Mac.
        dispatch("20270115T080200Z-4", None)
        with farm_fixture.only("configured-mac"):
            self.assertEqual(mq.remote.dispatched(root, "gate", since), "configured-mac")
        with farm_fixture.only():
            self.assertIsNone(mq.remote.dispatched(root, "gate", since))
        self.assertIsNone(mq.remote.dispatched(root, "other-lane", since))


if __name__ == "__main__":
    unittest.main()
