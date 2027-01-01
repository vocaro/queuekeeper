"""The merge queue against real Git repositories: queue status, rounds, waiting on entries and gate evidence."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import types
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, cli, merge_queue as mq
import host_isolation

from test_support.queue import Fixture, run
from test_support.queue_parts import BOTH_HERE

shard_by = "class"


class IdleStatus(Fixture):
    """`qk queue status --idle` exits 0 only when no worker runs and no entry is queued, testing or passed, and BUSY
    otherwise, with the lines status prints anyway, so that a script can ask whether ending the worker would end a
    gate (vocaro/queuekeeper#21)."""

    def said(self, *words):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(["--project", str(self.repo), "queue", "status", *words])
        return code, out.getvalue()

    def asked(self):
        """--idle's exit status, after checking that its lines are status's own and that --json says the same. The
        three reads see one clock, since a second that passes between them, as on a loaded Mac, changes the times
        status prints, such as how long the worker has waited (vocaro/queuekeeper#305)."""
        with patch.object(mq.time, "time", return_value=time.time()):
            code, said = self.said("--idle")
            plain, shown = self.said()
            self.assertEqual((plain, said), (0, shown))
            answer, printed = self.said("--idle", "--json")
        self.assertEqual(answer, code)
        self.assertEqual(json.loads(printed)["idle"], code == 0)
        return code

    @contextlib.contextmanager
    def live_worker(self):
        """A live process that holds the worker's lock, as a worker between rounds does, until the block ends and it
        is killed, which leaves the lock file behind."""
        lock = mq.Queue(self.repo).directory / "worker.lock"
        script = ("import fcntl, sys, time; lock = open(sys.argv[1], 'w'); fcntl.flock(lock, fcntl.LOCK_EX); "
                  "print('locked', flush=True); time.sleep(600)")
        holder = subprocess.Popen([sys.executable, "-c", script, str(lock)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            yield
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        self.assertTrue(lock.exists())

    def test_an_empty_queue_with_no_worker_is_idle(self):
        self.assertEqual(self.asked(), 0)
        self.assertEqual(self.said("--idle")[1].splitlines()[0], "worker: none")

    def test_an_entry_queued_testing_or_passed_is_not_idle(self):
        self.commit("a.txt", "one")
        identifier, = self.add("one")
        queue = mq.Queue(self.repo)
        self.assertEqual(self.asked(), mq.resources.BUSY)
        queue.mark([self.state(identifier)], mq.TESTING)
        self.assertEqual(self.state(identifier)["state"], mq.TESTING)
        self.assertEqual(self.asked(), mq.resources.BUSY)
        queue.save({**self.state(identifier), "state": mq.PASSED, "passed": {"head": "a" * 40, "base": "b" * 40}})
        self.assertEqual(self.asked(), mq.resources.BUSY)
        queue.save({**self.state(identifier), "state": mq.LANDED, "settled": time.time()})
        self.assertEqual(self.asked(), 0)

    def test_a_live_worker_with_nothing_waiting_is_not_idle_and_a_dead_ones_lock_is_none(self):
        with self.live_worker():
            self.assertEqual(self.asked(), mq.resources.BUSY)
            self.assertEqual(self.said("--idle")[1].splitlines()[0], "worker: running")
        self.assertEqual(self.asked(), 0)

    def test_a_held_queue_is_idle_only_with_nothing_waiting(self):
        with patch("builtins.print"): mq.Queue(self.repo).hold("for a session: a test holds it")
        self.assertEqual(self.asked(), 0)
        self.commit("a.txt", "one")
        self.add("one")
        self.assertEqual(self.asked(), mq.resources.BUSY)
        self.assertIn("held for a session: a test holds it", self.said("--idle")[1])

    def test_a_worker_that_only_waits_to_move_the_shared_checkout_is_idle_and_status_says_so(self):
        """vocaro/queuekeeper#285: a worker that has settled every entry and only waits for the shared checkout to
        follow origin/main (Worker.catch_up) blocks no maintenance, though another project's run can hold it for
        hours, so --idle exits 0 and status says that this waiting does not block maintenance."""
        queue, now = mq.Queue(self.repo), time.time()
        with self.live_worker():
            queue.note(lambda state: state.update(
                waiting="the shared checkout to follow origin/main once nothing runs from it",
                waitingSince=now - 60, catchingUp=True,
                holders=[{"pid": 26815, "what": "the queue worker for example-project", "since": now - 120}]))
            self.assertEqual(self.asked(), 0)
            # Read at the moment the account says it was written, so that the holder has run exactly 2m00s however
            # slowly the reads before came (vocaro/queuekeeper#305).
            with patch.object(mq.time, "time", return_value=now): lines = self.said("--idle")[1].splitlines()
            self.assertEqual(lines[0], "worker: running")
            self.assertIn("    held by the queue worker for example-project, PID 26815, running 2m00s", lines)
            self.assertIn(f"    {mq.CATCHING_UP_WORDS}", lines)
            # The negative controls: an entry that arrives meanwhile is not idle, whatever the account says...
            self.commit("a.txt", "one")
            identifier, = self.add("one")
            self.assertEqual(self.asked(), mq.resources.BUSY)
            queue.save({**self.state(identifier), "state": mq.LANDED, "settled": time.time()})
            self.assertEqual(self.asked(), 0)
            # ...and a live worker whose account says no such wait, as when catch_up has ended, is not idle either.
            queue.note(lambda state: state.update(waiting=None, waitingSince=None, holders=None, catchingUp=None))
            self.assertEqual(self.asked(), mq.resources.BUSY)
            self.assertNotIn(mq.CATCHING_UP_WORDS, self.said()[1])


class ReadOnlyStateStatus(Fixture):
    """`qk queue status` reads what it can where the queue's folder is not writable, as in a sandboxed session that
    may write its own worktree and not the shared Git directory, and prints nothing but its JSON with --json
    (vocaro/queuekeeper#541)."""

    def setUp(self):
        super().setUp()
        if os.geteuid() == 0: self.skipTest("root writes to a folder whatever its mode")

    def locked(self, path):
        """path and, below it, every folder made read-only until the test ends, each then given back its own mode."""
        folders = [path, *(item for item in path.rglob("*") if item.is_dir())]
        modes = {folder: folder.stat().st_mode for folder in folders}
        for folder in folders: folder.chmod(0o555)
        self.addCleanup(lambda: [folder.chmod(mode) for folder, mode in modes.items()])

    def asked(self, *words):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as said:
            code = cli.main(["--project", str(self.repo), "queue", "status", *words])
        return code, out.getvalue(), said.getvalue()

    def test_a_queue_folder_that_cannot_be_written_still_answers_status_and_json(self):
        queue = mq.Queue(self.repo)
        self.locked(queue.directory)
        self.assertFalse(queue.working())
        code, said, errors = self.asked("--json")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual((json.loads(said)["worker"], json.loads(said)["waiting"]), (False, []))
        self.assertEqual(self.asked()[0], 0)
        self.assertEqual(self.asked("--idle")[0], 0)

    def test_a_queue_folder_that_does_not_exist_and_cannot_be_made_is_an_empty_queue(self):
        folder = mq.Queue(self.repo).directory
        shutil.rmtree(folder)
        common = folder.parent
        self.locked(common)
        code, said, errors = self.asked("--json")
        self.assertEqual((code, errors, json.loads(said)["idle"]), (0, "", True))
        self.assertFalse(folder.exists())

    def test_a_worker_is_seen_through_a_lock_this_process_cannot_write(self):
        lock = mq.Queue(self.repo).directory / "worker.lock"
        script = ("import fcntl, sys, time; lock = open(sys.argv[1], 'w'); fcntl.flock(lock, fcntl.LOCK_EX); "
                  "print('locked', flush=True); time.sleep(600)")
        holder = subprocess.Popen([sys.executable, "-c", script, str(lock)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        lock.chmod(0o444)
        self.locked(lock.parent)
        self.assertTrue(json.loads(self.asked("--json")[1])["worker"])


class ClosedQueue(Fixture):
    """`qk queue close --why TEXT` closes the queue to new entries: `qk land` and `qk queue add` refuse each with the
    reason and who closed it, the worker finishes what the queue has, status shows the closure, and `qk queue reopen`
    takes entries again, so that maintenance that needs an empty queue can close it, wait for `--idle` and reopen it
    with no entry arriving in between (vocaro/queuekeeper#32)."""
    WHY, BY = "the launcher is being retired", "the maintenance session"

    def command(self, *words):
        """(exit status, standard output, standard error) of `qk queue WORDS` or `qk land WORDS`, starting no worker."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(mq.Queue, "start"), \
                patch.object(cli.plugins, "recover"), contextlib.chdir(self.repo):
            code = cli.main(["--project", str(self.repo), *words])
        return code, out.getvalue(), err.getvalue()

    def close(self):
        code, said, _ = self.command("queue", "close", "--why", self.WHY, "--by", self.BY)
        self.assertEqual(code, 0, said)
        return said

    def kept(self):
        """The queue's entries and the refs that keep their commits."""
        return mq.Queue(self.repo).all(), run(self.repo, "git", "for-each-ref", "refs/queuekeeper/queue")

    def refused(self, branch, **options):
        """The refusal of branch by mq.add, which must queue nothing and replace nothing."""
        before = self.kept()
        with self.assertRaises(mq.Refused) as caught, patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, branch, **options)
        self.assertEqual(self.kept(), before)
        return caught.exception

    def amended(self, branch):
        """One more commit on branch, which `qk land` of it would replace its queued entry with."""
        run(self.repo, "git", "checkout", "-q", branch)
        (self.repo / "more.txt").write_text("x")
        run(self.repo, "git", "add", "more.txt")
        run(self.repo, "git", "commit", "-qm", "Add more.txt")

    def test_farm_pause_preserves_waiting_entries_and_the_worker_picks_them_up_on_resume(self):
        self.commit("a.txt", "one")
        self.commit("b.txt", "two")
        identifiers = self.add("one", "two")
        self.commit("c.txt", "three")
        with patch.object(mq.offload_host, "hardware_id", return_value="HERE"):
            def change(reason):
                mq.offload_host.change_farm_pause("HERE", "HERE", reason)

            with patch.object(mq, "check", side_effect=lambda *_: change("network")):
                self.assertIn("farm paused", str(self.refused("three")))
            self.assertIn("network", str(self.refused("three", front=True)))
            self.assertIn("farm paused", self.command("queue", "status")[1])
            self.assertEqual([item["id"] for item in mq.Queue(self.repo).waiting()], list(identifiers))
            with patch.object(mq.processes, "stoppable_sleep", side_effect=lambda *_: change(None)) as sleep, \
                    patch("builtins.print"):
                self.assertEqual(self.work(), 0)
            sleep.assert_called()
        self.assertEqual([self.state(i)["state"] for i in identifiers], ["landed", "landed"])

    def test_a_closed_queue_refuses_a_new_entry_with_the_reason_and_who_closed_it(self):
        tip = self.commit("a.txt", "one")
        said = self.close()
        self.assertIn(f"closed to new entries by {self.BY} since ", said)
        self.assertIn(self.WHY, said)
        self.assertIn("0 waiting", said)
        error = self.refused("one")
        self.assertRegex(str(error), rf"^{tip[:12]} is not queued: the queue is closed to new entries by {self.BY} "
                         rf"since \d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d \(\d+s ago\): {self.WHY}\. Entries already in it "
                         r"finish, and it reopens by itself at \S+ \S+, in (59m\d\ds|1h00m), unless its closer renews it with "
                         r"`qk queue close --extend`\.")
        self.assertIn("`qk queue reopen` once done; if that session is gone, any session may", str(error))
        self.assertIn("once `qk queue closed` exits 1", str(error))
        self.assertEqual(error.waits_for, [])
        self.assertEqual((error.closed["why"], error.closed["by"]), (self.WHY, self.BY))
        for words in (("land", "one"), ("land", "one", "--wait", "--limit", "0"), ("queue", "add", "one")):
            with self.subTest(words=words):
                code, out, err = self.command(*words)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(f"queuekeeper: {tip[:12]} is not queued: the queue is closed to new entries by {self.BY}", err)
                self.assertIn(self.WHY, err)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_front_no_gate_and_a_replacement_are_refused_and_the_earlier_entry_stays(self):
        self.commit("a.txt", "one")
        identifier, = self.add("one")
        self.close()
        self.commit("fix.txt", "fix")
        for options in ({"front": True}, {"no_gate": True, "why": "an emergency"},
                        {"front": True, "no_gate": True, "why": "an emergency"}):
            with self.subTest(options=options):
                self.assertIn("closed to new entries", str(self.refused("fix", **options)))
        # The branch's newer commits would replace its entry, which stays queued with the commits it had.
        earlier = self.state(identifier)["tip"]
        self.amended("one")
        self.assertIn("closed to new entries", str(self.refused("one")))
        self.assertEqual((self.state(identifier)["state"], self.state(identifier)["tip"]), (mq.QUEUED, earlier))

    def test_a_commit_the_queue_already_holds_is_followed_and_its_options_still_move_it(self):
        self.commit("a.txt", "one")
        identifier, = self.add("one")
        self.close()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(mq.add(self.repo, "one"), identifier)
            self.assertEqual(mq.add(self.repo, "one", front=True, why="it unblocks the queue"), identifier)
        self.assertIn(f"{identifier} already holds", said.getvalue())
        self.assertTrue(self.state(identifier)["front"])
        self.assertEqual(len(mq.Queue(self.repo).all()), 1)

    def test_the_worker_finishes_every_entry_a_closed_queue_has_whatever_its_round(self):
        """A batch that fails and bisects, its halves, an entry alone and a --front entry all reach a verdict."""
        for name in ("a", "b", "bad", "d", "first"): self.commit(name, name)
        ids = self.add("a", "b", "bad", "d")
        with patch.object(mq.Queue, "start"), patch("builtins.print"):
            front = mq.add(self.repo, "first", front=True, why="it goes first")
        self.close()
        self.assertEqual(self.command("queue", "status", "--idle")[0], mq.resources.BUSY)
        with patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in (*ids, front)],
                         ["landed", "landed", "failed", "landed", "landed"])
        self.assertEqual(self.main_files() & {"a", "b", "bad", "d", "first"}, {"a", "b", "d", "first"})
        # Still closed once drained: idle now, and nothing can arrive before the maintenance reopens it.
        self.assertTrue(mq.Queue(self.repo).closed())
        self.assertEqual(self.command("queue", "status", "--idle")[0], 0)
        self.commit("late", "late")
        self.assertIn("closed to new entries", str(self.refused("late")))

    def test_status_shows_the_closure_in_words_and_as_json_apart_from_a_hold(self):
        self.assertNotIn("closed", self.command("queue", "status")[1])
        self.assertIsNone(json.loads(self.command("queue", "status", "--json")[1])["closed"])
        self.close()
        code, said, _ = self.command("queue", "status")
        lines = said.splitlines()
        self.assertEqual((code, lines[0]), (0, "worker: none"))
        self.assertRegex(lines[1], rf"^closed to new entries by {self.BY} since \S+ \S+ \(\d+s ago\): {self.WHY}; entries "
                         r"already in it finish, it reopens by itself at \S+ \S+, in (59m\d\ds|1h00m), unless its closer renews "
                         r"it with `qk queue close --extend`, and `qk queue reopen` takes new ones sooner$")
        state = json.loads(self.command("queue", "status", "--json")[1])
        self.assertEqual((state["closed"]["why"], state["closed"]["by"]), (self.WHY, self.BY))
        self.assertAlmostEqual(state["closed"]["at"], time.time(), delta=600)
        self.assertEqual((state["held"], state["recovery"], state["idle"]), (None, None, True))
        self.assertEqual(state["closed"], mq.snapshot(self.repo)["closed"])
        # A hold beside it is the worker line's, as before, and resuming it leaves the queue closed.
        with patch("builtins.print"): mq.Queue(self.repo).hold("for a session: a test holds it")
        lines = self.command("queue", "status")[1].splitlines()
        self.assertEqual(lines[0], "worker: none; held for a session: a test holds it")
        self.assertTrue(lines[1].startswith("closed to new entries by "))
        self.assertEqual(self.command("queue", "resume")[0], 0)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertTrue(mq.Queue(self.repo).closed())

    def test_reopening_is_one_command_that_takes_entries_again_and_clears_no_hold(self):
        self.commit("a.txt", "one")
        self.close()
        with patch("builtins.print"): mq.Queue(self.repo).hold("for a session: a test holds it")
        self.refused("one")
        code, said, _ = self.command("queue", "reopen")
        self.assertEqual(code, 0)
        self.assertIn(f"reopened: the queue was closed to new entries by {self.BY}", said)
        self.assertIsNone(mq.Queue(self.repo).closed())
        self.assertFalse(mq.Queue(self.repo).closed_file.exists())
        self.assertEqual(mq.Queue(self.repo).held(), "for a session: a test holds it")
        self.assertNotIn("closed to new entries", self.command("queue", "status")[1])
        identifier, = self.add("one")
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)
        self.assertEqual(self.command("queue", "reopen")[:2], (0, "the queue was not closed\n"))

    def test_idle_reads_a_closed_queue_as_any_other(self):
        self.close()
        self.assertEqual(self.command("queue", "status", "--idle")[0], 0)
        self.command("queue", "reopen")
        self.commit("a.txt", "one")
        identifier, = self.add("one")
        self.close()
        code, said, _ = self.command("queue", "status", "--idle")
        self.assertEqual(code, mq.resources.BUSY)
        self.assertIn("closed to new entries", said)
        state = json.loads(self.command("queue", "status", "--idle", "--json")[1])
        self.assertEqual((state["idle"], state["closed"]["by"]), (False, self.BY))
        mq.Queue(self.repo).save({**self.state(identifier), "state": mq.LANDED, "settled": time.time()})
        self.assertEqual(self.command("queue", "status", "--idle")[0], 0)

    def test_a_second_close_changes_nothing_and_names_the_first(self):
        self.close()
        first = mq.Queue(self.repo).closed()
        code, out, err = self.command("queue", "close", "--why", "another reason", "--by", "another session")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"already closed to new entries by {self.BY}", err)
        self.assertEqual(mq.Queue(self.repo).closed(), first)

    def test_close_needs_a_reason_and_names_the_session_that_ran_it(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as usage:
            cli.main(["--project", str(self.repo), "queue", "close"])
        self.assertEqual(usage.exception.code, 2)
        self.assertEqual(self.command("queue", "close", "--why", "  ")[0], 2)
        self.assertIsNone(mq.Queue(self.repo).closed())
        origin = {"repository": "fixture", "branch": "work", "session": "abc", "mac": "desk"}
        with patch.object(mq.resources, "work_origin", return_value=origin):
            self.assertEqual(self.command("queue", "close", "--why", "a move\nof state")[0], 0)
        closure = mq.Queue(self.repo).closed()
        self.assertEqual((closure["by"], closure["why"]),
                         ("repository fixture, branch work, session abc, mac desk", "a move of state"))

    def test_a_queue_closed_while_an_entry_is_checked_saves_nothing(self):
        """The closure is read again under the lock that saves the entry, which close takes, so that an entry is either
        saved before close returns or refused."""
        self.commit("a.txt", "one")
        queue = mq.Queue(self.repo)
        with patch.object(mq, "check", side_effect=lambda *_: queue.close(self.WHY, self.BY)):
            error = self.refused("one")
        self.assertEqual(error.closed["by"], self.BY)
        queue.reopen()
        # A closure that arrives during a replacement's check leaves the earlier entry in place.
        earlier, = self.add("one")
        self.amended("one")
        with patch.object(mq, "check", side_effect=lambda *_: queue.close(self.WHY, self.BY)):
            error = self.refused("one")
        self.assertEqual(error.closed["by"], self.BY)
        self.assertEqual(self.state(earlier)["state"], mq.QUEUED)

    def test_a_closure_that_cannot_be_read_still_closes_the_queue(self):
        self.commit("a.txt", "one")
        queue = mq.Queue(self.repo)
        queue.closed_file.write_text("{")
        self.assertIn("cannot be read", str(self.refused("one")))
        self.assertIn("closed to new entries by an unknown session", self.command("queue", "status")[1])
        self.assertEqual(self.command("queue", "reopen")[0], 0)
        self.assertIsNone(queue.closed())

    def test_closing_and_reopening_are_journaled(self):
        self.close()
        self.command("queue", "close", "--why", "again", "--by", "another")
        self.command("queue", "reopen")
        self.command("queue", "reopen")
        told = mq.events.read(mq.Queue(self.repo).directory, kinds=["queue."])
        self.assertEqual([(event["kind"], event["why"], event["by"]) for event in told],
                         [("queue.closed", self.WHY, self.BY), ("queue.reopened", self.WHY, self.BY)])
        self.assertTrue(mq.events.words(told[0]).endswith(f"closed to new entries by {self.BY}: {self.WHY}"))

    def lapsed(self, before=1):
        """Move the closure's deadline before seconds ago, as if that much time had passed."""
        queue = mq.Queue(self.repo)
        queue.write_closure({**queue.closure(), "until": time.time() - before})

    def test_a_closure_lapses_by_itself_at_its_deadline_and_the_queue_takes_entries_again(self):
        """vocaro/queuekeeper#286: a closer that is gone cannot refuse every landing forever."""
        self.commit("a.txt", "one")
        self.close()
        closure = mq.Queue(self.repo).closed()
        self.assertAlmostEqual(closure["until"] - closure["at"], mq.CLOSE_SECONDS, delta=1)
        # The negative control: before its deadline the closure refuses, whatever time has passed since it was made.
        mq.Queue(self.repo).write_closure({**closure, "at": time.time() - 3 * mq.CLOSE_SECONDS})
        self.assertIn("closed to new entries", str(self.refused("one")))
        self.assertEqual(self.command("queue", "closed")[0], 0)
        self.lapsed()
        self.assertIsNone(mq.Queue(self.repo).closed())
        self.assertNotIn("closed to new entries", self.command("queue", "status")[1])
        identifier, = self.add("one")
        self.assertEqual(self.state(identifier)["state"], mq.QUEUED)
        # Tidied away and journaled once, as having lapsed rather than been reopened.
        self.assertFalse(mq.Queue(self.repo).closed_file.exists())
        told = mq.events.read(mq.Queue(self.repo).directory, kinds=["queue."])
        self.assertEqual([(event["kind"], event["by"]) for event in told], [("queue.closed", self.BY), ("queue.lapsed", self.BY)])
        self.assertIn(f"reopened by itself: the closure by {self.BY} lapsed: {self.WHY}", mq.events.words(told[1]))
        # A lapsed closure is no closure: a new close takes its place, and reopen says it had lapsed.
        self.close()
        self.lapsed()
        self.assertEqual(self.command("queue", "close", "--why", "again", "--by", "another")[0], 0)
        self.assertEqual(mq.Queue(self.repo).closed()["by"], "another")
        self.lapsed()
        code, said, _ = self.command("queue", "reopen")
        self.assertEqual(code, 0)
        self.assertIn("the queue was not closed: its closure by another lapsed at ", said)

    def test_for_sets_the_deadline_within_a_day_and_refuses_anything_else(self):
        cases = {"90": 90, "45s": 45, "30m": 1800, "2h": 7200, "1h30m": 5400, "24h": 86400}
        for words, seconds in cases.items():
            with self.subTest(words=words):
                self.assertEqual(self.command("queue", "close", "--why", self.WHY, "--for", words)[0], 0)
                closure = mq.Queue(self.repo).closed()
                self.assertAlmostEqual(closure["until"] - closure["at"], seconds, delta=1)
                self.command("queue", "reopen")
        for words in ("0", "0m", "25h", "86401", "soon", "1d", ""):
            with self.subTest(words=words):
                code, _, err = self.command("queue", "close", "--why", self.WHY, "--for", words)
                self.assertEqual(code, 2)
                self.assertIn("--for takes", err)
                self.assertIsNone(mq.Queue(self.repo).closed())

    def test_its_closer_renews_it_with_extend_and_nothing_else_does(self):
        self.assertEqual(self.command("queue", "close", "--why", self.WHY, "--by", self.BY, "--for", "10m")[0], 0)
        first = mq.Queue(self.repo).closed()
        code, said, _ = self.command("queue", "close", "--extend", "--for", "2h")
        self.assertEqual(code, 0)
        self.assertIn("It reopens by itself at ", said)
        renewed = mq.Queue(self.repo).closed()
        self.assertEqual({key: renewed[key] for key in ("why", "by", "at")}, {key: first[key] for key in ("why", "by", "at")})
        self.assertAlmostEqual(renewed["until"], time.time() + 7200, delta=60)
        # Without --for, an hour from now.
        self.assertEqual(self.command("queue", "close", "--extend")[0], 0)
        self.assertAlmostEqual(mq.Queue(self.repo).closed()["until"], time.time() + mq.CLOSE_SECONDS, delta=60)
        told = mq.events.read(mq.Queue(self.repo).directory, kinds=["queue.renewed"])
        self.assertEqual(len(told), 2)
        # A second close is not a renewal, and leaves the deadline as it was.
        before = mq.Queue(self.repo).closed()["until"]
        self.assertEqual(self.command("queue", "close", "--why", "x", "--for", "24h")[0], 1)
        self.assertEqual(mq.Queue(self.repo).closed()["until"], before)
        # There is nothing to renew once the queue is open, by reopen or by lapsing.
        self.lapsed()
        code, _, err = self.command("queue", "close", "--extend")
        self.assertEqual(code, 1)
        self.assertIn("the queue is not closed", err)
        self.assertIsNone(mq.Queue(self.repo).closed())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as usage:
            cli.main(["--project", str(self.repo), "queue", "close", "--extend", "--why", self.WHY])
        self.assertEqual(usage.exception.code, 2)

    def test_closed_answers_whether_the_queue_is_closed_and_for_how_long(self):
        code, said, _ = self.command("queue", "closed")
        self.assertEqual((code, said), (1, "open: the queue takes new entries\n"))
        state = json.loads(self.command("queue", "closed", "--json")[1])
        self.assertEqual(state, {"schemaVersion": 1, "closed": False, "closure": None, "closedSeconds": None,
                                 "reopensInSeconds": None})
        self.close()
        queue = mq.Queue(self.repo)
        queue.write_closure({**queue.closed(), "at": time.time() - 600})
        code, said, _ = self.command("queue", "closed")
        self.assertEqual(code, 0)
        self.assertRegex(said, rf"^closed to new entries by {self.BY} since \S+ \S+ \(10m0\ds ago\): {self.WHY}; it "
                         r"reopens by itself at \S+ \S+, in (59m\d\ds|1h00m), unless its closer renews it with "
                         r"`qk queue close --extend`\n$")
        code, out, _ = self.command("queue", "closed", "--json")
        state = json.loads(out)
        self.assertEqual((code, state["closed"], state["closure"]["by"]), (0, True, self.BY))
        self.assertAlmostEqual(state["closedSeconds"], 600, delta=60)
        self.assertAlmostEqual(state["reopensInSeconds"], mq.CLOSE_SECONDS, delta=60)
        self.lapsed()
        self.assertEqual(self.command("queue", "closed")[0], 1)

    def test_a_closure_from_before_deadlines_or_unreadable_lapses_an_hour_after_it_was_made(self):
        queue = mq.Queue(self.repo)
        now = time.time()
        for made, closed in ((now - 60, True), (now - mq.CLOSE_SECONDS - 60, False)):
            with self.subTest(made=made):
                queue.closed_file.write_text(json.dumps({"schemaVersion": 1, "why": self.WHY, "by": self.BY, "at": made}))
                self.assertEqual(bool(queue.closed()), closed)
                self.assertEqual(queue.closure()["until"], made + mq.CLOSE_SECONDS)
        queue.closed_file.write_text("{")
        self.assertIn("cannot be read", queue.closed()["why"])
        os.utime(queue.closed_file, (now - mq.CLOSE_SECONDS - 60,) * 2)
        self.assertIsNone(queue.closed())
        self.assertEqual(self.command("queue", "closed")[0], 1)
        self.assertFalse(queue.closed_file.exists())

    def test_doctor_names_a_closure_and_a_closer_whose_worktree_is_gone(self):
        self.assertNotIn("closed", [finding["signal"] for finding in mq.diagnose(self.repo)[0]])
        gone = self.repo.parent / "a-worktree-since-removed"
        with patch.object(mq.resources, "work_origin", return_value={"worktree": str(gone), "branch": "work"}):
            self.assertEqual(self.command("queue", "close", "--why", self.WHY)[0], 0)
        self.assertEqual(mq.Queue(self.repo).closed()["worktree"], str(gone))
        finding, = [finding for finding in mq.diagnose(self.repo)[0] if finding["signal"] == "closed"]
        self.assertIn(f"{self.WHY}, and refuses every new entry; it reopens by itself at ", finding["diagnosis"])
        self.assertIn(f"the worktree it was closed from, {gone}, is gone", finding["diagnosis"])
        self.assertIn("any session runs `qk queue reopen`", finding["remedy"])
        # A closer whose worktree is still there is not said to be gone.
        self.command("queue", "reopen")
        with patch.object(mq.resources, "work_origin", return_value={"worktree": str(self.repo)}):
            self.command("queue", "close", "--why", self.WHY)
        finding, = [finding for finding in mq.diagnose(self.repo)[0] if finding["signal"] == "closed"]
        self.assertNotIn("is gone", finding["diagnosis"])


class RoundAccount(Fixture):
    """The worker's account of its round in queuekeeper-queue (ROUND_FILE), which `qk queue status` shows so that nobody has
    to read worker.log to learn why entries wait: a bisect's halves, each gate's lane, Mac and time, and what it waits
    for."""
    UNREACHABLE = ("queuekeeper: gate waits for this Mac, and asks another Mac again within 60s, after 2 offers in a row "
                   "could not reach it: worker cannot be reached: ssh: connect to host worker port 22: No route to host")
    WHOLE_HOST = ("heavy: waiting (0s): it waits behind a whole-host lane holding the host: ExampleProject gate")

    def setUp(self):
        super().setUp()
        for name, value in (("apart", BOTH_HERE), ("BESIDE_POLL", 0.02), ("offerable", lambda config, lanes: None)):
            patcher = patch.object(mq, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def shown(self, as_json=False, working=True):
        with patch.object(mq.Queue, "working", return_value=working), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            mq.status(self.repo, as_json=as_json)
        return json.loads(out.getvalue()) if as_json else out.getvalue()

    def watch(self, began=None, **options):
        """A GateWatch of a gate lane, and the path of the lane's wait record."""
        queue = mq.Queue(self.repo)
        worker = mq.Worker(queue)
        worker.gating = ["e1"]
        log = queue.logs / "round-gate.log"
        log.write_text("")
        with patch.object(mq.Worker, "head", return_value="a" * 40):
            watch = mq.GateWatch(worker, "gate", time.time() - 90 if began is None else began, log, **options)
        self.addCleanup(watch.stopped.set)
        record = mq.lane_wait.path_of(worker.checkout, "gate")
        patcher = patch.dict(os.environ, {mq.lane_wait.VARIABLE: str(record)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return queue, watch

    def test_late_gate_watch_cannot_attach_a_previous_dispatch_to_a_retry(self):
        request = mq.isolation.addition("clean-vm:reader-ui")
        queue, first = self.watch(environment=request, dispatch="a" * 32)
        pending = {"dispatch": first.dispatch, "parentId": "parent", "physicalHost": "studio", "source": "private"}
        receipt = self.repo / "selection.json"
        receipt.write_text(json.dumps(pending))
        with patch.object(mq.isolation_receipts, "path_of", return_value=receipt):
            gate = self.gate_after_look(queue, first)
            self.assertEqual(gate["environmentParent"], "parent")
            self.assertNotIn("source", gate)
            self.watch(environment=request, dispatch="b" * 32)
            gate = self.gate_after_look(queue, first)
            self.assertNotIn("environmentParent", gate)
            self.assertEqual(gate["environmentDispatch"], "b" * 32)

    def gate_after_look(self, queue, watch):
        with patch.object(mq.remote, "dispatched", return_value=None): watch.look()
        return queue.round_state()["gates"]["batch"]

    def test_a_gate_that_ran_through_its_macs_sleep_says_so_in_status_and_json_and_the_waits(self):
        """vocaro/queuekeeper#460: the two clocks read as the gate began (asleep), and again as status looks, say how long
        this Mac slept of the gate's run, in the words `qk progress` uses; a run with no sleep says nothing new."""
        now = time.time()
        for slept, said in ((0, None), (30, None), (2 * 3600 + 17 * 60, "awake: this Mac slept 2h17m of it)")):
            with self.subTest(slept=slept):
                queue = mq.Queue(self.repo)
                with patch.object(mq.remote, "asleep", return_value=1000.0):
                    queue.note(lambda state: state.update(round="r1", started=now - 10000, asleep=1000.0, entries=["e1"],
                                                          gates={"batch": {"lane": "gate", "began": now - 10000,
                                                                           "entries": ["e1"], "mac": "m", "waiting": None,
                                                                           "asleep": 1000.0}}))
                with patch.object(mq.remote, "asleep", return_value=1000.0 + slept):
                    text = self.shown()
                    state = self.shown(as_json=True)
                    gate = state["round"]["gates"]["batch"]
                    ahead = mq.ahead_of_round(queue.round_state(), at=now)
                if said:
                    self.assertIn(said, text)
                    self.assertEqual((gate["sleptSeconds"], state["round"]["sleptSeconds"]), (slept, slept))
                    self.assertRegex(ahead, r"which has run 166m40s \(29m40s awake: this Mac slept 2h17m of it\)")
                    # The wait heartbeat's "waits behind round ..., which has run" reads the round's own account.
                    with patch.object(mq.remote, "asleep", return_value=1000.0 + slept):
                        self.assertRegex(mq.ran_for(now - 10000, queue.round_state(), now),
                                         r"^166m40s \(29m40s awake: this Mac slept 2h17m of it\)$")
                else:
                    self.assertNotIn("awake", text)
                    self.assertNotIn("sleptSeconds", gate)
                    self.assertNotIn("awake", ahead)
                self.assertEqual(gate["asleep"], 1000.0)

    def test_a_gate_record_says_when_the_lanes_run_in_its_checkout_last_moved(self):
        # `qk unittest` keeps its progress in its own folder, and qk queue health reads the gate's moved from here.
        queue, watch = self.watch()
        self.assertIsNone(self.gate_after_look(queue, watch)["moved"])
        from queuekeeper import run_progress
        folder = run_progress.new_folder(watch.checkout)
        run_progress.Tracker(folder, ["qk", "unittest", "-s", "tests"]).started("test_a")
        self.assertAlmostEqual(self.gate_after_look(queue, watch)["moved"], time.time(), delta=30)

    def test_a_gate_record_says_when_its_lanes_log_last_changed(self):
        # A lane's command, such as `swift test` or a script, writes to its lane's log, not to the gate's (#185).
        queue, watch = self.watch(began=time.time() - 1800)
        from queuekeeper import run_progress
        log = watch.checkout / run_progress.LANES / "gate/lanes/swift-tests.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("Test Case passed\n")
        written = time.time() - 60
        os.utime(log, (written, written))
        self.assertAlmostEqual(self.gate_after_look(queue, watch)["moved"], written, delta=1)

    def test_a_gate_record_follows_the_lanes_wait_record(self):
        queue, watch = self.watch()
        mq.lane_wait.waiting(mq.lane_wait.UNREACHABLE, "ssh: connect to host worker port 22: No route to host",
                             probes={"failed": 2, "last": time.time() - 40})
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["lane"], gate["entries"], gate["mac"]), ("gate", ["e1"], None))
        # The verdict's count and age, read as the gate is looked at (vocaro/queuekeeper#25).
        self.assertRegex(gate["waiting"], r"^another Mac cannot be reached \(2 probes failed, the last 4\d s ago\), "
                                          r"and is asked again within a minute: ssh: connect to host worker port 22: "
                                          r"No route to host$")
        self.assertIsInstance(gate["waitingSince"], float)
        # What it waits for by kind, which qk queue doctor's pointer to `qk admissions now` reads (#342).
        self.assertEqual(gate["waitingKind"], mq.lane_wait.UNREACHABLE)
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "all 3 guaranteed slots are busy")
        self.assertEqual(self.gate_after_look(queue, watch)["waitingKind"], mq.lane_wait.ADMISSION)
        # The Mac it waits for, which qk queue doctor reads that Mac's busy share and holders by (#89).
        self.assertEqual(queue.round_state()["gates"]["batch"]["waitingOn"], "this Mac")
        mq.lane_wait.relayed(json.dumps({"kind": mq.lane_wait.ADMISSION, "reason": "all slots are busy"}), "worker")
        gate = self.gate_after_look(queue, watch)
        self.assertEqual(gate["waitingOn"], "worker")
        self.assertEqual(mq.lane_wait.host_of(gate["waitingOn"]), "worker")
        self.assertIsNone(mq.lane_wait.host_of("this Mac"))
        mq.lane_wait.running()
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["mac"], gate["waiting"], gate["waitingSince"], gate["waitingKind"]),
                         ("this Mac", None, None, None))
        # A lane that a dispatch sent to another Mac runs there.
        with patch.object(mq.remote, "dispatched", return_value="worker"): watch.look()
        self.assertEqual(queue.round_state()["gates"]["batch"]["mac"], "worker")
        # While its run goes on, its dispatch's folder has no name yet (remote.file_results): the record says where.
        mq.lane_wait.sent("worker")
        self.assertEqual(self.gate_after_look(queue, watch)["mac"], "worker")
        watch.finish()
        self.assertEqual(queue.round_state()["gates"], {})

    def test_a_wait_on_the_farm_mac_is_shown_and_names_the_mac(self):
        """The issue's first acceptance: its wait comes back as a record, and no log line says it."""
        queue, watch = self.watch()
        mq.lane_wait.sent("worker")
        mq.lane_wait.relayed(json.dumps({"kind": mq.lane_wait.ADMISSION, "reason": "all 3 guaranteed slots are busy"}),
                             "worker")
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["mac"], gate["waiting"]),
                         ("worker", "admission on worker: all 3 guaranteed "
                                                         "slots are busy"))
        said = self.shown()
        self.assertIn("gate lane on worker, running", said)
        self.assertRegex(said, r"waiting: admission on worker: all 3 guaranteed slots are busy, "
                               r"for \d+s")
        mq.lane_wait.relayed(b"null", "worker")
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["mac"], gate["waiting"]), ("worker", None))
        self.assertNotIn("waiting:", self.shown())

    def test_status_reads_the_record_and_no_printed_line(self):
        """The issue's second acceptance: what qk run prints may be reworded, or not printed at all."""
        queue, watch = self.watch()
        watch.log.write_text("\n".join((self.WHOLE_HOST, self.UNREACHABLE, "queuekeeper: trying gate on this Mac: busy",
                                        "remote: sending 0123456789ab to worker")) + "\n")
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["mac"], gate["waiting"]), (None, None))
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "it waits behind a whole-host lane holding the host: X")
        watch.log.write_text("heavy: slot 1 after 3s: fixture gate\n")  # says it was admitted, and is not read
        self.assertEqual(self.gate_after_look(queue, watch)["waiting"],
                         "admission on this Mac: it waits behind a whole-host lane holding the host: X")

    def test_a_lane_admitted_at_once_shows_no_wait(self):
        """Negative control: never having waited, nothing says it did."""
        queue, watch = self.watch()
        mq.lane_wait.running()
        gate = self.gate_after_look(queue, watch)
        self.assertEqual((gate["mac"], gate["waiting"], gate["waitingSince"], gate["stranded"]),
                         ("this Mac", None, None, False))
        self.assertNotIn("waiting:", self.shown())

    def test_a_wait_an_earlier_run_or_a_dead_process_left_is_not_shown(self):
        """A run that has moved on shows no stale wait."""
        queue, watch = self.watch(began=time.time() + 3600)  # a record written before this run's start
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "all 3 guaranteed slots are busy")
        self.assertIsNone(self.gate_after_look(queue, watch)["waiting"])
        queue, watch = self.watch()
        path = Path(os.environ[mq.lane_wait.VARIABLE])
        # Negative control: the same record, from a live process, is shown.
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "all 3 guaranteed slots are busy")
        self.assertIsNotNone(self.gate_after_look(queue, watch)["waiting"])
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        path.write_text(json.dumps({**json.loads(path.read_text()), "pid": dead.pid}))
        self.assertIsNone(self.gate_after_look(queue, watch)["waiting"])

    def test_a_lanes_record_is_no_verdict(self):
        """It holds nothing of an outcome, and a run ends by its exit whatever the record last said."""
        queue, watch = self.watch()
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, "all 3 guaranteed slots are busy")
        path = Path(os.environ[mq.lane_wait.VARIABLE])
        record = json.loads(path.read_text())
        # kindSince, when a wait of its kind began, is a time for the wait history and no outcome (#233).
        self.assertEqual(set(record), {"schemaVersion", "kind", "reason", "mac", "offer", "stranded", "pid", "since",
                                       "kindSince", "written", "admitted", "probes", "admissionGuard"})
        self.assertIs(record["admitted"], False)
        gate = self.gate_after_look(queue, watch)
        self.assertNotIn("status", gate)
        self.assertNotIn("outcome", gate)
        self.assertIn("gate lane on no Mac yet, running", self.shown())
        watch.finish()
        self.assertEqual(queue.round_state()["gates"], {})

    DEAD = ("admission on this Mac: a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=3) free, and 3 are busy; "
            "the guard entry of ExampleApp ways-in, PID 8645, is dead and requires inspection (it has no process record), "
            "and is counted as slot 1; `python3 scripts/qk admissions recover` lists it")

    def test_a_gate_held_up_by_dead_entries_past_the_threshold_is_stuck(self):
        # ExampleApp's gate waited 86 min behind three dead entries while status said only "waiting" (#315).
        at = time.time()
        late, early = at - mq.STUCK_SECONDS - 60, at - mq.STUCK_SECONDS + 60
        said = mq.stuck({"waitingSince": late, "stranded": True}, at)
        self.assertEqual(said, "stuck: the gate has waited 16m00s for admission held up by dead or uncertain guard "
                               "entries that admission has not recovered; `python3 scripts/qk admissions recover` lists "
                               "them")
        # Negative controls: before the threshold; a wait on no stranded entry; a gate with no wait recorded.
        self.assertIsNone(mq.stuck({"waitingSince": early, "stranded": True}, at))
        self.assertIsNone(mq.stuck({"waitingSince": late, "stranded": False}, at))
        self.assertIsNone(mq.stuck({"stranded": True}, at))
        self.assertIsNone(mq.stuck({"waitingSince": None, "stranded": True}, at))
        queue = mq.Queue(self.repo)
        queue.note(lambda state: state.update(round="r", entries=["e1", "e2"], gates={
            "batch": {"lane": "gate", "began": late, "entries": ["e1"], "mac": None, "waiting": self.DEAD,
                      "waitingSince": late, "stranded": True, "log": "/l/b.log"},
            "stacked": {"lane": "gate", "began": late, "entries": ["e2"], "mac": None, "waiting": self.DEAD,
                        "waitingSince": early, "stranded": True, "log": "/l/s.log"}}))
        said = self.shown()
        self.assertEqual(said.count("    stuck: the gate has waited 16m"), 1, said)
        self.assertLess(said.index("batch (e1)"), said.index("stuck:"))
        self.assertLess(said.index("stuck:"), said.index("stacked gate (e2)"))
        shown = self.shown(as_json=True)["round"]["gates"]
        self.assertTrue(shown["batch"]["stuck"].startswith("stuck: the gate has waited 16m"))
        self.assertNotIn("stuck", shown["stacked"])

    def test_the_worker_log_says_once_that_a_gate_is_stuck(self):
        queue, watch = self.watch(began=time.time() - 1)
        mq.lane_wait.waiting(mq.lane_wait.ADMISSION, self.DEAD.removeprefix("admission on this Mac: "), stranded=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            watch.look()
            began = queue.round_state()["gates"]["batch"]["waitingSince"]
            self.assertEqual(out.getvalue(), "")
            later = began + mq.STUCK_SECONDS + 1
            with patch.object(mq.time, "time", return_value=later):
                watch.look()
                watch.look()
            self.assertEqual(queue.round_state()["gates"]["batch"]["waitingSince"], began)
            self.assertEqual(out.getvalue().count("gate: stuck: the gate has waited 15m01s"), 1, out.getvalue())
            # And the journal once, for whatever tells the owner (doc/visibility.md).
            told, = mq.events.read(queue.directory, kinds=["gate.stuck"])
            self.assertEqual((told["lane"], told["role"], told["waitingSince"]), ("gate", "batch", began))
            self.assertTrue(told["why"].startswith("stuck: the gate has waited 15m01s"), told["why"])
            # Once admitted, the wait and its start clear.
            mq.lane_wait.running()
            watch.look()
        gate = queue.round_state()["gates"]["batch"]
        self.assertEqual((gate["waiting"], gate["waitingSince"]), (None, None))
        watch.finish()

    def test_status_shows_the_round_and_why_its_gates_wait(self):
        queue = mq.Queue(self.repo)
        began = time.time() - 27 * 60
        queue.note(lambda state: state.update(
            round="20261107-120000-abcdef12", entries=["e1"], bisect={"suspects": 6, "older": 1, "newer": 2},
            gates={"older half": {"lane": "gate", "began": began, "entries": ["e1"], "mac": None, "log": "/l/o.log",
                                  "waiting": "admission on this Mac: it waits behind a whole-host lane holding the "
                                             "host: ExampleProject gate"},
                   "newer half": {"lane": "gate", "began": began, "entries": ["e2", "e3"],
                                  "mac": "worker", "waiting": None, "log": "/l/n.log"},
                   "stacked": {"lane": "gate", "began": time.time() - 5, "entries": ["e4"], "mac": None,
                               "waiting": "waits for this Mac: No route to host", "log": "/l/s.log"}}))
        said = self.shown()
        self.assertIn("round 20261107-120000-abcdef12: 1 entry; bisecting 6 entries: older half 1 entry, newer half 2",
                      said)
        self.assertIn("  older half (e1): gate lane on no Mac yet, running 27m", said)
        self.assertIn("    waiting: admission on this Mac: it waits behind a whole-host lane holding the host: "
                      "ExampleProject gate", said)
        self.assertIn("  newer half (e2, e3): gate lane on worker, running 27m", said)
        self.assertIn("  stacked gate (e4): gate lane on no Mac yet, running ", said)
        self.assertIn("    waiting: waits for this Mac: No route to host", said)
        self.assertLess(said.index("older half (e1)"), said.index("newer half (e2"))
        self.assertLess(said.index("newer half (e2"), said.index("stacked gate"))
        shown = self.shown(as_json=True)
        self.assertEqual(shown["round"]["bisect"], {"suspects": 6, "older": 1, "newer": 2})
        self.assertGreaterEqual(shown["round"]["gates"]["older half"]["runningSeconds"], 27 * 60)
        self.assertEqual(shown["round"]["gates"]["stacked"]["entries"], ["e4"])
        # Negative control: what a worker that stopped wrote is no round of the queue's.
        self.assertNotIn("round ", self.shown(working=False))
        self.assertIsNone(self.shown(as_json=True, working=False)["round"])

    def test_a_bisect_records_both_halves_while_they_gate_and_nothing_once_the_worker_stops(self):
        for name in ("a", "b", "bad", "d"): self.commit(name, name)
        self.add("a", "b", "bad", "d")
        queue, seen = mq.Queue(self.repo), []
        real = mq.processes.run
        def recorded(command, **options):
            seen.append(queue.round_state())
            return real(command, **options)
        with patch.object(mq.processes, "run", recorded), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        first = seen[0]
        self.assertIsNone(first["bisect"])
        self.assertEqual(list(first["gates"]), ["batch"])
        self.assertEqual(len(first["gates"]["batch"]["entries"]), 4)
        halves = [state for state in seen if state["bisect"]]
        self.assertTrue(halves, seen)
        self.assertEqual(halves[0]["bisect"], {"suspects": 4, "older": 2, "newer": 2})
        roles = set().union(*(state["gates"] for state in halves))
        self.assertLessEqual({"older half", "newer half"}, roles)
        self.assertFalse(queue.round_file.exists())

    def test_a_wait_for_the_host_to_settle_is_recorded_and_cleared(self):
        worker = mq.Worker(mq.Queue(self.repo))
        states = []
        with self.host([("cpu", "busy: the fixture's load"), None],
                       then=lambda: states.append(worker.queue.round_state())) as (slept, said):
            self.assertIsNone(worker.settle("the lanes run"))
        self.assertIn("the host to settle before the lanes run again, since busy: the fixture's load",
                      states[0]["waiting"])
        self.assertIsNone(worker.queue.round_state()["waiting"])


class GateResultsNamed(Fixture):
    """A passing gate says where its per-test results are, in its log and `qk land --wait`'s output, and copies
    none of them there (#266): a session once searched the queue's checkout to confirm its new tests had run."""
    SUITE = "suites/ios-tests/simulator-tests"
    DETAIL = "test_new_case passed on the iPhone"

    @contextlib.contextmanager
    def farm_mac(self, *results):
        """The gate ran on fake-mac, by a dispatch's folder as qk run files it once the lane has ended, read by the
        real remote.dispatch, with the files results names sent back under its results/."""
        real = mq.remote.dispatch
        def dispatch(root, name, since):
            ran = Path(root) / ".build/queuekeeper/remote" / mq.remote.DISPATCHES / name \
                / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-1")
            ran.mkdir(parents=True, exist_ok=True)
            (ran / "source.json").write_text(json.dumps({"host": "fake-mac"}))
            (ran / "run.log").write_text("what the lane printed there\n")
            for result in results:
                (ran / "results" / result).parent.mkdir(parents=True, exist_ok=True)
                (ran / "results" / result).write_text(self.DETAIL + "\n")
            return real(root, name, since)
        # While the lane runs there is no dispatch: only the read after it ends finds one, as for a real run.
        with patch.object(mq.remote, "dispatch", side_effect=dispatch), \
                patch.object(mq.remote, "dispatched", return_value=None):
            yield

    def landed(self, context=None):
        """(the landed entry, its gate log's text, what `qk land --wait` prints for it, what the worker said)."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with context or contextlib.nullcontext(), contextlib.redirect_stdout(io.StringIO()) as worker:
            self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "landed")
        self.assertEqual(self.gates(), 1)
        logs = sorted(mq.Queue(self.repo).logs.glob("*-gate.log"))
        self.assertEqual(len(logs), 1)
        with contextlib.redirect_stdout(io.StringIO()) as waited:
            self.assertEqual(mq.wait(self.repo, identifier, 1), 0)
        return entry, logs[0].read_text(), waited.getvalue(), worker.getvalue()

    def assert_waited_ends(self, waited, entry):
        """`qk land --wait` ends with the line naming the results, the gate's log, and the landed commit, last."""
        self.assertEqual(waited.splitlines()[-3:], [entry["gate"]["results"], f"gate log: {entry['gate']['log']}",
                                                    f"landed: {entry['landedAs']}"])

    def test_a_passing_farm_mac_gate_names_its_results_and_says_they_are_on_this_mac(self):
        entry, log, waited, worker = self.landed(self.farm_mac(f"{self.SUITE}/iPhone.log", f"{self.SUITE}/iPad.log",
                                                                 "suites/mac-tests/unit.log"))
        line = entry["gate"]["results"]
        self.assertIn("gate per-test results: 3 files", line)
        self.assertIn(f"{self.SUITE}: 2", line)
        self.assertIn("suites/mac-tests: 1", line)
        self.assertIn("on this Mac, sent back by fake-mac", line)
        # The named folder is the dispatch's own, and it holds the per-simulator logs.
        folder = Path(line.split(") in ", 1)[1].split(",", 1)[0])
        self.assertEqual(folder.parent.parent.name, "gate")
        self.assertTrue((folder / self.SUITE / "iPhone.log").is_file())
        self.assertIn(f"{line}\n", log)
        self.assertIn(line, worker)
        self.assertNotIn(self.DETAIL, log)  # named, not copied
        self.assertIn("what the lane printed there", log)  # the dispatch's run.log, which the worker does copy
        self.assert_waited_ends(waited, entry)
        self.assertTrue(Path(entry["gate"]["log"]).is_file())
        self.assertNotIn(self.DETAIL, waited)

    def test_a_passing_farm_mac_gate_with_no_results_says_its_command_wrote_none(self):
        # The negative control: no files came back, so the line claims none, and the entry still lands. A lane whose
        # command writes none, as Queuekeeper's own `qk unittest` gate, gets no results/ back at all, and the line
        # says the command wrote none rather than that another Mac failed to send them (#38), naming no folder
        # that is not there.
        entry, log, waited, _ = self.landed(self.farm_mac())
        line = entry["gate"]["results"]
        self.assertEqual(line, "gate per-test results: none: its command wrote none in its results/ on "
                               "fake-mac, which sends back all it writes there")
        self.assertNotIn("sent none back", line)
        self.assertIn(f"{line}\n", log)
        self.assert_waited_ends(waited, entry)
        # A sender-only dispatch record gives no evidence of the executing toolkit.
        self.assertNotIn("gateExecution", entry)
        self.assertNotIn("gateExecution", agent_results.lookup(mq.Queue(self.repo), entry["id"]))

    def test_a_whole_passing_gate_keeps_its_execution_revision_in_the_landed_result(self):
        (self.repo / ".gitignore").write_text(".build/\n")
        run(self.repo, "git", "add", ".gitignore")
        run(self.repo, "git", "commit", "-qm", "Ignore lane artifacts")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        entry, _, _, _ = self.landed()
        revision = run(os.environ["QUEUEKEEPER_ROOT"], "git", "rev-parse", "HEAD")
        execution = {"gate": {"testedRevision": entry["landedAs"], "toolkitRevision": revision}}
        self.assertEqual(entry["gateExecution"], execution)
        self.assertEqual(agent_results.lookup(mq.Queue(self.repo), entry["id"])["gateExecution"], execution)

    def test_a_gate_run_here_that_wrote_results_names_them_as_a_dispatched_one_does(self):
        # The same gap: nothing named them here either, and the next run here replaces them.
        config = self.config()
        config["lanes"]["gate"]["command"] = [
            "sh", "-c", f'mkdir -p "$QUEUEKEEPER_RESULTS_DIR/{self.SUITE}" && echo "{self.DETAIL}" > '
                        f'"$QUEUEKEEPER_RESULTS_DIR/{self.SUITE}/mac.log" && printf x >> "{self.counter}"']
        self.publish(config)
        entry, log, waited, _ = self.landed()
        line = entry["gate"]["results"]
        self.assertIn(f"gate per-test results: 1 file ({self.SUITE}: 1) in ", line)
        self.assertIn(".build/queuekeeper/gate/results, on this Mac; its next run here replaces them", line)
        self.assertNotIn("second Mac", line)
        self.assertTrue((Path(line.split(") in ", 1)[1].split(",", 1)[0]) / self.SUITE / "mac.log").is_file())
        self.assertIn(f"{line}\n", log)
        self.assertNotIn(self.DETAIL, log)
        self.assert_waited_ends(waited, entry)

    def test_a_gate_run_here_that_wrote_no_results_prints_what_it_did(self):
        entry, log, waited, worker = self.landed()
        self.assertGreater(entry["gate"]["seconds"], 0)
        self.assertNotIn("results", entry["gate"])
        for said in (log, waited, worker): self.assertNotIn("per-test results", said)
        self.assertEqual(waited, f"{mq.describe(entry)}\nlanded: {entry['landedAs']}\n")

    def test_results_an_earlier_run_left_here_are_not_named(self):
        # A lane that ended here without writing its results leaves the last run's folder: not this gate's.
        root = self.base / "checkout"
        results = root / ".build/queuekeeper/gate/results"
        (results / "suites").mkdir(parents=True)
        (results / "suites/old.log").write_text("old\n")
        old = time.time() - 60
        os.utime(results, (old, old))
        runner = types.SimpleNamespace(checkout=root, ran_on=None)
        self.assertIsNone(mq.Worker.results_named(runner, "gate", None, old + 30))
        self.assertIn("1 file (suites: 1)", mq.Worker.results_named(runner, "gate", None, old - 30))

    def test_a_results_folder_with_many_folders_names_only_the_fullest(self):
        results = self.base / "results"
        for number in range(mq.RESULT_FOLDERS_NAMED + 3):
            (results / f"suite-{number:02d}").mkdir(parents=True)
            for index in range(number + 1): (results / f"suite-{number:02d}" / f"{index}.log").write_text("x")
        said = mq.result_files(results)
        self.assertIn("66 files (suite-10: 11, ", said)
        self.assertIn(", and 3 more folders)", said)
        self.assertNotIn("suite-00", said)
        self.assertEqual(mq.result_files(self.base / "absent"), "")


class FailedGateEvidence(Fixture):
    FIRST = "test_sample.Sample.test_first"
    SECOND = "test_sample.Sample.test_second"
    SUMMARY = (f"queuekeeper unittest: 2 tests (0 skipped) in 2 processes, 1 at a time, 0.1s: FAILED: "
               f"{FIRST} (FAILED (failures=1), status 1), {SECOND} (FAILED (failures=1), status 1)")

    def failed(self, context):
        self.status.write_text("1")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with context, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], mq.FAILED)
        return entry

    def wait_output(self, entry):
        with contextlib.redirect_stdout(io.StringIO()) as waited:
            self.assertEqual(mq.wait(self.repo, entry["id"], 1), 1)
        return waited.getvalue()

    def test_a_failed_remote_gate_keeps_its_assertions_and_dispatch_paths_in_the_wait(self):
        dispatch = self.base / ".dispatches/gate/retained"
        dispatch.mkdir(parents=True)
        log, output = dispatch / "run.log", dispatch / "output.log"
        log.write_text("== nested.Sample.test_turn: OK (1 tests, 0.1s)\n"
                       "FAIL: test_turn (nested.Sample.test_turn)\nAssertionError: nested mismatch\n" + "=" * 70 + "\n"
                       f"== {self.FIRST}: FAILED (1 tests, 0.1s)\n"
                       f"FAIL: test_first ({self.FIRST})\nAssertionError: first mismatch\n" + "=" * 70 + "\n"
                       f"== {self.SECOND}: FAILED (1 tests, 0.1s)\n"
                       f"FAIL: test_second ({self.SECOND})\nAssertionError: second mismatch\n" + "-" * 70 + "\n"
                       f"Ran 2 tests in 0.1s\n{self.SUMMARY}\n")
        output.write_text("the dispatch's transport output\n")

        def remote_gate(root, lane, began):
            return (dispatch, "fake-mac") if lane == "gate" else (None, None)

        entry = self.failed(patch.object(mq.remote, "dispatch", side_effect=remote_gate))
        waited = self.wait_output(entry)
        gate = Path(entry["log"]).read_text()
        for text in (gate, waited):
            self.assertIn(self.SUMMARY, text)
            self.assertIn("AssertionError: first mismatch", text)
            self.assertIn("AssertionError: second mismatch", text)
            self.assertIn(f"remote dispatch run.log: {log}", text)
            self.assertIn(f"remote dispatch output.log: {output}", text)
        self.assertIn("AssertionError: nested mismatch", gate)
        self.assertNotIn("AssertionError: nested mismatch", waited)
        log.unlink()
        waited = self.wait_output(entry)
        self.assertIn("remote dispatch run.log: unavailable (not returned or pruned)", waited)
        self.assertNotIn(f"remote dispatch run.log: {log}", waited)
        self.assertIn(f"remote dispatch output.log: {output}", waited)
        self.assertIn(self.SUMMARY, waited)
        self.assertIn(entry["log"], waited)

    def assert_swift_failure_evidence(self, *, grouped):
        dispatch = self.base / ".dispatches/gate/swift"
        dispatch.mkdir(parents=True)
        run_log, output = dispatch / "run.log", dispatch / "output.log"
        report = "qk run gate: failed (exit 1), on fake-mac\n  tests: 1 passed, 2 failed, 0 skipped, 0 unmeasured\n"
        first = '✘ Test "Keeps the heading" recorded an issue at LayoutTests.swift:42:9: Expectation failed: width > 0'
        second = "✘ Test wraps() recorded an issue at LayoutTests.swift:64:5: Expectation failed: height > 0"
        failure = ("✘ Test fixture() recorded an issue at LayoutTests.swift:10:5: Expectation failed: fixture only\n"
                   "✔ Test fixture() passed after 0.1 seconds.\n"
                   f"{first}\n{first}\n{second}\n"
                   '✘ Test "Keeps the heading" failed after 0.1 seconds with 1 issue.\n'
                   "✘ Test wraps() failed after 0.1 seconds with 1 issue.\n"
                   "✘ Test run with 3 tests in 1 suite failed after 0.2 seconds with 2 issues.\n")
        output.write_text(report)
        if grouped:
            config = self.config()
            lanes = config["lanes"]
            lanes["swift"] = lanes["other"] = lanes["gate"]
            lanes["gate"] = {"parallel": ["swift", "other"], "resource": "heavy"}
            self.publish(config)
            members = dispatch / "lanes"
            members.mkdir()
            (members / "swift.log").write_text(failure)
            (members / "swift.json").write_text('{"status": 1}')
            (members / "other.log").write_text(failure.replace("width > 0", "passing member fixture"))
            (members / "other.json").write_text('{"status": 0}')
        run_log.write_text("" if grouped else failure)

        run_command = mq.processes.run

        def run_gate(command, **options):
            if command[:3] == ["python3", "scripts/qk", "run"] and command[-1] == "gate":
                options["log_path"].write_text(report)
                return 1
            return run_command(command, **options)

        def remote_gate(root, lane, began):
            return (dispatch, "fake-mac") if lane == "gate" else (None, None)

        with patch.object(mq.processes, "run", run_gate):
            entry = self.failed(patch.object(mq.remote, "dispatch", side_effect=remote_gate))
        waited = self.wait_output(entry)
        for text in (waited, Path(entry["log"]).read_text()):
            self.assertIn(report.strip(), text)
            self.assertIn(first, text)
            self.assertIn(second, text)
            self.assertIn(f"remote dispatch run.log: {run_log}", text)
            self.assertIn(f"remote dispatch output.log: {output}", text)
        self.assertEqual(waited.count(first), 1)
        self.assertNotIn("fixture only", waited)
        self.assertNotIn("passing member fixture", waited)

    def test_a_group_gate_that_fails_only_in_a_simulator_lane_is_named_and_counted_by_its_summary(self):
        # vocaro/queuekeeper#193: ExampleApp's gate, a group, failed only in smoke-ipad, while its qk unittest lanes
        # passed. The record counted the qk unittest lanes' 250 tests alone, named no failed test, and its message
        # said qk unittest's verdict was OK.
        dispatch = self.base / ".dispatches/gate/group"
        members = dispatch / "lanes"
        members.mkdir(parents=True)
        test = "ReadingPositionAcceptanceTests/testContinuousScrollRestoresAfterClosingAndRelaunching()"
        place = "/p/ExampleAppUITests/ReadingPositionAcceptanceTests.swift:127"
        unittests = ("queuekeeper unittest: 250 tests (0 skipped) in 4 processes, 2 at a time, 1.0s: OK\n"
                     "Ran 250 tests in 1.000s\n\nOK\n")
        output = (f"{unittests}FAIL smoke-ipad (262s, status 1): {members / 'smoke-ipad.log'}\n"
                  f"iPad-Pro-11-inch-M5-12GB-smoke: failed 60.195s {test}\n"
                  "iPad-Pro-11-inch-M5-12GB-smoke: 1 passed, 1 failed, 0 skipped, 0 expected failure, 0 unmeasured "
                  "(xcodebuild status 65)\n")
        report = (f"{output}qk run gate: failed (exit 1), on fake-mac\n"
                  "  tests: 300 passed, 1 failed, 0 skipped, 0 unmeasured; no test counts from docs\n"
                  "  lanes: 2 passed, 1 failed (smoke-ipad), 0 unmeasured\n"
                  f"  failed: {test} at {place}\n  receipt: {dispatch / 'source.json'}\n")
        config = self.config()
        lanes = config["lanes"]
        lanes["docs"] = lanes["tests"] = lanes["smoke-ipad"] = lanes["gate"]
        lanes["gate"] = {"parallel": ["docs", "tests", "smoke-ipad"], "resource": "heavy"}
        self.publish(config)
        for name, status in (("docs", 0), ("tests", 0), ("smoke-ipad", 1)):
            (members / f"{name}.log").write_text(unittests if name == "tests" else "")
            (members / f"{name}.json").write_text(json.dumps({"status": status}))
        (dispatch / "run.log").write_text(output)
        (dispatch / "output.log").write_text(report)
        records = dispatch / "results/smoke-ipad/failures/simulator-tests/iPad"
        records.mkdir(parents=True)
        file, line = place.rsplit(":", 1)
        assertion = "Expectation failed: restoredOffset == expected"
        (records / "failures.json").write_text(json.dumps({"failedTests": [
            {"test": test, "failures": [{"file": file, "line": int(line),
                                         "message": assertion + "\nrestoredOffset → 0"}]}]}))
        run_command = mq.processes.run

        def run_gate(command, **options):
            if command[:3] == ["python3", "scripts/qk", "run"] and command[-1] == "gate":
                options["log_path"].write_text(report)
                return 1
            return run_command(command, **options)

        def remote_gate(root, lane, began):
            return (dispatch, "fake-mac") if lane == "gate" else (None, None)

        with patch.object(mq.processes, "run", run_gate):
            entry = self.failed(patch.object(mq.remote, "dispatch", side_effect=remote_gate))
        self.assertIn(f"gate's lane smoke-ipad did not pass. {test} at {place} failed.", entry["why"])
        self.assertNotIn("qk unittest's verdict", entry["why"])
        found = agent_results.lookup(mq.Queue(self.repo), entry["id"])
        self.assertEqual(found["tests"], {"passed": 300, "failed": 1, "skipped": 0, "unmeasured": 0, "ran": 301})
        self.assertEqual(found["failure"]["tests"], [{"name": test, "location": place}])
        self.assertEqual(found["failure"]["moreTests"], 0)
        self.assertIn("smoke-ipad", found["failure"]["message"])
        waited = self.wait_output(entry)
        self.assertIn(f"{test} at {place}: {assertion} restoredOffset → 0", waited)
        self.assertIn(f"remote dispatch run.log: {dispatch / 'run.log'}", waited)
        self.assertIn(f"remote dispatch output.log: {dispatch / 'output.log'}", waited)

    def test_a_failed_remote_gate_reports_swift_testing_assertions_in_the_wait(self):
        self.assert_swift_failure_evidence(grouped=False)

    def test_a_failed_remote_group_gate_reports_its_swift_testing_members_assertions(self):
        self.assert_swift_failure_evidence(grouped=True)

    def test_an_outer_report_does_not_repeat_a_nested_fixture_failure(self):
        lane_log = "    FAIL: test_turn (nested.Sample.test_turn)\n    AssertionError: nested mismatch\n"
        report = "qk run gate: failed (exit 1), on fake-mac\n  tests: 2 passed\n  failed: Pages/testTurn\n"
        self.assertEqual(mq.failed_lane_excerpt(lane_log, report, "gate"), report.splitlines()[:2])
        self.assertEqual(mq.failed_lane_excerpt(lane_log, "", "gate"), [])

    def test_the_persisted_excerpt_has_both_line_and_total_bounds(self):
        assertions, statuses = [], []
        for index in range(15):
            method = f"test_{index}"
            name = f"test_sample.Sample.{method}"
            assertions.extend([f"== {name}: FAILED (1 tests, 0.1s)", f"FAIL: {method} ({name})",
                               "AssertionError: " + "x" * 1000, "=" * 70])
            statuses.append(f"{name} (FAILED (failures=1), status 1)")
        assertions.append("queuekeeper unittest: 15 tests (0 skipped) in 15 processes, 1 at a time, 0.1s: FAILED: "
                          + ", ".join(statuses))
        excerpt = mq.failed_lane_excerpt("\n".join(assertions), "", "gate")
        self.assertTrue(excerpt[0].startswith("queuekeeper unittest:"))
        self.assertTrue(excerpt[1].startswith("FAIL: test_0"))
        self.assertTrue(all(len(line) <= mq.FAILURE_LINE_LIMIT for line in excerpt))
        self.assertLessEqual(len("\n".join(excerpt)), mq.FAILURE_EXCERPT_LIMIT)
        self.assertLess(len(excerpt), 16)

    def test_a_local_gate_failure_keeps_the_existing_queue_log_guidance(self):
        entry = self.failed(patch.object(mq.remote, "dispatch", return_value=(None, None)))
        self.assertNotIn("failedDispatch", entry)
        waited = self.wait_output(entry)
        self.assertNotIn("remote dispatch", waited)
        self.assertIn(entry["log"], waited)


class FollowsTests(unittest.TestCase):
    def test_every_queue_follows_its_landings_unless_its_main_says_false(self):
        """vocaro/queuekeeper#159: following is the default, so that the sessions cut from a project's main checkout
        start current; a project turns it off with queue.followLandings false."""
        worker = object.__new__(mq.Worker)
        worker.queue = SimpleNamespace(main_checkout="checkout")
        with patch.object(mq.Worker, "toolkits_own", return_value=True), \
                patch.object(mq, "config_at", side_effect=AssertionError("its own queue reads no configuration")):
            self.assertTrue(worker.follows())
        with patch.object(mq.Worker, "toolkits_own", return_value=False):
            for config, follows in [({"queue": {"followLandings": True}}, True), ({"queue": {}}, True), ({}, True),
                                    ({"queue": {"followLandings": False}}, False)]:
                with self.subTest(config), patch.object(mq, "config_at", return_value=config):
                    self.assertIs(worker.follows(), follows)
            with patch.object(mq, "config_at", side_effect=ValueError("no configuration on main")):
                self.assertFalse(worker.follows())


if __name__ == "__main__":
    unittest.main()
