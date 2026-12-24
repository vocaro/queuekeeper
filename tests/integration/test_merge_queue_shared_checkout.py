"""The merge queue against real Git repositories: the shared checkout, pushes, the launcher and publication."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper import agent_results, config as configuration, merge_queue as mq
import host_isolation
from host_isolation import stretched

from test_support import farm as farm_fixture
from test_support.queue import Fixture, run
from test_support.queue_parts import LAUNCHER_APP, REFUSED, launcher_process, under_launcher

USES = ("queuekeeper_apple",)   # copies its wrapper into a checkout, registering nothing

shard_by = "class"


class HoldKinds(Fixture):
    """Whom a hold is for, in its reason's first words, and the tries a cause that clears by itself gets first: no
    hold waits for the owner unless nobody else can fix its cause (owner's decision, 2026-11-04,
    historical issue 173)."""
    FOR_OWNER = "for the owner, since nobody else can fix it: "
    FOR_SESSION = "for a session, not the owner: "
    SESSION_RESUMES = ("; the session that fixes it, or any session that finds it gone, runs `qk queue resume` itself "
                       "and says so")
    OWNER_FIXES = "; once it is fixed, any session that finds the cause gone runs `qk queue resume` and says so"

    def test_a_remote_out_of_reach_past_its_backoff_is_tried_again_and_lands(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        # The round's own fetch fails every try of its backoff; the next round's goes through.
        with self.remote_says(UNREACHED["https name"], range(1, len(mq.BACKOFF) + 2)) as (fetches, slept), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("a", self.main_files())
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(slept, [*mq.BACKOFF, mq.CLEARING_WAITS[0]])
        self.assertIn(f"exited 128 {len(mq.BACKOFF) + 1} times: {UNREACHED['https name']}: a cause that clears by itself, "
                      f"so the round runs again in {mq.CLEARING_WAITS[0]}s, try 1 of {len(mq.CLEARING_WAITS)}",
                      said.getvalue())
        self.assertEqual(self.gates(), 1)

    def test_a_cause_that_does_not_clear_holds_for_a_session_after_the_last_try(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says(UNREACHED["https name"], range(1, 999)) as (fetches, slept), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        expected = []
        for wait in mq.CLEARING_WAITS: expected += [*mq.BACKOFF, wait]
        self.assertEqual(slept, expected + list(mq.BACKOFF))
        self.assertEqual(len(fetches), (len(mq.CLEARING_WAITS) + 1) * (len(mq.BACKOFF) + 1))
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith(f"{self.FOR_SESSION}`git fetch"), held)
        self.assertIn(f"exited 128 {len(mq.BACKOFF) + 1} times", held)
        self.assertTrue(held.endswith(f", after {len(mq.CLEARING_WAITS)} more tries of the round over "
                                      f"{sum(mq.CLEARING_WAITS)}s did not clear it{self.SESSION_RESUMES}"), held)
        self.assertNotIn("owner,", held.split(":", 1)[1])
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertEqual(self.gates(), 0)

    def test_a_round_that_went_through_starts_the_tries_again(self):
        """Two outages, each past the backoff but within the tries, with a landing between: no hold."""
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        tries = len(mq.BACKOFF) + 1
        failing = set(range(1, tries * len(mq.CLEARING_WAITS) + 1))
        # Every fetch of the first round's tries fails; then, once a and b have landed and c is added, as many again.
        real = mq.Worker.round
        def round_(worker):
            went = real(worker)
            if went and self.state(ids[1])["state"] == "landed" and not self.state_of("c"):
                self.commit("c", "c")
                self.add("c")
                failing.update(range(len(fetches) + 1, len(fetches) + 1 + tries * len(mq.CLEARING_WAITS)))
            return went
        with self.remote_says(UNREACHED["ssh name"], failing) as (fetches, slept), patch("builtins.print"), \
                patch.object(mq.Worker, "round", round_):
            self.assertEqual(self.work(), 0)
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed"] * 2)
        self.assertEqual(self.state_of("c")["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(slept.count(mq.CLEARING_WAITS[-1]), 2)

    def state_of(self, branch):
        return next((entry for entry in mq.Queue(self.repo).all() if entry["branch"] == branch), None)

    def test_a_remote_push_rejection_sends_back_the_batch_and_the_next_entry_lands(self):
        self.commit("a", "a")
        self.commit("b", "b")
        [first] = self.add("a")
        later = []
        hook = self.origin / "hooks/pre-receive"
        hook.write_text('#!/bin/sh\nread old new ref\n'
                        'if git show "$new:a" >/dev/null 2>&1; then echo declined by the remote >&2; exit 1; fi\n')
        host_isolation.executable(hook)
        real = mq.Worker.gate

        def gate(worker, *arguments, **options):
            outcome = real(worker, *arguments, **options)
            if self.gates() == 1: later.extend(self.add("b"))
            return outcome

        with patch.object(mq, "pause") as slept, patch.object(mq.Worker, "gate", gate), \
                patch.object(mq.Worker, "stack"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        slept.assert_not_called()
        entry = self.state(first)
        self.assertEqual(entry["state"], "failed")
        self.assertIn("pre-receive hook declined", entry["why"])
        self.assertIn("declined by the remote", Path(entry["log"]).read_text())
        self.assertNotIn("publishing", entry)
        self.assertTrue(Path(entry["setupDoctorLog"]).is_file())
        self.assertEqual(self.state(later[0])["state"], "landed")
        self.assertIn("b", self.main_files())
        self.assertNotIn("a", self.main_files())
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_refused_fetch_holds_for_the_owner_and_a_dropped_one_is_a_sessions_past_the_tries(self):
        """The negative control of the retry: a refusal is tried no further and names the owner."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says(REFUSED["https authentication"], range(1, 999)) as (fetches, slept), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((len(fetches), slept), (1, []))
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith(f"{self.FOR_OWNER}`git fetch"), held)
        self.assertTrue(held.endswith(self.OWNER_FIXES), held)
        self.assertNotIn("did not clear it", held)

    def test_what_a_session_can_fix_holds_for_a_session_not_the_owner(self):
        """A path where the worker's checkout goes is a repository-wide failure."""
        checkout = self.base / "queuekeeper-workers/project/project"
        checkout.mkdir(parents=True)
        (checkout / "kept").write_text("x")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch("builtins.print"): self.assertEqual(self.work(), 1)
        held = mq.Queue(self.repo).held()
        self.assertEqual(held, f"{self.FOR_SESSION}{checkout} exists and is no worktree of {self.repo}: move it"
                               f"{self.SESSION_RESUMES}")
        self.assertEqual(self.state(identifier)["state"], "queued")

    def test_a_hook_core_hookspath_places_outside_the_queues_checkout_is_named_as_that_folders_copy(self):
        """vocaro/queuekeeper#186: ExampleProject's core.hooksPath named its main checkout's .githooks, whose old hook refused
        a batch that had moved what the hook reads."""
        hooks = self.base / "main-hooks"
        hooks.mkdir()
        (hooks / "pre-push").write_text("#!/bin/sh\necho the reason >&2\nexit 1\n")
        host_isolation.executable(hooks / "pre-push")
        run(self.repo, "git", "config", "core.hooksPath", str(hooks))
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch("builtins.print"): self.assertEqual(self.work(), 0)
        why = self.state(identifier)["why"]
        self.assertIn(f"The hook ran from {hooks.resolve()}, which core.hooksPath names outside the "
                      "queue's checkout, so it was that folder's copy and not the batch's: a change to the hook, or to "
                      "what it reads, that the old copy refuses lands in two steps", why)
        self.assertEqual(mq.hooks_elsewhere(self.repo), f". The hook ran from {hooks.resolve()}, which core.hooksPath "
                         "names outside the queue's checkout, so it was that folder's copy and not the batch's: a change "
                         "to the hook, or to what it reads, that the old copy refuses lands in two steps, keeping what "
                         "the old copy needs for one landing and dropping it in a second")
        # A hook folder inside the checkout is the batch's own, and is not named.
        run(self.repo, "git", "config", "core.hooksPath", ".githooks")
        self.assertEqual(mq.hooks_elsewhere(self.repo), "")
        run(self.repo, "git", "config", "core.hooksPath", str(self.repo / ".githooks"))
        self.assertEqual(mq.hooks_elsewhere(self.repo), "")

    def test_a_failed_doctor_check_still_records_a_send_back_event(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        queue = mq.Queue(self.repo)
        entry = queue.read(identifier)
        worker = mq.Worker(queue)
        gate_log = queue.logs / "round-gate.log"
        earlier_log = queue.logs / "round-gate-doctor.log"
        earlier_log.write_text("Earlier lane passed.\n")
        with patch.object(mq.processes, "run", side_effect=OSError("doctor unavailable")) as doctor, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worker.send_back_no_verdict([entry], gate_log,
                                                         "the Mac did not admit the gate", worker), mq.FAILED)
        self.assertEqual(earlier_log.read_text(), "Earlier lane passed.\n")
        self.assertEqual(doctor.call_args.args[0][-2:], ["queue", "doctor"])
        self.assertIsNone(queue.held())
        settled = queue.read(identifier)
        self.assertEqual(settled["state"], "failed")
        self.assertIn("doctor unavailable", Path(settled["doctorLog"]).read_text())
        [event] = mq.events.read(queue.directory, kinds={"entry.failed"})
        self.assertEqual(event["entry"], identifier)
        self.assertIn("the Mac did not admit the gate", event["why"])

    def test_the_kinds_are_told_apart_in_words(self):
        self.assertTrue(mq.worded(mq.OWNER, "x").startswith(self.FOR_OWNER + "x; "))
        self.assertTrue(mq.worded(mq.SESSION, "x").startswith(self.FOR_SESSION + "x; "))
        self.assertNotIn("for the owner", mq.worded(mq.SESSION, "x"))
        hold = mq.Hold(mq.CLEARS, "why")
        self.assertIsInstance(hold, ValueError)
        self.assertEqual((hold.kind, str(hold)), (mq.CLEARS, "why"))


class SharedCheckout(Fixture):
    """The toolkit's own queue keeping its main checkout, the shared checkout, at origin/main
    (historical issue 104). The fixture's clone stands for that checkout."""
    def setUp(self):
        super().setUp()
        for patcher in (patch.object(mq, "TOOLKIT_ROOT", self.repo), patch.object(mq, "FOLLOW_LIMIT", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def held(self, command, cwd):
        """A process left running in cwd, in a group of its own so that cleanup ends what it starts as well: an `sh`
        that runs `sleep 300; exit 0` forks the `sleep` rather than replacing itself with it (#381)."""
        process = subprocess.Popen(command, cwd=cwd, start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(self.release, process)
        return process

    @staticmethod
    def release(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # the group is gone, or only a zombie remains on macOS
            pass

    def test_releasing_a_holder_ends_the_sleep_its_shell_started(self):
        """#381: the shell is not the only process a holder leaves, so none of the group survives its release."""
        holder = self.held(["sh", "-c", "sleep 300; exit 0"], self.repo)
        children = []
        deadline = time.monotonic() + stretched(30)
        while not children and time.monotonic() < deadline:
            children = subprocess.run(["pgrep", "-P", str(holder.pid)], capture_output=True, text=True).stdout.split()
            time.sleep(0.05)
        self.assertTrue(children, "the shell never started its sleep")
        self.release(holder)
        holder.wait()
        deadline = time.monotonic() + stretched(30)
        while time.monotonic() < deadline and subprocess.run(["kill", "-0", children[0]], capture_output=True).returncode == 0:
            time.sleep(0.05)
        self.assertNotEqual(subprocess.run(["kill", "-0", children[0]], capture_output=True).returncode, 0)

    def python(self, cwd):
        """A Python left running in cwd, which may import the toolkit from it as `python3 -c` does."""
        return self.held([sys.executable, "-c", "import time; time.sleep(300)"], cwd)

    @contextlib.contextmanager
    def follow_clock(self):
        """Move the worker's monotonic clock past a follow deadline without making the host wait."""
        offset = 0

        def advance(seconds):
            nonlocal offset
            offset += seconds

        with patch.object(mq, "time", wraps=time) as clock:
            clock.monotonic.side_effect = lambda: time.monotonic() + offset
            yield advance

    def land(self, prepare=lambda: None):
        """Land one commit while the shared checkout is on main at the old origin/main, as prepare leaves it,
        and return (its HEAD before, after, origin/main, what the worker said)."""
        self.landings = getattr(self, "landings", 0) + 1
        name = f"landed-{self.landings}"
        self.commit(name, name)
        self.add(name)
        run(self.repo, "git", "checkout", "-q", "-B", "main", "origin/main")
        prepare()
        before = run(self.repo, "git", "rev-parse", "HEAD")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        return before, run(self.repo, "git", "rev-parse", "HEAD"), run(self.repo, "git", "rev-parse", "origin/main"), \
            said.getvalue()

    def test_a_clean_shared_checkout_on_main_follows_each_landing(self):
        # A session working in a worktree inside it does not hold it back: that is not its tree.
        nested = self.repo / ".claude/worktrees/agent"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(nested), "origin/main")
        (self.repo / ".git/info/exclude").write_text(".claude/worktrees/\n")
        held = subprocess.Popen(["sleep", "300"], cwd=nested)
        self.addCleanup(held.wait)
        self.addCleanup(held.kill)
        before, after, main, said = self.land()
        self.assertNotEqual(before, main)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        self.assertTrue((self.repo / "landed-1").is_file())

    def test_session_worktrees_in_a_folder_it_does_not_ignore_do_not_hold_it_back(self):
        """vocaro/queuekeeper#159: the Claude app keeps a project's session worktrees in its main checkout's
        .claude/worktrees/. Where that folder is not ignored, Git lists it as untracked, which held the checkout back
        as uncommitted work for as long as any session ran. The fast-forward passes over it and leaves each worktree,
        its HEAD, its own changes and a process running in it, as they were; anything else untracked in .claude/
        still holds it back."""
        nested = self.repo / ".claude/worktrees/session-a"
        run(self.repo, "git", "worktree", "add", "-q", "-b", "session-a", str(nested), "origin/main")
        other = self.repo / ".claude/worktrees/session-b"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(other), "origin/main")
        (nested / "AGENTS.md").write_text("the session's own edit\n")
        (nested / "draft.txt").write_text("the session's own file\n")
        session_head = run(nested, "git", "rev-parse", "HEAD")
        self.held(["sleep", "300"], nested)
        self.assertIn("?? .claude/", run(self.repo, "git", "status", "--porcelain", "--untracked-files=normal"))
        before, after, main, said = self.land()
        self.assertNotEqual(before, main)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        self.assertEqual(run(nested, "git", "rev-parse", "HEAD"), session_head)
        self.assertEqual(run(nested, "git", "symbolic-ref", "--short", "HEAD"), "session-a")
        self.assertEqual((nested / "AGENTS.md").read_text(), "the session's own edit\n")
        self.assertEqual((nested / "draft.txt").read_text(), "the session's own file\n")
        self.assertFalse((nested / "landed-1").exists())
        self.assertTrue(other.is_dir())
        self.assertIsNone(self.reported()[0])
        # The negative control: a file of the checkout's own beside the worktrees still holds it back, and is named.
        (self.repo / ".claude/notes.md").write_text("{}\n")
        before, after, main, said = self.land()
        self.assertEqual(after, before)
        self.assertIn(f"left {self.repo} as it is: it has 1 changed or untracked path(s), such as "
                      ".claude/notes.md", said)
        record = self.reported()[0]
        self.assertEqual((record["cause"], record["paths"]), ("changes", [".claude/notes.md"]))

    def test_a_projects_queue_with_no_setting_follows_its_landings(self):
        """vocaro/queuekeeper#159: following is the default (owner's decision, 2026-11-27), so a project that is not
        the toolkit and sets no queue.followLandings has its clean main checkout fast-forwarded after a landing, and
        nothing reports it behind."""
        config = self.config()
        del config["queue"]["followLandings"]
        self.publish(config, "Follow by default")
        with patch.object(mq, "TOOLKIT_ROOT", ROOT):
            before, after, main, said = self.land()
        self.assertNotEqual(before, main)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        self.assertIsNone(self.reported()[0])

    def test_a_projects_queue_that_does_not_follow_reports_its_main_checkout_left_behind(self):
        """vocaro/queuekeeper#159: on 2026-11-26 ExampleLibrary's main checkout, on main and clean, stayed 6 commits behind
        origin/main over five landings, so each session the app cut from it began behind, and status said nothing. Its
        queue did not follow, and only follow wrote the record. Following is now the default; for a project whose main
        sets queue.followLandings to false, as the fixture's does, status and doctor say it is behind, why and how to
        have it followed, and stop once it is at origin/main."""
        with patch.object(mq, "TOOLKIT_ROOT", ROOT):
            before, after, main, said = self.land()
            self.assertEqual(after, before)
            self.assertNotIn("fast-forwarded", said)
            record, words, doctored, _ = self.reported()
            self.assertEqual((record["cause"], record["behind"], record["landings"]), ("unfollowed", 1, 1))
            self.assertIn(f"the main checkout {self.repo} is 1 commit behind origin/main, left as it is for ", words)
            self.assertIn(f"over 1 landing: {mq.UNFOLLOWED}", words)
            self.assertIn(f"  next: `git -C {self.repo} merge --ff-only origin/main` moves it now; to have each "
                          "landing fast-forward it, drop `\"followLandings\": false`", words)
            # A note for doctor, not a finding: the project chose not to follow.
            self.assertEqual([found for found in doctored["findings"] if found["signal"] == "shared checkout behind"],
                             [])
            self.assertTrue(any(mq.UNFOLLOWED in hint and "followLandings\": false" in hint
                                for hint in doctored["hints"]))
            since = record["since"]
            self.land()
            record = self.reported()[0]
            self.assertEqual((record["landings"], record["since"]), (2, since))
            # Moved by hand, it is no longer reported; off main, a landing removes the record.
            run(self.repo, "git", "merge", "-q", "--ff-only", "origin/main")
            self.assertIsNone(self.reported()[0])
            self.land(lambda: run(self.repo, "git", "checkout", "-q", "-B", "elsewhere", "origin/main"))
            self.assertIsNone(mq.Queue(self.repo).left_record())

    def test_a_shared_checkout_that_is_not_plainly_behind_is_left_as_it_is(self):
        def edit(): (self.repo / "AGENTS.md").write_text("a session's edit\n")
        def untracked(): (self.repo / "notes.txt").write_text("a session's file\n")
        def other_branch(): run(self.repo, "git", "checkout", "-q", "-B", "elsewhere", "origin/main")
        def own_commit():
            (self.repo / "own").write_text("x")
            run(self.repo, "git", "add", "own")
            run(self.repo, "git", "commit", "-qm", "A commit of its own")
        cases = {"changed": (edit, "changed or untracked path(s), such as AGENTS.md"),
                 "untracked": (untracked, "changed or untracked path(s), such as notes.txt"),
                 "branch": (other_branch, "it is on elsewhere, not main"),
                 "commit": (own_commit, "has commits origin/main lacks")}
        for name, (prepare, why) in cases.items():
            with self.subTest(name):
                run(self.repo, "git", "checkout", "-q", "-f", "-B", "main", "origin/main")
                run(self.repo, "git", "clean", "-fdq")
                before, after, main, said = self.land(prepare)
                self.assertNotEqual(after, main)
                self.assertEqual(after, before)
                self.assertIn(f"left {self.repo} as it is: ", said)
                self.assertIn(why, said)
                if name == "changed": self.assertEqual((self.repo / "AGENTS.md").read_text(), "a session's edit\n")
                if name == "untracked": self.assertTrue((self.repo / "notes.txt").is_file())

    def reported(self):
        """What `qk queue status`, in words and as JSON, and `qk queue doctor` say of the shared checkout left behind."""
        with contextlib.redirect_stdout(io.StringIO()) as words:
            mq.status(self.repo)
        with patch.object(mq, "memory_findings", return_value=([], [])), \
                patch.object(mq, "launcher_hints", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as doctored:
            healthy = mq.doctor(self.repo, as_json=True)
        return mq.snapshot(self.repo)["sharedCheckout"], words.getvalue(), json.loads(doctored.getvalue()), healthy

    def test_a_checkout_left_behind_by_uncommitted_changes_is_reported_by_status_and_doctor(self):
        """vocaro/queuekeeper#357: a hand edit in the shared checkout held it behind origin/main for two days, and only
        worker.log said so. Status and doctor say how far behind it is, which paths hold it and what to do, and stop
        once it follows."""
        def edited():
            (self.repo / "AGENTS.md").write_text("a session's edit\n")
            (self.repo / "notes.txt").write_text("a session's file\n")
        before, after, main, said = self.land(edited)
        self.assertEqual(after, before)
        record, words, doctored, healthy = self.reported()
        self.assertEqual((record["cause"], record["behind"], record["landings"], record["changed"]),
                         ("changes", 1, 1, 2))
        self.assertEqual(record["paths"], ["AGENTS.md", "notes.txt"])
        self.assertIn(f"the shared checkout {self.repo} is 1 commit behind origin/main, left as it is for ", words)
        self.assertIn("over 1 landing: it has 2 uncommitted changed or untracked paths: AGENTS.md, notes.txt", words)
        self.assertIn("  next: commit the changes on a branch in a worktree and land them through the queue, or "
                      "restore them", words)
        self.assertEqual(healthy, 1)
        finding, = [found for found in doctored["findings"] if found["signal"] == "shared checkout behind"]
        self.assertEqual((finding["behind"], finding["cause"], finding["paths"]),
                         (1, "changes", ["AGENTS.md", "notes.txt"]))
        self.assertIn("AGENTS.md, notes.txt", finding["diagnosis"])
        self.assertIn(f"`git -C {self.repo} merge --ff-only origin/main`", finding["remedy"])
        # Another landing leaves it behind again (land puts it at the origin/main before it), and the count of
        # landings says so while the time it has been left keeps its start.
        since = record["since"]
        before, after, main, said = self.land(edited)
        record, words, _, _ = self.reported()
        self.assertEqual((record["behind"], record["landings"], record["since"]), (1, 2, since))
        self.assertIn("over 2 landings", words)
        # Further behind, the count of commits says so.
        run(self.repo, "git", "reset", "-q", "--keep", "HEAD~1")
        self.assertEqual(self.reported()[0]["behind"], 2)
        self.assertIn("is 2 commits behind origin/main", self.reported()[1])
        # The paths are read again: a person who restored them sees that only the next landing is missing.
        run(self.repo, "git", "checkout", "-q", "--", "AGENTS.md")
        (self.repo / "notes.txt").unlink()
        record, words, _, _ = self.reported()
        self.assertEqual(record["changed"], 0)
        self.assertIn("the uncommitted changes that held it are gone", words)
        # The positive control: once a landing fast-forwards it, neither status nor doctor says anything of it.
        before, after, main, said = self.land()
        self.assertEqual(after, main)
        record, words, doctored, healthy = self.reported()
        self.assertIsNone(record)
        self.assertNotIn("shared checkout", words)
        self.assertEqual([found for found in doctored["findings"] if found["signal"] == "shared checkout behind"], [])
        self.assertFalse(mq.Queue(self.repo).left_file.exists())

    def test_a_checkout_left_behind_and_moved_by_hand_is_no_longer_reported(self):
        """The record is checked against the checkout: one fast-forwarded by hand, or not behind at all though changed,
        is not reported."""
        def edited(): (self.repo / "AGENTS.md").write_text("a session's edit\n")
        self.land(edited)
        self.assertEqual(self.reported()[0]["cause"], "changes")
        run(self.repo, "git", "checkout", "-q", "--", "AGENTS.md")
        run(self.repo, "git", "merge", "-q", "--ff-only", "origin/main")
        record, words, doctored, _ = self.reported()
        self.assertIsNone(record)
        self.assertNotIn("shared checkout", words)
        # Left as it is but at origin/main: changed, yet not behind, so nothing to report.
        run(self.repo, "git", "checkout", "-q", "main")
        (self.repo / "AGENTS.md").write_text("a session's edit\n")
        worker = mq.Worker(mq.Queue(self.repo))
        with contextlib.redirect_stdout(io.StringIO()):
            worker.follow()
        self.assertIn("changed or untracked", worker.left)
        self.assertIsNone(mq.Queue(self.repo).left_record())

    def test_a_checkout_left_for_a_run_from_it_is_a_note_not_a_finding(self):
        """A checkout held only by a run from it follows by itself, so doctor notes it, as a run that holds it is
        named (#159), and does not count it as a finding; status still says how far behind it is."""
        def started(): self.runner = self.python(self.repo / "scripts")
        before, after, main, said = self.land(started)
        self.assertEqual(after, before)
        record, words, doctored, _ = self.reported()
        self.assertEqual((record["cause"], record["behind"]), ("running", 1))
        self.assertIn(f"is 1 commit behind origin/main, left as it is for ", words)
        self.assertIn(mq.IN_USE, words)
        self.assertEqual([found for found in doctored["findings"] if found["signal"] == "shared checkout behind"], [])
        self.assertTrue(any(mq.IN_USE in hint for hint in doctored["hints"]))
        self.runner.kill()
        self.runner.wait()
        before, after, main, said = self.land()
        self.assertEqual(after, main)
        self.assertIsNone(self.reported()[0])

    def test_a_commit_made_in_the_shared_checkout_and_landed_does_not_hold_it_back(self):
        # A session commits in the shared checkout and lands from it; the queue lands the change under
        # another SHA, so the checkout's main is beside origin/main, not behind it (2026-11-06).
        def made_here():
            run(self.repo, "git", "cherry-pick", f"landed-{self.landings}")
            run(self.repo, "git", "commit", "-q", "--amend", "-m", "The same change, as the session made it")
        before, after, main, said = self.land(made_here)
        self.assertNotEqual(before, main)
        self.assertNotEqual(subprocess.run(["git", "merge-base", "--is-ancestor", before, main], cwd=self.repo).returncode, 0,
                            "not plainly behind: a fast-forward alone could not move it")
        self.assertEqual(after, main)
        self.assertIn(f"moved {self.repo} from {before[:12]} to {main[:12]}, past 1 commit(s) of its own "
                      "that origin/main already holds by their changes", said)
        self.assertEqual(run(self.repo, "git", "status", "--porcelain"), "")

    def test_a_landed_commit_beside_one_that_did_not_land_still_holds_it_back(self):
        # The negative control: one commit of its own that origin/main does not hold keeps it as it is.
        def made_here():
            run(self.repo, "git", "cherry-pick", f"landed-{self.landings}")
            run(self.repo, "git", "commit", "-q", "--amend", "-m", "The same change, as the session made it")
            (self.repo / "own").write_text("x")
            run(self.repo, "git", "add", "own")
            run(self.repo, "git", "commit", "-qm", "A commit of its own")
        before, after, main, said = self.land(made_here)
        self.assertEqual(after, before)
        self.assertIn(f"left {self.repo} as it is: its HEAD {before[:12]} has commits origin/main lacks, whose "
                      "changes it does not hold either: 1, such as", said)
        self.assertTrue((self.repo / "own").is_file())

    def test_a_process_started_from_the_shared_checkout_holds_it_back(self):
        def started(): self.runner = self.python(self.repo / "scripts")
        before, after, main, said = self.land(started)
        self.assertEqual(after, before)
        self.assertRegex(said, rf"a process started from it may still run its toolkit: PID {self.runner.pid} "
                               rf"\([\w.]+\), working directory \S*/scripts;")
        # A census that fails says nothing of what runs there, so it holds the checkout back too.
        self.runner.kill()
        self.runner.wait()
        with patch.object(mq.disk, "census", side_effect=RuntimeError("could not list processes")):
            before, after, main, said = self.land()
        self.assertEqual(after, before)
        self.assertIn("whether a process started from it still runs is unknown", said)
        # The positive control: with the process gone, the next landing moves it.
        before, after, main, said = self.land()
        self.assertEqual(after, main)

    def test_a_session_that_only_names_the_checkout_does_not_hold_it_back(self):
        """historical issue 182: a Claude session in a worktree inside it passes the checkout itself as its project
        root, and its MCP servers start at that root; neither runs the toolkit from its tree."""
        nested = self.repo / ".claude/worktrees/agent"
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(nested), "origin/main")
        (self.repo / ".git/info/exclude").write_text(".claude/worktrees/\n")
        def started():
            self.held(["sh", "-c", "sleep 300; exit 0", "--project-config-root", str(self.repo)], nested)
            self.held(["sleep", "300"], self.repo)
        before, after, main, said = self.land(started)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)

    def test_a_program_only_left_in_the_checkout_does_not_hold_it_back(self):
        """historical issue 384: a session's shell left in src/python, or a tool a run started there, loads nothing
        of the tree by its working directory alone; only Python puts that directory on its import path."""
        def left():
            self.held(["sleep", "300"], self.repo / "scripts")
            self.held(["sh", "-c", "sleep 300; exit 0"], self.repo / "scripts")
        before, after, main, said = self.land(left)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        # The negative controls: such a program that names a file there by a relative argument, and a Python left
        # there, still hold it back, each by what ties it.
        cases = {"relative argument": (lambda: self.held(["sh", "-c", "sleep 300; exit 0", "qk"], self.repo / "scripts"),
                                       r"argument \S*/scripts/qk"),
                 "python": (lambda: self.python(self.repo / "scripts"), r"working directory \S*/scripts")}
        for name, (start, how) in cases.items():
            with self.subTest(name):
                started = []
                before, after, main, said = self.land(lambda: started.append(start()))
                self.assertEqual(after, before)
                self.assertRegex(said, rf"may still run its toolkit: PID {started[0].pid} \([\w.]+\), {how}")
                started[0].kill()
                started[0].wait()

    def test_a_process_that_restarts_itself_and_a_shell_naming_a_removed_worktree_do_not_hold_it_back(self):
        """vocaro/queuekeeper#159: a dashboard left open registers as restarting itself once the checkout moves
        (restartable), and a session's shell can outlive the worktree it names; neither holds the checkout back."""
        def started():
            self.server = self.python(self.repo / "scripts")
            self.assertIsNotNone(mq.restartable.register(self.repo, "the dashboard", pid=self.server.pid))
            self.held(["sh", "-c", "sleep 300; exit 0", str(self.repo / ".claude/worktrees/removed/notes.md")], self.repo)
        before, after, main, said = self.land(started)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        # The negative control: a registration whose PID another process now has, by its start time, passes over
        # nothing, and is removed.
        record = mq.restartable.folder(self.repo) / f"{self.server.pid}.json"
        record.write_text(json.dumps({"pid": self.server.pid, "started": "Thu Jan  1 00:00:00 1970", "what": "x"}))
        before, after, main, said = self.land()
        self.assertEqual(after, before)
        self.assertRegex(said, rf"may still run its toolkit: PID {self.server.pid} \([\w.]+\), working directory")
        self.assertFalse(record.exists())

    def test_the_shell_a_restartable_dashboard_was_started_through_does_not_hold_it_back(self):
        """vocaro/queuekeeper#159: a dashboard started through a shell, as a session's background command or
        `zsh -c '…/bin/qk dashboard'` starts it, leaves that shell waiting on it with the command in its arguments. The
        shell runs nothing of the tree while the dashboard it started runs, so it is passed over with the dashboard;
        without the dashboard's registration, the shell and the dashboard both hold the checkout back."""
        def started():
            self.shell = self.held(["sh", "-c", f"'{sys.executable}' -c 'import time; time.sleep(300)'; exit 0",
                                    str(self.repo / "bin/qk")], self.repo / "scripts")
            children, deadline = [], time.monotonic() + stretched(30)
            while not children and time.monotonic() < deadline:
                children = subprocess.run(["pgrep", "-P", str(self.shell.pid)], capture_output=True,
                                          text=True).stdout.split()
                time.sleep(0.05)
            self.assertTrue(children, "the shell never started its dashboard")
            self.server = int(children[0])
            if register: self.assertIsNotNone(mq.restartable.register(self.repo, "the dashboard", pid=self.server))
        register = True
        before, after, main, said = self.land(started)
        self.assertEqual(after, main, said)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        # The negative control: with nothing registered, both hold it back, the shell by its argument.
        self.release(self.shell)
        mq.restartable.unregister(self.repo, pid=self.server)
        register = False
        before, after, main, said = self.land(started)
        self.assertEqual(after, before)
        self.assertRegex(said, rf"PID {self.shell.pid} \(\w+\), argument \S*/bin/qk")
        self.assertRegex(said, rf"PID {self.server} \([\w.]+\), working directory")

    def test_a_toolkit_run_from_the_checkouts_root_holds_it_back_and_is_named(self):
        def started(): self.runner = self.held(["sh", "-c", "sleep 300; exit 0", "scripts/qk"], self.repo)
        before, after, main, said = self.land(started)
        self.assertEqual(after, before)
        self.assertRegex(said, rf"may still run its toolkit: PID {self.runner.pid} \(\w+\), argument \S*/scripts/qk; "
                               "tried again once nothing waits")

    def test_a_checkout_left_for_a_run_from_it_follows_once_the_run_ends(self):
        tries = []
        def ended(seconds):
            tries.append(seconds)
            if len(tries) == 2: self.runner.kill()
        def started(): self.runner = self.python(self.repo / "scripts")
        with patch.object(mq, "FOLLOW_LIMIT", None), patch.object(mq, "pause", ended):
            before, after, main, said = self.land(started)
        self.assertEqual(after, main)
        self.assertEqual(tries, [mq.FOLLOW_POLL] * 2)
        self.assertIn(f"left {self.repo} as it is: {mq.IN_USE}", said)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        # The negative controls: a checkout left on another branch is a person's, so nothing tries it again, and a
        # test's bound on the tries leaves it behind, saying so.
        tries.clear()
        def elsewhere(): run(self.repo, "git", "checkout", "-q", "-B", "elsewhere", "origin/main")
        with patch.object(mq, "FOLLOW_LIMIT", None), patch.object(mq, "pause", ended):
            before, after, main, said = self.land(elsewhere)
        self.assertEqual((after, tries), (before, []))
        run(self.repo, "git", "checkout", "-q", "main")
        limit = mq.FOLLOW_POLL // 2
        with self.follow_clock() as advance, patch.object(mq, "FOLLOW_LIMIT", limit), \
                patch.object(mq, "pause", side_effect=advance) as paused:
            before, after, main, said = self.land(started)
        paused.assert_called_once_with(mq.FOLLOW_POLL)
        self.assertEqual(after, before)
        self.assertIn(f"left {self.repo} behind after {limit}s of tries: {mq.IN_USE}", said)

    def held_back(self, during):
        """Land one commit while a Python runs from the checkout, as the census shows it, with no bound on the
        tries; during(tries, holders) runs at each try's pause. Returns (before, after, origin/main, said, tries)."""
        holders = [mq.disk.Process(pid=42, command="Python", cwd=str(self.repo / "scripts"))]
        tries = []
        def paused(seconds):
            tries.append(seconds)
            during(len(tries), holders)
        with patch.object(mq.disk, "census", return_value=holders), patch.object(mq, "FOLLOW_LIMIT", None), \
                patch.object(mq, "pause", paused):
            before, after, main, said = self.land()
        return before, after, main, said, tries

    def test_a_run_that_outlasts_an_hour_still_lets_it_follow_once_it_ends(self):
        """historical issue 384, owner's decision of 2026-11-11: the tries go on until the checkout moves, past
        the hour they once stopped at, saying the deferral once while the same run holds it and again when another
        does, and the round's account says what the worker waits for."""
        waits = []

        def during(tried, holders):
            if tried == 1:
                state = mq.Queue(self.repo).round_state()
                waits.append((state.get("waiting"), state.get("catchingUp"), mq.snapshot(self.repo)["idle"]))
                advance(3600 + mq.FOLLOW_POLL)
            if tried == 3:
                holders[:] = [mq.disk.Process(pid=43, command="Python", cwd=str(self.repo / "scripts"))]
            if tried == 5:
                holders.clear()

        with self.follow_clock() as advance:
            before, after, main, said, tries = self.held_back(during)
        self.assertEqual(after, main)
        self.assertEqual(tries, [mq.FOLLOW_POLL] * 5)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        told = f"left {self.repo} behind for now, trying again every {mq.FOLLOW_POLL}s until it moves: {mq.IN_USE}: "
        self.assertEqual(said.count(told), 2)
        self.assertIn(told + "PID 42 (Python)", said)
        self.assertIn(told + "PID 43 (Python)", said)
        # A worker only waiting to move the checkout leaves the queue idle (vocaro/queuekeeper#285).
        self.assertEqual(waits, [("the shared checkout to follow origin/main once nothing runs from it", True, True)])
        self.assertIsNone(mq.Queue(self.repo).round_state().get("waiting"))
        self.assertIsNone(mq.Queue(self.repo).round_state().get("catchingUp"))
        self.assertNotIn("behind after", said)

    def test_what_holds_it_is_named_in_words_by_status_and_doctor(self):
        """vocaro/queuekeeper#159: while the worker waits for the checkout to follow, `qk queue status` and `qk queue
        doctor` say what holds it, a project's queue worker, a lane's build through the Apple wrapper or a `qk`
        command, with its PID and how long it has run, where the worker's log named only a PID and an argument."""
        worker = self.held([sys.executable, "-c", "import time; time.sleep(300)  # 'queue', 'run'",
                            str(self.repo / "src/python"), "/Users/someone/Development/example-project"], self.repo)
        shim = self.held(["sh", "-c", "sleep 300; exit 0",
                          str(self.repo / "plugins/apple/src/queuekeeper_apple/_shims/xcodebuild")], self.repo)
        command = self.held(["sh", "-c", "sleep 300; exit 0", str(self.repo / "bin/qk"), "unittest"], self.repo)
        seen = []
        def paused(seconds):
            state = mq.Queue(self.repo).round_state()
            seen.append((state, mq.round_lines(state), mq.checkout_hints(self.repo)))
            for process in (worker, shim, command):
                process.kill()
                process.wait()
        with patch.object(mq, "FOLLOW_LIMIT", None), patch.object(mq, "pause", paused):
            before, after, main, said = self.land()
        self.assertEqual(after, main)
        state, lines, hints = seen[0]
        self.assertEqual({holder["pid"]: holder["what"] for holder in state["holders"]},
                         {worker.pid: "the queue worker for example-project",
                          shim.pid: "a lane's xcodebuild through the Apple plugin's wrapper",
                          command.pid: "a `qk unittest` command"})
        self.assertTrue(all(isinstance(holder["since"], float) for holder in state["holders"]))
        self.assertIn(f"    held by the queue worker for example-project, PID {worker.pid}, running ", "\n".join(lines))
        self.assertEqual(len(hints), 1)
        self.assertRegex(hints[0], rf"^the worker has waited \d+s for the shared checkout to follow origin/main once "
                                   rf"nothing runs from it; held by .*a `qk unittest` command, PID {command.pid}, running")
        # Once it has followed, neither says anything of it.
        self.assertIsNone(mq.Queue(self.repo).round_state().get("holders"))
        self.assertEqual(mq.checkout_hints(self.repo), [])
        # A process that is gone has no start.
        self.assertEqual(mq.started_at([worker.pid]), {})

    def test_a_hold_during_the_tries_ends_them(self):
        def during(tried, holders):
            if tried == 2: mq.Queue(self.repo).hold("for a test")
        before, after, main, said, tries = self.held_back(during)
        self.assertEqual((after, len(tries)), (before, 2))
        self.assertIn(f"stops trying to move {self.repo}: the queue is held", said)

    def test_a_checkout_left_for_another_reason_during_the_tries_ends_them(self):
        """The negative control: a run holds it back, then a session's edit makes it a person's, so the tries stop
        rather than go on forever, and the log says why it was left."""
        def during(tried, holders):
            if tried == 2:
                holders.clear()
                (self.repo / "AGENTS.md").write_text("a session's edit\n")
            self.assertLess(tried, 3, "a dirty checkout should not be tried again")
        before, after, main, said, tries = self.held_back(during)
        self.assertEqual((after, len(tries)), (before, 2))
        self.assertIn(f"left {self.repo} as it is: it has 1 changed or untracked path(s), such as AGENTS.md", said)
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "a session's edit\n")

    def test_a_landing_that_arrives_during_the_tries_ends_them(self):
        # Keep the checkout in use until the test releases it, independent of the host census.
        holders = [mq.disk.Process(pid=42, command="Python", cwd=str(self.repo / "scripts"))]
        tries = []
        def arrived(seconds):
            tries.append(seconds)
            if len(tries) == 1:
                self.commit("later", "later")
                self.add("later")
                run(self.repo, "git", "checkout", "-q", "main")
                return
            self.assertEqual(self.gates(), 2, "the queued entry should gate before the worker retries")
            if len(tries) == 3:
                holders.clear()
        with patch.object(mq.disk, "census", return_value=holders), \
                patch.object(mq, "FOLLOW_LIMIT", None), patch.object(mq, "pause", arrived):
            _, after, main, said = self.land()
        # The arrival ended the first tries, the second round landed it, and the tries after it caught up.
        self.assertIn("later", self.main_files())
        self.assertEqual(tries, [mq.FOLLOW_POLL] * 3)
        self.assertEqual(after, main)
        self.assertEqual(said.count(f"left {self.repo} as it is: {mq.IN_USE}"), 2)
        self.assertIn(f"stops trying to move {self.repo}: an entry waits", said)

    def test_git_fsmonitor_daemons_watching_session_worktrees_do_not_hold_it_back(self):
        """vocaro/queuekeeper#538: `git fsmonitor--daemon run` of a session's worktree has the home folder as its
        working directory and handles on the worktree, `.claude/worktrees`, `.claude` and the checkout's root; those
        are directories above the worktree, which load nothing. Anything else tied to the tree still holds it back."""
        worktrees = self.repo / ".claude" / "worktrees"
        (worktrees / "session").mkdir(parents=True)
        (self.repo / ".git/info/exclude").write_text(".claude/\n")
        args = "git -c core.fsmonitor= fsmonitor--daemon run"
        daemon = mq.disk.Process(
            pid=51, command="git", cwd=str(self.base), args=args,
            paths=tuple(str(path) for path in (worktrees / "session", worktrees, self.repo / ".claude", self.repo)))
        with patch.object(mq.disk, "census", return_value=[daemon]):
            before, after, main, said = self.land()
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        near = {"a working directory in it": mq.disk.Process(pid=52, command="Python", cwd=str(self.repo / "scripts")),
                "an open file in it": mq.disk.Process(pid=53, command="git", paths=(str(self.repo / ".claude" / "settings.json"),)),
                "its src open": mq.disk.Process(pid=54, command="git", paths=(str(self.repo / "src"),)),
                "arguments naming it": mq.disk.Process(pid=55, command="git", args=f"git fsmonitor--daemon run {self.repo}/scripts/qk")}
        (self.repo / ".claude" / "settings.json").write_text("{}\n")
        for name, process in near.items():
            with self.subTest(name), patch.object(mq.disk, "census", return_value=[daemon, process]):
                before, after, main, said = self.land()
                self.assertEqual(after, before)
                self.assertIn(f"left {self.repo} as it is: {mq.IN_USE}: PID {process.pid}", said)

    def test_a_signed_launcher_does_not_hold_it_back(self):
        """historical issue 374, #384: a LaunchAgent's launcher names the shared checkout's src/python in its
        arguments and waits on the worker it spawned; it runs nothing from the checkout, so neither the worker's own
        launcher nor another queue's holds it back, while the worker it started counts by its own arguments."""
        queue = mq.Queue(self.repo)
        own, other = launcher_process(4242, queue, self.repo), launcher_process(4343, queue, self.repo)
        self.assertEqual([how for _, how, _ in mq.disk.runners([own], self.repo)], ["argument"],
                         "the fixture's launcher is one the census counts by its arguments")
        with under_launcher([own, other]) as checked:
            before, after, main, said = self.land()
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        self.assertIn(LAUNCHER_APP, checked)
        # The negative controls: an unsigned launcher, a worker still running from the checkout that a launcher
        # started, and a process that runs from the checkout beside the launchers each still hold it back.
        runner = mq.disk.Process(pid=4444, command="Python", cwd=str(self.repo / "scripts"))
        worker = mq.disk.Process(pid=4545, command="python3", cwd=str(self.repo),
                                 args=" ".join(queue.command(self.repo, if_waiting=True)))
        cases = {"unsigned": ([own], False, f"PID 4242 ({mq.LAUNCHER_PROGRAM}), argument {self.repo}/src/python"),
                 "its worker": ([own, worker], True, f"PID 4545 (python3), argument {self.repo}/src/python"),
                 "a run from it": ([own, other, runner], True, "PID 4444 (Python), working directory")}
        for name, (processes, verified, why) in cases.items():
            with self.subTest(name), under_launcher(processes, verified):
                before, after, main, said = self.land()
                self.assertEqual(after, before)
                self.assertIn(f"left {self.repo} as it is: {mq.IN_USE}: ", said)
                self.assertIn(why, said)
                if verified: self.assertNotIn(f"({mq.LAUNCHER_PROGRAM})", said)

    def test_a_projects_queue_leaves_the_toolkits_checkout_alone(self):
        with patch.object(mq, "TOOLKIT_ROOT", ROOT):
            before, after, main, said = self.land()
        self.assertEqual(after, before)
        self.assertNotIn("fast-forwarded", said)
        self.assertNotIn("as it is:", said)

    def test_a_worker_and_apple_shim_using_a_toolkit_copy_do_not_hold_the_shared_checkout(self):
        copy = self.base / "queuekeeper-workers" / "consumer" / self.repo.name
        copy.parent.mkdir(parents=True)
        run(self.repo, "git", "worktree", "add", "-q", "--detach", str(copy), "origin/main")
        pinned = run(copy, "git", "rev-parse", "HEAD")
        consumer = self.base / "consumer"
        consumer.mkdir()
        shim_path = Path("plugins/apple/src/queuekeeper_apple/_shims/xcodebuild")

        def worker(toolkit):
            command = mq.Queue(self.repo).command(toolkit)
            command[-1] = str(consumer)
            return mq.disk.Process(pid=42, command="Python", cwd=str(consumer), args=" ".join(command))

        def shim(toolkit):
            return mq.disk.Process(pid=43, command="Python", cwd=str(consumer),
                                   args=f"python3 {toolkit / shim_path}")

        with patch.object(mq.disk, "census", return_value=[worker(copy), shim(copy)]):
            before, after, main, said = self.land()
        self.assertNotEqual(before, main)
        self.assertEqual(after, main)
        self.assertEqual(run(copy, "git", "rev-parse", "HEAD"), pinned)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)

        # Either process is enough to hold the checkout when only its toolkit path changes. (A real wrapper from the
        # checkout records itself as pinned while its build runs; see the test after this one.)
        cases = (([worker(self.repo), shim(copy)], 42), ([worker(copy), shim(self.repo)], 43))
        for processes, holder in cases:
            with self.subTest(holder=holder), patch.object(mq.disk, "census", return_value=processes):
                before, after, main, said = self.land()
                self.assertNotEqual(before, main)
                self.assertEqual(after, before)
                self.assertIn(f"{mq.IN_USE}: PID {holder} (Python), argument ", said)

    def test_another_projects_build_through_the_checkouts_apple_wrapper_does_not_hold_it_back(self):
        """vocaro/queuekeeper#159: on 2026-11-17 the shared checkout stayed behind for other projects' builds alone,
        each run through its `_shims/xcodebuild`. A real wrapper from the checkout, its build running, is pinned there
        and passed over; with its record gone, the same process holds the checkout back."""
        import queuekeeper_apple
        package = Path(queuekeeper_apple.__file__).parent
        shutil.copytree(package, self.repo / "plugins/apple/src/queuekeeper_apple",
                        ignore=shutil.ignore_patterns("__pycache__"))
        with (self.repo / ".git/info/exclude").open("a") as exclude: exclude.write("plugins/\n")
        tools, project = self.base / "tools", self.base / "other-project"
        tools.mkdir()
        project.mkdir()
        host_isolation.executable(tools / "xcodebuild", "#!/bin/sh\nexec sleep 300\n")
        wrapper = self.repo / "plugins/apple/src/queuekeeper_apple/_shims/xcodebuild"
        build = subprocess.Popen([sys.executable, str(wrapper), "build"], cwd=project, start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 env={**os.environ, "PATH": os.pathsep.join([str(tools), os.environ.get("PATH", "")])})
        self.addCleanup(lambda: build.poll() is None and os.killpg(build.pid, signal.SIGKILL))
        record = mq.restartable.folder(self.repo) / f"{build.pid}.json"
        deadline = time.monotonic() + stretched(30)
        while not record.exists():
            self.assertLess(time.monotonic(), deadline, "the wrapper never recorded its build")
            self.assertIsNone(build.poll(), "the wrapper ended")
            time.sleep(0.05)
        before, after, main, said = self.land()
        self.assertNotEqual(before, main)
        self.assertEqual(after, main)
        self.assertIn(f"fast-forwarded {self.repo} from {before[:12]} to {main[:12]}", said)
        record.unlink()
        before, after, main, said = self.land()
        self.assertEqual(after, before)
        self.assertRegex(said, rf"{mq.IN_USE}: PID {build.pid} \([\w.]+\), argument \S*/_shims/xcodebuild")


# What git prints, over HTTPS and SSH, when it did not reach GitHub.
UNREACHED = {
    "https name": "fatal: unable to access 'https://github.com/vocaro/queuekeeper.git/': Could not resolve host: "
                  "github.com",
    "ssh name": "ssh: Could not resolve hostname github.com: nodename nor servname provided, or not known\n"
                "fatal: Could not read from remote repository.\n\nPlease make sure you have the correct access rights",
    "https refused": "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to github.com port 443 "
                     "after 2 ms: Couldn't connect to server",
    "ssh refused": "ssh: connect to host github.com port 22: Connection refused\nfatal: Could not read from remote "
                   "repository.",
    "https timeout": "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to github.com port 443 "
                     "after 75003 ms: Operation timed out",
    "ssh timeout": "ssh: connect to host github.com port 22: Operation timed out\nfatal: Could not read from remote "
                   "repository.",
    "https reset": "error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: early EOF",
    "ssh dropped": "Connection closed by 140.82.112.4 port 22\nfatal: the remote end hung up unexpectedly",
}


# What git says of a fetch whose ref another fetch moved meanwhile, as it held a queue (vocaro/queuekeeper#434).
LOST_RACE = ("error: cannot lock ref 'refs/remotes/origin/main': is at ba30714d8c9afe8deb1d1aedf1db8562639d24c7 but "
             "expected 74ef6b4ab71a826bb342d3ced617ad0902c2f9cd\nFrom github.com:example/example-project\n"
             " ! 74ef6b4a..ba30714d  main       -> origin/main  (unable to update local ref)")


class Unreachable(Fixture):
    """A fetch or push that did not reach the remote is tried again with a backoff, and holds only when it keeps
    failing; one the remote refused holds at once."""
    def test_what_did_not_reach_the_remote_is_told_from_a_refusal(self):
        for name, said in UNREACHED.items():
            with self.subTest(name): self.assertTrue(mq.unreached(said))
        for name, said in REFUSED.items():
            with self.subTest(name): self.assertFalse(mq.unreached(said))

    def test_a_fetch_that_did_not_reach_the_remote_is_tried_again(self):
        # Exercise every transport error through the same fetch the worker uses. One round also
        # checks that a recovered fetch lets the worker gate and land the entry.
        for name, said in UNREACHED.items():
            with self.subTest(name), self.remote_says(said, {1, 2}) as (fetches, slept):
                self.assertTrue(mq.fetch_main(self.repo, say=lambda _: None))
                self.assertEqual(len(fetches), 3)
                self.assertEqual(slept, list(mq.BACKOFF[:2]))

        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch("builtins.print"), self.remote_says(UNREACHED["ssh name"], {1, 2}) as (_, slept):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), 1)
        self.assertEqual(slept, list(mq.BACKOFF[:2]))

    def test_a_fetch_that_loses_a_ref_race_every_time_holds_with_gits_message(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says(LOST_RACE, range(1, 999)) as (fetches, slept), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((len(fetches), slept), (len(mq.RACE_WAITS) + 1, list(mq.RACE_WAITS)))
        held = mq.Queue(self.repo).held()
        self.assertTrue(held.startswith("for a session, not the owner: `git fetch"), held)
        self.assertIn(f"exited 128 {len(mq.RACE_WAITS) + 1} times: {LOST_RACE}", held)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertEqual(self.gates(), 0)

    def test_an_unreachable_remote_and_a_lost_race_each_keep_their_own_tries(self):
        real, slept = mq.git, []
        said = [LOST_RACE, UNREACHED["ssh name"], LOST_RACE, UNREACHED["ssh name"]]
        def git(directory, *arguments, **options):
            if arguments[0] == "fetch" and said:
                return subprocess.CompletedProcess(["git", *arguments], 1, "", said.pop(0))
            return real(directory, *arguments, **options)
        with patch.object(mq, "git", git), patch.object(mq, "pause", slept.append):
            self.assertTrue(mq.fetch_main(self.repo, say=lambda _: None))
        self.assertEqual(slept, [mq.RACE_WAITS[0], mq.BACKOFF[0], mq.RACE_WAITS[1], mq.BACKOFF[1]])

    def test_only_a_fetchs_own_lost_race_is_tried_again(self):
        """Not a push's, nor the remote's words, nor another reason a ref could not be locked."""
        refused = f"error: cannot lock ref '{mq.MAIN}': "
        for command, said in (("push", LOST_RACE), ("fetch", f"remote: {LOST_RACE}"),
                              ("fetch", f"{refused}reference already exists"),
                              ("fetch", f"{refused}Unable to create '/x/.git/{mq.MAIN}.lock': File exists."),
                              ("fetch", f"{refused}'{mq.MAIN}/inside' exists; cannot create '{mq.MAIN}'")):
            with self.subTest(command=command, said=said), \
                    self.remote_says(said, range(1, 999), command) as (calls, slept):
                mq.reach(self.repo, command, "origin")
                self.assertEqual((len(calls), slept), (1, []))

    def test_a_passed_gate_survives_an_outage_at_the_fetch_before_the_push(self):
        """The case of 2026-11-02: the round's own fetch worked, the push's did not, for a while."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says(UNREACHED["https name"], {2, 3, 4}) as (fetches, slept): self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("a", self.main_files())
        self.assertEqual(self.gates(), 1)
        self.assertEqual(slept, list(mq.BACKOFF[:3]))

    def test_a_push_that_did_not_reach_the_remote_is_pushed_again(self):
        for name in ("https refused", "ssh timeout"):
            with self.subTest(name):
                self.commit(name.replace(" ", "-"), name.replace(" ", "-"))
                [identifier] = self.add(name.replace(" ", "-"))
                with patch("builtins.print"), self.remote_says(UNREACHED[name], {1}, "push") as (pushes, slept):
                    self.work()
                self.assertEqual(self.state(identifier)["state"], "landed")
                self.assertEqual(len(pushes), 2)

    def test_a_remote_that_stays_out_of_reach_holds_after_the_last_backoff_of_the_last_try(self):
        """Each round's fetch gets its backoff, and the round its tries (HoldKinds); then it holds."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says(UNREACHED["https name"], range(1, 999)) as (fetches, slept), patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(identifier)["state"], "queued")
        rounds = len(mq.CLEARING_WAITS) + 1
        self.assertEqual((len(fetches), slept.count(mq.BACKOFF[-1])), (rounds * (len(mq.BACKOFF) + 1), rounds))
        self.assertIn(f"{len(mq.BACKOFF) + 1} times", mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), 0)

    def test_a_fetch_or_push_the_remote_refused_holds_at_once(self):
        """Repository access errors hold. Credential backoff and ref rejection have their own tests."""
        for command in ("fetch", "push"):
            for name, said in REFUSED.items():
                if command == "push" and (mq.AUTHENTICATION.search(said) or mq.REJECTED_MAIN.search(said)): continue
                with self.subTest(command=command, refusal=name):
                    with contextlib.suppress(OSError): mq.Queue(self.repo).hold_file.unlink()
                    branch = f"{command}-{name}".replace(" ", "-")
                    self.commit(branch, branch)
                    [identifier] = self.add(branch)
                    with patch("builtins.print"), self.remote_says(said, {1}, command) as (calls, slept):
                        self.assertEqual(self.work(), 1)
                    self.assertEqual(self.state(identifier)["state"], "queued" if command == "fetch" else "passed")
                    self.assertEqual((len(calls), slept), (1, []))
                    self.assertIn(said.splitlines()[-1], mq.Queue(self.repo).held())
                    mq.remove(mq.Queue(self.repo), identifier, quiet=True)

    def test_land_tries_its_fetch_again_and_fails_on_a_refusal(self):
        self.commit("a", "a")
        with patch.object(mq.Queue, "start"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            with self.remote_says(UNREACHED["ssh dropped"], {1}) as (fetches, slept):
                self.assertIsNotNone(mq.add(self.repo, "a"))
            self.assertIn("did not reach the remote", said.getvalue())
            self.assertEqual(slept, [mq.BACKOFF[0]])
            self.commit("b", "b")
            with self.remote_says(REFUSED["ssh key"], {1}) as (fetches, slept):
                with self.assertRaisesRegex(ValueError, "Permission denied"): mq.add(self.repo, "b")
            self.assertEqual((len(fetches), slept), (1, []))


class SignedLauncher(Fixture):
    def arguments(self, *words):
        parser = argparse.ArgumentParser()
        mq.add_arguments(parser)
        return parser.parse_args(words)

    def registered(self, queue):
        directory = self.base / "Library" / "LaunchAgents"
        directory.mkdir(parents=True)
        (directory / f"{queue.launcher_label()}.plist").touch()

    def test_a_registered_launcher_is_started_instead_of_the_session_worker(self):
        self.commit("a", "a")
        self.add("a")
        queue = mq.Queue(self.repo)
        self.registered(queue)
        with patch.object(mq.Path, "home", return_value=self.base), patch.object(mq.sys, "platform", "darwin"), \
                patch.object(mq.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as request, \
                patch.object(mq.subprocess, "Popen") as detached:
            queue.start()
        request.assert_called_once_with([mq.LAUNCHCTL, "kickstart", f"gui/{os.getuid()}/{queue.launcher_label()}"],
                                        capture_output=True, text=True, timeout=10)
        detached.assert_not_called()

    def test_a_rejected_launcher_start_falls_back_and_records_the_reason(self):
        self.commit("a", "a")
        self.add("a")
        queue = mq.Queue(self.repo)
        self.registered(queue)
        refusal = SimpleNamespace(returncode=1, stderr="service is unavailable")
        with patch.object(mq.Path, "home", return_value=self.base), patch.object(mq.sys, "platform", "darwin"), \
                patch.object(mq.subprocess, "run", return_value=refusal), patch.object(mq, "environment", return_value={}), \
                patch.object(mq.subprocess, "Popen") as detached, patch.object(mq.threading, "Thread"):
            queue.start()
        detached.assert_called_once()
        self.assertTrue(detached.call_args.kwargs["start_new_session"])
        self.assertIn("service is unavailable", (queue.directory / "worker.log").read_text())

    def test_launcher_plist_uses_a_stable_checkout_and_an_idle_safe_command(self):
        queue = mq.Queue(self.repo)
        app = self.base / "Queue Launcher.app"
        executable = app / "Contents" / "MacOS" / mq.LAUNCHER_PROGRAM
        executable.parent.mkdir(parents=True)
        executable.touch()
        args = self.arguments("launcher-plist", str(app))
        stable = self.base / "stable-toolkit"
        output, told, verified, asked = io.StringIO(), io.StringIO(), [], []
        chosen = {"toolkit": str(stable), "copy": "copy", "shared": str(stable), "why": "the queue has no copy of the "
                  "toolkit yet"}

        def run_process(command, **options):
            if command[0] == "/usr/bin/codesign":
                verified.append((command, options))
                return SimpleNamespace(returncode=0)
            asked.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps(chosen), stderr="")

        with patch.object(mq.sys, "platform", "darwin"), patch.object(mq, "Queue", return_value=queue), \
                patch.object(mq, "text", return_value=str(stable / ".git")), \
                patch.object(mq.subprocess, "run", side_effect=run_process), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(told):
            self.assertEqual(mq.main(self.repo, args), 0)
        self.assertEqual(verified, [(["/usr/bin/codesign", "--verify", "--strict",
                                      f'-R=anchor apple generic and identifier "{mq.LAUNCHER_BUNDLE}"', str(app)],
                                     {"capture_output": True, "text": True, "timeout": 10})])
        agent = plistlib.loads(output.getvalue().encode())
        self.assertEqual(agent["Label"], queue.launcher_label())
        self.assertEqual(agent["AssociatedBundleIdentifiers"], [mq.LAUNCHER_BUNDLE])
        # By default it starts the worker from the queue's copy of the toolkit, the shared checkout its fallback.
        self.assertEqual(agent["ProgramArguments"], [
            str(executable), sys.executable, "-c", mq.LAUNCHER_SCRIPT,
            str(queue.home / f"{queue.main_checkout.name}-toolkit"),
            str(stable), str(queue.directory / "launcher-toolkit"), str(queue.main_checkout), "--if-waiting"])
        # And the command says what it would start from now, by asking the agent's own command.
        self.assertEqual(asked, [[*agent["ProgramArguments"][1:], "--which"]])
        self.assertEqual(told.getvalue(), f"this LaunchAgent starts the worker from {stable}, since the queue has no "
                                          "copy of the toolkit yet\n")
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["StartInterval"], mq.LAUNCHER_INTERVAL)
        self.assertNotIn("QUEUEKEEPER_ROOT", agent["EnvironmentVariables"])

    def test_an_explicit_toolkit_boots_the_signed_worker_without_the_shared_source(self):
        shared = self.base / "shared-toolkit"
        pinned = self.base / "pinned-toolkit"
        package = shared / "src/python/queuekeeper"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "merge_queue.py").touch()
        (package / "cli.py").write_text(
            "import json, os\n"
            "def main(args): print(json.dumps([__file__, os.environ['QUEUEKEEPER_ROOT'], args]))\n")
        (shared / "bin").mkdir()
        (shared / "bin/qk").touch()
        run(shared, "git", "init", "-q")
        run(shared, "git", "add", ".")
        run(shared, "git", "commit", "-qm", "Toolkit")
        run(shared, "git", "worktree", "add", "-q", "--detach", str(pinned))
        (package / "cli.py").write_text("raise ImportError('broken shared bootstrap')\n")

        app = self.base / "Queue Launcher.app"
        executable = app / "Contents" / "MacOS" / mq.LAUNCHER_PROGRAM
        executable.parent.mkdir(parents=True)
        executable.touch()
        output = io.StringIO()
        run_process = subprocess.run

        def verify_app(command, **options):
            if command[0] == "/usr/bin/codesign": return SimpleNamespace(returncode=0)
            return run_process(command, **options)

        with patch.object(mq.subprocess, "run", side_effect=verify_app), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()) as told:
            args = self.arguments("launcher-plist", str(app), "--toolkit-root", str(pinned))
            self.assertEqual(mq.main(self.repo, args), 0)
            self.assertEqual(told.getvalue(), f"this LaunchAgent starts the worker from {pinned.resolve()}, pinned by "
                                              "--toolkit-root\n")
            queue = mq.Queue(self.repo)
            with self.assertRaisesRegex(ValueError, "uncommitted changes"):
                queue.launcher_plist(app, toolkit_root=shared)
            with self.assertRaisesRegex(ValueError, "not a Queuekeeper checkout root"):
                queue.launcher_plist(app, toolkit_root=self.base / "missing")

        agent = plistlib.loads(output.getvalue().encode())
        command = agent["ProgramArguments"][1:]
        environment = host_isolation.reduced(agent["EnvironmentVariables"], PYTHONPATH=str(shared / "src/python"))
        options = {"env": environment, "capture_output": True, "text": True, "timeout": stretched(30)}
        result = subprocess.run(command, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = pinned.resolve() / "src/python/queuekeeper/cli.py"
        self.assertEqual(json.loads(result.stdout), [str(source), str(pinned.resolve()),
                                                   ["--project", str(self.repo), "queue", "run", "--if-waiting"]])

        source.unlink()
        result = subprocess.run(command, **options)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.strip(), f"queuekeeper: pinned toolkit is missing at {pinned.resolve()}")

    def test_the_default_launcher_starts_the_worker_from_the_copy_and_falls_back_to_the_shared_checkout(self):
        """vocaro/queuekeeper#179: the default LaunchAgent's command chooses at each start, replacing itself with a
        worker whose arguments name only the toolkit it chose, and says in worker.log why when the choice changes."""
        shared = (self.base / "shared-toolkit").resolve()
        copy = self.base.resolve() / "queuekeeper-workers/project/shared-toolkit"
        package = shared / "src/python/queuekeeper"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "merge_queue.py").touch()
        (package / "cli.py").write_text(
            "import json, sys\n"
            "def main(args): print(json.dumps([__file__, sys.argv[1:], args]))\n")
        (shared / ".gitignore").write_text("__pycache__/\n")
        run(shared, "git", "init", "-q")
        run(shared, "git", "add", ".")
        run(shared, "git", "commit", "-qm", "Toolkit")
        record = self.base / "launcher-toolkit"
        command = [sys.executable, "-c", mq.LAUNCHER_SCRIPT, str(copy), str(shared), str(record), str(self.repo),
                   "--if-waiting"]
        options = {"env": host_isolation.reduced(PATH=os.environ["PATH"]), "capture_output": True, "text": True,
                   "timeout": stretched(60)}

        def started():
            result = subprocess.run(command, **options)
            self.assertEqual(result.returncode, 0, result.stderr)
            source, words, args = json.loads(result.stdout)
            self.assertEqual(args, ["--project", str(self.repo), "queue", "run", "--if-waiting"])
            return Path(source).parents[3], words, result.stderr

        # Before the queue's first round there is no copy: the shared checkout, and the log says why, once.
        toolkit, words, said = started()
        self.assertEqual(toolkit, shared)
        self.assertEqual(said, f"queue: the signed launcher starts the worker from {shared}, since the queue has no "
                               "copy of the toolkit yet\n")
        self.assertEqual(started()[2], "")
        # Once there, the copy, whose worker names it alone, so that it never holds back the shared checkout.
        run(shared, "git", "worktree", "add", "-q", "--detach", str(copy))
        toolkit, words, said = started()
        self.assertEqual((toolkit, words), (copy, [str(copy / "src/python"), str(self.repo), "--if-waiting"]))
        self.assertEqual(said, f"queue: the signed launcher starts the worker from the queue's copy of the toolkit "
                               f"at {copy}\n")
        self.assertEqual(started()[2], "")
        # A shared checkout with an edit in progress does not matter, as nothing imports it.
        (package / "cli.py").write_text("raise ImportError('an edit in progress')\n")
        self.assertEqual(started()[:2], (copy, words))
        # A copy that does not import, or has changes, is not used, and the log says why.
        copied = copy / "src/python/queuekeeper/cli.py"
        kept = copied.read_text()
        (package / "cli.py").write_text(kept)
        copied.write_text("raise ImportError('broken copy')\n")
        toolkit, _, said = started()
        self.assertEqual(toolkit, shared)
        self.assertEqual(said, f"queue: the signed launcher starts the worker from {shared}, since its copy at {copy} "
                               "has uncommitted changes\n")
        run(copy, "git", "commit", "-qam", "Break the copy")
        toolkit, _, said = started()
        self.assertEqual(toolkit, shared)
        self.assertEqual(said, f"queue: the signed launcher starts the worker from {shared}, since its copy at {copy} "
                               "does not import: ImportError: broken copy\n")
        # What doctor and launcher-plist read: the same command's own choice, from the agent.
        agent = {"ProgramArguments": ["QueueLauncher", *command], "EnvironmentVariables": {}}
        self.assertEqual(mq.Queue(self.repo).launcher_loads(agent), {
            "toolkit": str(shared), "how": "shared", "why": f"its copy at {copy} does not import: ImportError: broken copy"})
        copied.write_text(kept)
        run(copy, "git", "commit", "-qam", "Mend the copy")
        self.assertEqual(mq.Queue(self.repo).launcher_loads(agent), {"toolkit": str(copy), "how": "copy", "why": None})
        self.assertEqual(mq.launcher_words(mq.Queue(self.repo).launcher_loads(agent)),
                         f"the signed launcher starts the worker from the queue's copy of the toolkit at {copy}")

    def test_a_plist_made_before_the_default_keeps_the_shared_checkout_and_says_so(self):
        """An installed LaunchAgent made before vocaro/queuekeeper#179 runs as it did, and doctor says it names the
        shared checkout, and how to move it to the copy."""
        shared = self.base / "shared-toolkit"
        queue = mq.Queue(self.repo)
        older = {"ProgramArguments": ["QueueLauncher", *queue.command(shared, if_waiting=True)],
                 "EnvironmentVariables": {"PATH": "/usr/bin"}}
        loads = queue.launcher_loads(older)
        self.assertEqual((loads["toolkit"], loads["how"]), (str(shared), "shared"))
        self.assertIn("make it again with `qk queue launcher-plist`", mq.launcher_words(loads))
        pinned = {**older, "EnvironmentVariables": {"QUEUEKEEPER_ROOT": str(shared)}}
        self.assertEqual(queue.launcher_loads(pinned), {"toolkit": str(shared), "how": "pinned", "why": None})
        with patch.object(mq.Path, "home", return_value=self.base): self.assertIsNone(queue.launcher_loads())

    def test_agent_entry_does_nothing_for_an_empty_held_or_running_queue(self):
        queue = mq.Queue(self.repo)
        args = self.arguments("run", "--if-waiting")
        with patch.object(mq.remote, "stop_dead_dispatches") as recover:
            self.assertEqual(mq.main(self.repo, args), 0)
            self.commit("a", "a")
            identifier, = self.add("a")
            queue.mark([queue.read(identifier)], mq.TESTING)
            queue.hold_file.write_text("held for this test")
            self.assertEqual(mq.main(self.repo, args), 0)
            self.assertEqual(queue.hold_file.read_text(), "held for this test")
            self.assertEqual(self.state(identifier)["state"], mq.TESTING)
            queue.hold_file.unlink()
            with queue.worker() as free:
                self.assertTrue(free)
                self.assertEqual(mq.main(self.repo, args), 0)
        recover.assert_not_called()
        self.assertEqual(self.gates(), 0)

    def test_agent_entry_drains_queued_and_interrupted_entries_after_restart(self):
        self.commit("a", "a")
        self.commit("b", "b")
        interrupted, waiting = self.add("a", "b")
        queue = mq.Queue(self.repo)
        # The earlier worker left the first entry testing. No process holds the worker lock.
        queue.mark([queue.read(interrupted)], mq.TESTING)
        args = self.arguments("run", "--if-waiting")
        self.assertEqual(mq.main(self.repo, args), 0)
        self.assertEqual([self.state(identifier)["state"] for identifier in (interrupted, waiting)],
                         [mq.LANDED, mq.LANDED])
        self.assertLessEqual({"a", "b"}, self.main_files())
        self.assertEqual(self.gates(), 1)


class LostLocalNetwork(Fixture):
    """A worker whose process macOS denies the local network, as once the session that started it ends, exits before a
    round, holding nothing, rather than gate everything on this Mac."""
    LOST = "macOS holds itself responsible for this process (PID 1), a Python with no app of its own"

    def test_a_worker_that_lost_the_local_network_exits_holding_nothing_before_a_gate(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with farm_fixture.only("fake-mac"), \
                patch.object(mq.remote, "local_network_lost", return_value=self.LOST), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), 0)
        self.assertIn("exits, holding nothing, since this worker cannot reach another Mac: " + self.LOST,
                      said.getvalue())
        self.assertFalse(mq.Queue(self.repo).working())
        # The next worker, a live session's, lands it.
        with farm_fixture.only("fake-mac"), \
                patch.object(mq.remote, "local_network_lost", return_value=None), patch("builtins.print"):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")

    @contextlib.contextmanager
    def losing_access_at_the_gate(self, status):
        """Access is there at the round's check and gone once the gate's lane ran: the lane's qk run, whose
        environment is kept, exits status without running anything, as a real one that found NoLocalNetwork does
        (cli's run; test_remote_unreachable's RemoteUnreachableTests). Yields the environments of those runs."""
        real, ran = mq.processes.run, []
        def lane(command, *arguments, **options):
            if command[:3] != ["python3", "scripts/qk", "run"]: return real(command, *arguments, **options)
            ran.append(options["env"])
            return status
        with farm_fixture.only("fake-mac"), \
                patch.object(mq.remote, "local_network_lost", side_effect=lambda: self.LOST if ran else None), \
                patch.object(mq.processes, "run", lane):
            yield ran

    def test_a_gate_whose_lane_lost_the_local_network_exits_holding_nothing_and_counts_no_run(self):
        """historical issue 300: as before a round (#282), not a no-verdict run toward queue.noVerdictRuns."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.losing_access_at_the_gate(mq.remote.LOST_ACCESS) as ran, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(len(ran), 1)
        self.assertEqual(ran[0][mq.remote.QUEUE_GATE], "1")
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertEqual(self.gates(), 0)
        self.assertIn("exits, holding nothing, since this worker cannot reach another Mac: " + self.LOST, said.getvalue())
        self.assertNotIn("of at most", said.getvalue())
        self.assertFalse(mq.Queue(self.repo).working())
        # The next worker, a live session's, lands it.
        with farm_fixture.only("fake-mac"), \
                patch.object(mq.remote, "local_network_lost", return_value=None), patch("builtins.print"):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_a_worker_whose_farm_is_reached_over_a_vpn_keeps_working(self):
        """#660: the denial has no part in reaching a Mac over a VPN, so the worker has nothing to exit for."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        with farm_fixture.only("fake-mac"), farm_fixture.routes({"fake-mac": farm_fixture.VPN}), \
                patch.object(mq.remote, "local_network_lost", return_value=self.LOST), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertNotIn(self.LOST, said.getvalue())

    def test_a_worker_with_a_farm_mac_on_this_network_exits_though_another_is_reached_over_a_vpn(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        ways = {"fake-vpn": farm_fixture.VPN, "fake-mac": farm_fixture.DIRECT}
        with farm_fixture.only(*ways), farm_fixture.routes(ways), \
                patch.object(mq.remote, "local_network_lost", return_value=self.LOST), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "queued")
        self.assertEqual(self.gates(), 0)
        self.assertIn(self.LOST, said.getvalue())

    def test_a_worker_with_no_farm_mac_never_asks(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with patch.object(mq.remote, "local_network_lost", return_value=self.LOST) as asked, patch("builtins.print"):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        asked.assert_not_called()


class Killed(BaseException):
    """The worker's death at a point, which nothing in the worker catches, as SIGKILL leaves nothing to."""


class PublicationUnverified(Fixture):
    """A push cut off before its answer came, by the worker's death, a timeout or a dropped connection, may have
    landed: its entries keep the push (publishing), publication-unverified, until a fetch of origin/main says, and
    the next round lands what main holds without pushing or gating it again, and pushes the rest."""
    def pushes(self, then=None, calls=None):
        """git with each push run as then says: "before" dies before it runs, "after" dies once it went through,
        "timeout" times out once it went through, "timeout-unsent" times out without it; None runs it. calls, the
        pushes made, numbered from 1, that then applies to (every push when None); seen gets each push made."""
        real, seen = mq.git, []
        def git(directory, *arguments, **options):
            if not arguments or arguments[0] != "push": return real(directory, *arguments, **options)
            seen.append(arguments)
            if then is None or (calls is not None and len(seen) not in calls):
                return real(directory, *arguments, **options)
            if then in ("after", "timeout"): self.assertEqual(real(directory, *arguments, **options).returncode, 0)
            if then.startswith("timeout"): raise subprocess.TimeoutExpired(["git", *arguments], mq.GIT_TIMEOUT)
            raise Killed(then)
        return patch.object(mq, "git", git), seen

    def die(self, then, *branches):
        """Queue branches and run a worker that dies at then of its push (pushes)."""
        ids = self.add(*branches)
        dying, _ = self.pushes(then)
        with dying, patch("builtins.print"), self.assertRaises(Killed): self.work()
        return ids

    def restart(self):
        """The next worker, with the pushes it makes."""
        counting, seen = self.pushes()
        with counting, patch("builtins.print"): self.assertEqual(self.work(), 0)
        return seen

    def origin_main(self):
        run(self.repo, "git", "fetch", "-q", "origin")
        return run(self.repo, "git", "rev-parse", "origin/main")

    def move_main(self, name="later"):
        """Another landing on top of origin/main, by a file the gate's lane reads."""
        self.commit(name, name)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def reconciled(self):
        return [event for event in mq.events.read(mq.Queue(self.repo).directory, None, ())
                if event.get("kind") == "batch.pushed" and event.get("reconciled")]

    def test_a_worker_killed_before_its_push_leaves_it_unverified_and_the_next_pushes_it(self):
        self.commit("a", "a")
        [identifier] = self.die("before", "a")
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "passed")
        head = entry["passed"]["head"]
        self.assertEqual([attempt["head"] for attempt in entry["publishing"]["attempts"]], [head])
        self.assertNotEqual(self.origin_main(), head)
        result = agent_results.lookup(mq.Queue(self.repo), identifier)
        self.assertEqual(result["publication"], {"status": "unverified", "heads": [head]})
        self.assertEqual(result["recovery"]["reasonCode"], "publication-unverified")
        self.assertIn("publication-unverified", mq.describe(entry))
        self.assertEqual(len(self.restart()), 1)
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", head))
        self.assertNotIn("publishing", entry)
        self.assertEqual(self.origin_main(), head)
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.reconciled(), [])

    def test_a_rejected_last_attempt_does_not_send_back_a_push_origin_already_took(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        real = mq.git
        pushed = []

        def git(directory, *arguments, **options):
            if not arguments or arguments[0] != "push": return real(directory, *arguments, **options)
            pushed.append(arguments)
            if len(pushed) == 1:
                self.assertEqual(real(directory, *arguments, **options).returncode, 0)
                return subprocess.CompletedProcess(arguments, 1, "", UNREACHED["ssh dropped"])
            return subprocess.CompletedProcess(arguments, 1, "", REFUSED["rejected"])

        with patch.object(mq, "git", git), patch.object(mq, "pause"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(len(pushed), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_rejected_retry_keeps_an_earlier_unanswered_push_until_it_reconciles(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        real = mq.git
        attempted = []

        def git(directory, *arguments, **options):
            if not arguments or arguments[0] != "push": return real(directory, *arguments, **options)
            attempted.append(arguments)
            said = UNREACHED["ssh dropped"] if len(attempted) == 1 else REFUSED["rejected"]
            return subprocess.CompletedProcess(arguments, 1, "", said)

        queue = mq.Queue(self.repo)
        with patch.object(mq, "git", git), patch.object(mq, "pause"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        entry = self.state(identifier)
        head = entry["passed"]["head"]
        self.assertTrue(any(attempt.get("unanswered") for marked in entry["pushedBefore"]
                            for attempt in marked["attempts"]))
        self.assertEqual(entry["state"], "passed")
        result = agent_results.lookup(queue, identifier)
        self.assertEqual(result["recovery"]["reasonCode"], "publication-unverified")
        self.assertEqual(result["publication"], {"status": "unverified", "heads": [head]})
        self.assertIn("an earlier push may still land", queue.held())
        run(self.repo, "git", "push", "-q", "origin", f"{head}:refs/heads/main")
        queue.hold_file.unlink()
        self.assertEqual(self.restart(), [])
        self.assertEqual(self.state(identifier)["landedAs"], head)

    def test_a_hook_refusal_preserves_unanswered_history_from_another_worker(self):
        self.commit("a", "a")
        [identifier] = self.die("before", "a")
        queue = mq.Queue(self.repo)
        hook = self.repo / ".git/hooks/pre-push"
        host_isolation.executable(hook, "#!/bin/sh\nexit 1\n")
        with patch.object(mq, "pause"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "passed")
        [kept] = entry["pushedBefore"]
        head = entry["passed"]["head"]
        self.assertEqual(kept["attempts"][0]["head"], head)
        self.assertNotIn("publishing", entry)
        self.assertEqual(agent_results.lookup(queue, identifier)["publication"],
                         {"status": "unverified", "heads": [head]})

    def test_a_worker_killed_after_its_push_went_through_lands_it_without_pushing_again(self):
        self.commit("a", "a")
        with patch.object(mq, "gate_toolkit", return_value="b" * 40):
            [identifier] = self.die("after", "a")
        unverified = self.state(identifier)
        head = unverified["passed"]["head"]
        self.assertEqual(unverified["publishing"]["gateExecution"],
                         {"gate": {"testedRevision": head, "toolkitRevision": "b" * 40}})
        self.assertEqual(self.origin_main(), head)
        self.assertEqual(self.restart(), [])
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"], entry["landedTip"]), ("landed", head, head))
        self.assertEqual(entry["gatedOn"], entry["passed"]["base"])
        self.assertEqual(entry["gateExecution"], unverified["publishing"]["gateExecution"])
        self.assertEqual(self.gates(), 1)
        [event] = self.reconciled()
        self.assertEqual((event["head"], event["entries"]), (head, [identifier]))

    def test_a_push_that_landed_before_main_moved_on_lands_without_a_gate_or_a_second_copy(self):
        """Main moved past the push by a file the lane reads, and by a change to the batch's own file, which a carry
        or a second gate would cherry-pick onto main again: the fetch finds the push in main's history instead."""
        self.commit("a", "a")
        [identifier] = self.die("after", "a")
        head = self.state(identifier)["passed"]["head"]
        self.commit("a", "edit", content="edited", start="origin/main")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.move_main()
        moved = self.origin_main()
        self.assertEqual(self.restart(), [])
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", head))
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.origin_main(), moved)
        self.assertEqual(run(self.repo, "git", "show", "origin/main:a"), "edited")

    def test_a_worker_killed_while_settling_the_batch_lands_the_rest(self):
        """The rest of the batch lands as the push that carried it, without a second gate, even once main moved on
        past that push: the batch that passed is no longer whole, and what main holds of the rest is no commit of its
        own there, so only the push's record (publishing) knows it."""
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        real, settled = mq.Queue.settle, []
        def settle(queue, entry, state, **fields):
            if settled: raise Killed("settling")
            settled.append(entry["id"])
            return real(queue, entry, state, **fields)
        with patch.object(mq.Queue, "settle", settle), patch("builtins.print"), self.assertRaises(Killed):
            self.work()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "passed"])
        head = self.state(ids[1])["passed"]["head"]
        self.move_main()
        moved = self.origin_main()
        self.assertEqual(self.restart(), [])
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed"])
        self.assertEqual(self.state(ids[1])["landedAs"], head)
        self.assertEqual([self.state(i)["landedTip"] for i in ids], [head, head])
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.origin_main(), moved)

    def test_a_worker_killed_mid_carry_pushes_the_whole_batch_that_passed(self):
        """A carry resets the checkout and picks the batch again; a worker that died between picks left part of it
        there, which the next worker must not push as what passed. Worker.settings leaves the checkout at the head
        that passed as well, and did so before push_passed reset it there itself, so the code before 3b82cbe624e9
        passes this test too: it guards both (vocaro/queuekeeper#265)."""
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        refusing, _ = self.pushes("before")
        with refusing, patch("builtins.print"), self.assertRaises(Killed): self.work()
        self.commit("records/note", "note")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        real, picked = mq.Worker.pick, []
        def pick(worker, entry, ahead=()):
            if picked: raise Killed("carrying")
            picked.append(entry["id"])
            return real(worker, entry, ahead)
        with patch.object(mq.Worker, "pick", pick), patch("builtins.print"), self.assertRaises(Killed): self.work()
        self.assertEqual(picked, [ids[0]])
        self.restart()
        self.assertEqual([self.state(i)["state"] for i in ids], ["landed", "landed"])
        self.assertLessEqual({"a", "b", "records"}, self.main_files())
        self.assertEqual(self.gates(), 1)

    def test_a_push_that_timed_out_after_landing_settles_on_the_rounds_next_try(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        timing_out, seen = self.pushes("timeout", calls={1})
        said = io.StringIO()
        with timing_out, patch.object(mq, "pause"), contextlib.redirect_stdout(said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(len(seen), 1)
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", self.origin_main()))
        self.assertIn("publication-unverified: the push of", said.getvalue())
        self.assertIn("pushed before its answer came", said.getvalue())
        self.assertEqual(len(self.reconciled()), 1)

    def test_a_push_that_timed_out_unsent_is_pushed_again_on_the_rounds_next_try(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        timing_out, seen = self.pushes("timeout-unsent", calls={1})
        with timing_out, patch.object(mq, "pause"), patch("builtins.print"): self.assertEqual(self.work(), 0)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.reconciled(), [])

    def test_pushes_that_never_answer_hold_as_unverified_until_a_fetch_settles_them(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        timing_out, _ = self.pushes("timeout-unsent")
        with timing_out, patch.object(mq, "pause"), patch("builtins.print"): self.assertEqual(self.work(), 1)
        held = mq.Queue(self.repo).held()
        self.assertIn("publication-unverified", held)
        self.assertTrue(held.endswith(f"which the resume pushes without gating again{HoldKinds.SESSION_RESUMES}"), held)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "passed")
        self.assertTrue(entry["publishing"]["unanswered"])
        result = agent_results.lookup(mq.Queue(self.repo), identifier)
        self.assertEqual(result["publication"]["status"], "unverified")
        self.assertEqual(result["recovery"]["reasonCode"], "publication-unverified")
        self.assertEqual(result["recovery"]["action"], "inspect-hold")
        mq.Queue(self.repo).hold_file.unlink()
        self.assertEqual(len(self.restart()), 1)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(self.gates(), 1)

    def test_a_dropped_connection_whose_push_landed_before_main_moved_lands_as_it_is(self):
        """The push went through and its answer was lost; by the retry main had moved on, so the retry is rejected,
        and the fetch after it finds the first push in main's history rather than carrying the batch over."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        real, seen = mq.git, []
        def git(directory, *arguments, **options):
            if arguments and arguments[0] == "push":
                seen.append(arguments)
                done = real(directory, *arguments, **options)
                if len(seen) == 1:
                    self.move_main()
                    hung_up = "fatal: the remote end hung up unexpectedly\n"
                    return subprocess.CompletedProcess(done.args, 128, "", hung_up)
                return done
            return real(directory, *arguments, **options)
        with patch.object(mq, "git", git), patch.object(mq, "pause"), patch("builtins.print"):
            self.assertEqual(self.work(), 0)
        self.assertEqual(len(seen), 2)
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", entry["passed"]["head"]))
        self.assertEqual(self.gates(), 1)

    def orphaned(self, script, *branches):
        """Queue branches and run a worker killed alone mid-push, its git push left running as an orphan, as SIGKILL
        to the worker's Python process leaves it, which launchd reaps once it ends: script, a shell command, runs
        before the push, which it skips by exec-ing something else. The ids and the orphan's record, its pid and
        start, which the test ends if it outlives the test."""
        ids = self.add(*branches)
        real, orphans = mq.git, []
        def git(directory, *arguments, **options):
            if not arguments or arguments[0] != "push": return real(directory, *arguments, **options)
            launched = subprocess.run(
                ["/bin/sh", "-c", f'({script}; exec git -C "$0" "$@") </dev/null >/dev/null 2>&1 & echo $!',
                 str(directory), *arguments], capture_output=True, text=True, check=True, env=mq.environment())
            pid = int(launched.stdout)
            orphans.append({"pid": pid, "start": mq.pushing_start(pid)})
            self.addCleanup(lambda orphan=orphans[-1]: mq.push_runs(orphan) and os.kill(orphan["pid"], signal.SIGKILL))
            options["started"](pid)
            raise Killed("mid-push")
        with patch.object(mq, "git", git), patch("builtins.print"), self.assertRaises(Killed): self.work()
        [orphan] = orphans
        self.assertTrue(mq.push_runs(orphan))
        return ids, orphan

    def test_a_push_that_outlives_its_killed_worker_is_waited_out_and_lands_without_a_second_push(self):
        """vocaro/queuekeeper#265: the dead worker's push lands seconds after the next worker starts. Its fetch
        must not say it did not land before it ends, or the next worker pushes the batch again over it."""
        self.commit("a", "a")
        [identifier], orphan = self.orphaned("sleep 3", "a")
        [attempt] = self.state(identifier)["publishing"]["attempts"]
        self.assertEqual((attempt["pid"], attempt["start"]), (orphan["pid"], orphan["start"]))
        self.assertEqual(self.restart(), [])
        self.assertFalse(mq.push_runs(orphan))
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", attempt["head"]))
        self.assertEqual(self.origin_main(), attempt["head"])
        self.assertEqual(self.gates(), 1)
        [event] = self.reconciled()
        self.assertEqual(event["head"], attempt["head"])

    def test_a_dead_workers_push_that_runs_past_its_timeout_is_ended_and_pushed_again(self):
        self.commit("a", "a")
        [identifier], orphan = self.orphaned("exec sleep 600", "a")
        said = io.StringIO()
        counting, seen = self.pushes()
        with patch.object(mq, "GIT_TIMEOUT", 1), patch.object(mq, "PUSH_SETTLE", 1), counting, \
                contextlib.redirect_stdout(said):
            self.assertEqual(self.work(), 0)
        self.assertFalse(mq.push_runs(orphan))
        self.assertIn("ending the push of", said.getvalue())
        self.assertEqual(len(seen), 1)
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", self.origin_main()))
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.reconciled(), [])

    def test_a_recorded_push_pid_that_now_runs_another_process_is_not_waited_for(self):
        self.commit("a", "a")
        [identifier] = self.die("before", "a")
        entry = self.state(identifier)
        stranger = subprocess.Popen(["/bin/sleep", "600"])
        self.addCleanup(lambda: (stranger.kill(), stranger.wait()))
        attempts = [{**attempt, "pid": stranger.pid, "start": "Thu Jan  1 00:00:00 1970"}
                    for attempt in entry["publishing"]["attempts"]]
        mq.Queue(self.repo).record(entry, publishing={**entry["publishing"], "attempts": attempts})
        self.assertEqual(len(self.restart()), 1)
        self.assertIsNone(stranger.poll())
        self.assertEqual(self.state(identifier)["state"], "landed")

    def test_a_push_that_lands_after_reconcile_found_it_missing_still_lands_once(self):
        """vocaro/queuekeeper#265: a push ended mid-flight can land once the remote applies it, after the next
        worker's fetch said it had not, and main can move on past it. The entry keeps that push (pushedBefore), so
        the next worker's push finds it in main's history rather than carrying commits main already holds."""
        self.commit("a", "a")
        [identifier] = self.die("before", "a")
        head = self.state(identifier)["passed"]["head"]
        real, late = mq.Worker.reconcile, []
        def reconcile(worker):
            done = real(worker)
            if not late:
                late.append(self.state(identifier))
                run(self.repo, "git", "push", "-q", "origin", f"{head}:refs/heads/main")
                self.move_main()
            return done
        counting, seen = self.pushes()
        said = io.StringIO()
        with patch.object(mq.Worker, "reconcile", reconcile), counting, contextlib.redirect_stdout(said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(seen, [])
        entry = self.state(identifier)
        self.assertEqual((entry["state"], entry["landedAs"]), ("landed", head))
        self.assertEqual(self.gates(), 1)
        self.assertEqual(run(self.repo, "git", "rev-list", "--count", f"{head}..origin/main"), "1")
        [event] = self.reconciled()
        self.assertEqual(event["head"], head)
        # The push's own fetch found it, before any carry over commits main then held.
        self.assertIn("an earlier push of part of the batch landed", said.getvalue())
        self.assertNotIn("carried the result over", said.getvalue())
        [kept] = late[0]["pushedBefore"]
        self.assertEqual([attempt["head"] for attempt in kept["attempts"]], [head])
        self.assertNotIn("publishing", late[0])
        self.assertNotIn("pushedBefore", entry)


class PushRefusedInAnIncident(Fixture):
    """A push refused for its credentials, seconds after a fetch from the same URL went through, is tried again:
    after each of BACKOFF, then, on GitHub, while its status says Git Operations is not operational, for up to
    SETTLE_LIMIT. GitHub's SSH refused the owner's key so for over an hour on 2026-11-04."""
    @contextlib.contextmanager
    def incident(self, pushes, statuses=None, github=True):
        """The numbered pushes refused for the key, GitHub's Git Operations as statuses says at each look (the last
        repeating; None for no reading), and a clock that each pause moves. Yields the pushes, the pauses and what
        the worker said."""
        clock, slept, said = [1000.0], [], io.StringIO()
        def pause(seconds):
            slept.append(seconds)
            clock[0] += seconds
        looks = list(statuses or [("operational", None)])
        def status():
            self.looks += 1
            return looks[min(self.looks, len(looks)) - 1]
        self.looks = 0
        with self.remote_says(REFUSED["ssh key"], pushes, "push") as (calls, _), patch.object(mq, "pause", pause), \
                patch.object(mq, "now", lambda: clock[0]), patch.object(mq, "on_github", return_value=github), \
                patch.object(mq, "git_operations", side_effect=status), contextlib.redirect_stdout(said):
            yield calls, slept, said

    def test_a_refusal_that_clears_within_the_backoff_lands_without_another_gate(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident({1, 2}) as (pushes, slept, said): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual((len(pushes), slept, self.gates(), self.looks), (3, list(mq.BACKOFF[:2]), 1, 0))
        self.assertIn("the push was refused as the fetch before it was not, so trying again in 10s", said.getvalue())

    def test_a_refusal_that_lasts_while_github_is_degraded_is_waited_out(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        tries = len(mq.BACKOFF) + 4
        with self.incident(range(1, tries), [("partial_outage", None)]) as (pushes, slept, said):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertEqual(slept, list(mq.BACKOFF) + [mq.REFUSAL_POLL] * 3)
        self.assertEqual((len(pushes), self.gates()), (tries, 1))
        self.assertIn("while GitHub's Git Operations is partial_outage", said.getvalue())

    def test_a_refusal_while_github_is_operational_holds_after_the_backoff_and_says_so(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident(range(1, 99)) as (pushes, slept, _): self.assertEqual(self.work(), 1)
        self.assertEqual((len(pushes), slept, self.looks), (len(mq.BACKOFF) + 1, list(mq.BACKOFF), 1))
        held = mq.Queue(self.repo).held()
        self.assertIn("was refused: git@github.com: Permission denied (publickey).", held)
        self.assertIn("GitHub's Git Operations is operational", held)
        # The batch's pass stays for resume.
        self.assertEqual(self.state(identifier)["state"], "passed")

    def test_a_refusal_that_outlasts_the_limit_holds_naming_githubs_status(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident(range(1, 999), [("major_outage", None)]) as (pushes, slept, _):
            self.assertEqual(self.work(), 1)
        self.assertEqual(sum(slept), mq.SETTLE_LIMIT)
        self.assertIn(f"GitHub's Git Operations was still major_outage after {mq.SETTLE_LIMIT}s of tries",
                      mq.Queue(self.repo).held())
        self.assertEqual(self.state(identifier)["state"], "passed")
        self.assertEqual(self.gates(), 1)

    def test_an_unreadable_status_holds_after_the_backoff_and_says_why(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident(range(1, 99), [(None, "GitHub's status could not be read: timed out")]) as (pushes, *_):
            self.assertEqual(self.work(), 1)
        self.assertEqual(len(pushes), len(mq.BACKOFF) + 1)
        self.assertIn("GitHub's status could not be read: timed out", mq.Queue(self.repo).held())

    def test_a_remote_that_is_not_githubs_holds_after_the_backoff_without_asking_github(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident(range(1, 99), github=False) as (pushes, slept, _): self.assertEqual(self.work(), 1)
        self.assertEqual((len(pushes), slept, self.looks), (len(mq.BACKOFF) + 1, list(mq.BACKOFF), 0))
        self.assertNotIn("Git Operations", mq.Queue(self.repo).held())

    def test_a_push_url_other_than_the_fetchs_holds_at_once(self):
        """The fetch that went through says nothing of credentials it did not use."""
        run(self.repo, "git", "config", "remote.origin.pushurl", f"file://{self.origin}")
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.incident(range(1, 99)) as (pushes, slept, _): self.assertEqual(self.work(), 1)
        self.assertEqual((len(pushes), slept, self.looks), (1, [], 0))

    def test_a_refusal_of_another_kind_holds_at_once(self):
        """Negative control: a missing repository or failed host-key verification requires repository access."""
        for name in ("missing", "ssh host key"):
            with self.subTest(name):
                with contextlib.suppress(OSError): mq.Queue(self.repo).hold_file.unlink()
                self.commit(name.replace(" ", "-"), name.replace(" ", "-"))
                [identifier] = self.add(name.replace(" ", "-"))
                with patch("builtins.print"), self.remote_says(REFUSED[name], range(1, 99), "push") as (pushes, slept), \
                        patch.object(mq, "git_operations") as status:
                    self.assertEqual(self.work(), 1)
                self.assertEqual((len(pushes), slept), (1, []))
                status.assert_not_called()
                mq.remove(mq.Queue(self.repo), identifier, quiet=True)

    def test_main_moving_during_the_wait_is_carried_over_as_any_rejection(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        moved = []
        real = mq.git
        def git(directory, *arguments, **options):
            # The retry, the first push to get past the refusal: main moves first, by a path no lane reads, so
            # the push is rejected, not refused.
            if arguments[:1] == ("push",) and not moved and self.pushes == 0:
                moved.append(self.commit("records/note", "other"))
                run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
            if arguments[:1] == ("push",): self.pushes += 1
            return real(directory, *arguments, **options)
        self.pushes = 0
        with patch.object(mq, "git", git), self.incident({1}) as (pushes, slept, _): self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertLessEqual({"a", "records"}, self.main_files())
        self.assertEqual((self.gates(), len(moved)), (1, 1))

    def test_githubs_status_is_read_from_its_components(self):
        def answer(body):
            response = io.BytesIO(json.dumps(body).encode() if not isinstance(body, bytes) else body)
            return patch.object(mq.urllib.request, "urlopen", return_value=response)
        with answer({"components": [{"name": "API Requests", "status": "operational"},
                                    {"name": "Git Operations", "status": "partial_outage"}]}):
            self.assertEqual(mq.git_operations(), ("partial_outage", None))
        with answer({"components": [{"name": "API Requests", "status": "operational"}]}):
            self.assertEqual(mq.git_operations(), (None, "GitHub's status names no Git Operations"))
        with answer(b"<html>"):
            self.assertIn("could not be read", mq.git_operations()[1])
        with patch.object(mq.urllib.request, "urlopen", side_effect=OSError("timed out")):
            self.assertEqual(mq.git_operations(), (None, "GitHub's status could not be read: timed out"))

    def test_githubs_urls_are_told_from_others(self):
        for url in ("git@github.com:vocaro/x.git", "ssh://git@github.com/vocaro/x.git", "https://github.com/vocaro/x.git",
                    "https://token@github.com/vocaro/x.git"):
            with self.subTest(url): self.assertTrue(mq.on_github(url))
        for url in (str(self.origin), "https://github.com.example/x.git", "git@gitlab.com:x/y.git"):
            with self.subTest(url): self.assertFalse(mq.on_github(url))


class Refusals(Fixture):
    def test_pull_request_projects_are_refused(self):
        self.publish({"schemaVersion": 1, "name": "x", "integration": "pull-request",
                      "lanes": {"gate": {"command": ["true"]}}})
        with self.assertRaisesRegex(ValueError, "integrates through pull requests.*open a pull request and run "
                                                "`qk pr check`.*pull-request-queue"):
            mq.add(self.repo, "HEAD")

    def test_a_project_with_nothing_to_run_is_refused(self):
        self.publish({"schemaVersion": 1, "name": "x", "lanes": {"docs": {"command": ["true"]}}})
        with self.assertRaisesRegex(ValueError, "nothing to run"): mq.add(self.repo, "HEAD")

    def test_named_lanes_come_first_and_gate_is_the_default(self):
        self.assertEqual(mq.lanes_of({"queue": {"lanes": ["a"]}, "lanes": {"a": {}, "gate": {}}}), ["a"])
        self.assertEqual(mq.lanes_of({"lanes": {"gate": {}}}), ["gate"])
        self.assertEqual(mq.lanes_of({"lanes": {"gate": {}, "provision": {}, "lint": {}, "docs": {}},
                                      "queue": {"preflight": ["lint"]}}), ["lint", "gate"])

    def test_separate_provision_stays_when_another_queue_step_can_need_it(self):
        lanes = {"gate": {}, "provision": {}, "lint": {}, "docs": {}}
        config = {"lanes": lanes, "queue": {"preflight": ["lint"]}}
        self.assertEqual(mq.lanes_of(config, ["a.py", "README.md"]), ["lint", "provision", "docs", "gate"])
        self.assertEqual(mq.lanes_of(config, ["queuekeeper.json"]), ["lint", "provision", "gate"])
        self.assertIsNone(mq.offerable(config, mq.lanes_of(config, ["a.py"])))
        for policy in ({"hookCoveredBy": {"provision": "checks the hook's inputs"}},
                       {"reuseGate": {"gate": ["true"]}}, {"lanes": ["provision", "gate"]}):
            with self.subTest(policy):
                self.assertEqual(mq.lanes_of({**config, "queue": {**config["queue"], **policy}}, ["a.py"]),
                                 ["lint", "provision", "gate"])

    def test_a_lane_named_spelling_is_no_preflight_lane_unless_listed(self):
        """vocaro/queuekeeper#69: Queuekeeper has no spelling check of its own, and a lane's name says nothing of when
        the queue runs it: only queue.preflight makes a lane run first, in a round, an ungated landing and a docs-only
        batch."""
        own = {"gate": {}, "provision": {}, "spelling": {}}
        self.assertEqual(mq.lanes_of({"lanes": {"gate": {}}}), ["gate"])
        self.assertEqual(mq.lanes_of({"lanes": own}), ["gate"])
        self.assertEqual(mq.lanes_of({"lanes": own, "queue": {"preflight": ["spelling"]}}), ["spelling", "gate"])
        self.assertEqual(mq.ungated_lanes({"lanes": own}), [])
        self.assertEqual(mq.ungated_lanes({"lanes": own, "queue": {"preflight": ["spelling"]}}), ["spelling"])
        declared = {"paths": {"doc/": "no code lane reads it"}, "defaults": False}
        lanes = {"gate": {}, "docs": {}, "spelling": {}}
        self.assertEqual(mq.docs_lanes({"lanes": lanes, "queue": {"unread": declared}}, ["doc/a.md"]), ["docs"])
        self.assertEqual(mq.docs_lanes({"lanes": lanes, "queue": {"unread": declared, "preflight": ["spelling"]}},
                                       ["doc/a.md"]), ["spelling", "docs"])
        self.assertIsNone(mq.docs_lanes({"lanes": lanes, "queue": {"unread": declared}}, ["doc/a.md", "code"]))
        # A lane queue.unread.lanes names runs where it names it, once.
        named = {**declared, "lanes": ["docs", "spelling"]}
        self.assertEqual(mq.docs_lanes({"lanes": lanes, "queue": {"unread": named, "preflight": ["spelling"]}},
                                       ["doc/a.md"]), ["docs", "spelling"])
        # A lane the project lacks holds a bisect half on this Mac, spelling as any other; the toolkit's docs check
        # does not.
        self.assertIn("spelling runs only on this Mac: it is no configured lane",
                      mq.offerable({"lanes": {"gate": {}}}, ["spelling", "gate"]))
        self.assertIsNone(mq.offerable({"lanes": {"gate": {}}}, ["docs", "gate"]))

    def test_configuration_is_checked(self):
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        for bad in ({"lanes": ["none"]}, {"other": 1}, {"unread": {"paths": {"x/": ""}}}):
            (self.repo / "queuekeeper.json").write_text(json.dumps({**config, "queue": bad}))
            with self.assertRaises(ValueError): self.config()

    def test_an_explicit_remote_rejection_sends_back_the_entry(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho no >&2\nexit 1\n")
        host_isolation.executable(hook)
        self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertIn("pre-receive hook declined", entry["why"])
        self.assertNotIn("publishing", entry)
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_push_whose_connection_dropped_is_pushed_again(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says("fatal: the remote end hung up unexpectedly", {1}, "push") as (pushes, slept):
            self.work()
        self.assertEqual(self.state(identifier)["state"], "landed")
        self.assertIn("a", self.main_files())
        self.assertEqual(self.gates(), 1)
        self.assertEqual((len(pushes), slept), (2, [mq.BACKOFF[0]]))

    def test_a_push_that_keeps_dropping_holds_after_the_rounds_tries(self):
        self.commit("a", "a")
        [identifier] = self.add("a")
        with self.remote_says("fatal: the remote end hung up unexpectedly", range(1, 999), "push") as (pushes, slept), \
                patch("builtins.print"):
            self.assertEqual(self.work(), 1)
        self.assertEqual(self.state(identifier)["state"], "passed")
        held = mq.Queue(self.repo).held()
        self.assertIn("did not reach the remote", held)
        self.assertTrue(held.startswith("for a session, not the owner: "), held)
        rounds = len(mq.CLEARING_WAITS) + 1
        self.assertEqual((len(pushes), slept.count(mq.BACKOFF[-1])), (rounds * (len(mq.BACKOFF) + 1), rounds))
        # The pass stays through the tries: one gate.
        self.assertEqual(self.gates(), 1)

    def test_a_rejection_does_not_retry_even_if_the_hook_mentions_a_disconnect(self):
        """The remote answered: its hook's message is no dropped connection, which Git would print the same."""
        self.commit("a", "a")
        [identifier] = self.add("a")
        hook = self.origin / "hooks/pre-receive"
        hook.write_text('#!/bin/sh\necho "fatal: the remote end hung up unexpectedly" >&2\nexit 1\n')
        host_isolation.executable(hook)
        with patch.object(mq, "pause") as slept: self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        self.assertIn("pre-receive hook declined", entry["why"])
        self.assertIn("the remote end hung up unexpectedly", Path(entry["log"]).read_text())
        self.assertIsNone(mq.Queue(self.repo).held())
        slept.assert_not_called()

    def test_a_removed_entry_does_not_land(self):
        self.commit("a", "a"); self.commit("b", "b")
        ids = self.add("a", "b")
        queue = mq.Queue(self.repo)
        real = mq.Worker.gate
        def gate(worker, lanes, round_name):
            outcome = real(worker, lanes, round_name)
            if not queue.read(ids[0])["state"] == "removed":
                with patch("builtins.print"): mq.remove(queue, ids[0])
            return outcome
        with patch.object(mq.Worker, "gate", gate): self.work()
        self.assertEqual(self.state(ids[0])["state"], "removed")
        self.assertEqual(self.state(ids[1])["state"], "landed")
        self.assertNotIn("a", self.main_files())
        self.assertEqual(self.gates(), 2)

    def test_the_commit_that_first_names_the_lanes_lands_and_main_decides_after(self):
        """Negative control first: once main names its lanes, a branch cannot choose another."""
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        lane = config["lanes"].pop("gate")
        config["lanes"]["checks"] = lane
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "No gate lane yet")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "name", "origin/main")
        config["queue"]["lanes"] = ["checks"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Name the lanes")
        [named] = self.add("name")
        self.work()
        self.assertEqual(self.state(named)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertIsNone(mq.Queue(self.repo).held())
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", "skip", "origin/main")
        (self.repo / "bad").write_text("x")
        config["lanes"]["nothing"] = {"command": ["true"]}
        config["queue"]["lanes"] = ["nothing"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "add", "bad", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Choose a gate that passes")
        [skip] = self.add("skip")
        self.work()
        self.assertEqual(self.state(skip)["state"], "failed")
        self.assertNotIn("bad", self.main_files())

    def without_configuration(self):
        """Main as a project's is before it adopts Queuekeeper, with no queuekeeper.json, and a branch adding one."""
        run(self.repo, "git", "rm", "-q", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Before Queuekeeper")
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "-B", "adopt", "origin/main")
        run(self.repo, "git", "checkout", "-q", "HEAD~1", "--", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Add Queuekeeper")

    def test_commands_explain_how_to_adopt_when_the_project_has_no_configuration(self):
        self.without_configuration()
        run(self.repo, "git", "checkout", "-q", "--detach", "origin/main")
        project = [sys.executable, str(ROOT / "scripts/qk"), "--project", str(self.repo)]
        for words in (["run", "gate"], ["admit", "--", "true"], ["doctor", "--check-only"]):
            with self.subTest(words=words):
                done = subprocess.run([*project, *words], cwd=self.repo, capture_output=True, text=True)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("has no queuekeeper.json in its working tree", done.stderr)
                self.assertIn("'Configure a project' in the user guide", done.stderr)
                self.assertNotIn("No such file or directory", done.stderr)

        done = subprocess.run([*project, "python-path", "queuekeeper"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        (self.repo / "queuekeeper.json").write_text("{")
        done = subprocess.run([*project, "run", "gate"], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("Expecting property name", done.stderr)
        self.assertNotIn("has no queuekeeper.json", done.stderr)

    def test_commands_explain_when_a_checkout_is_behind_the_published_adoption(self):
        self.without_configuration()
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        run(self.repo, "git", "checkout", "-q", "--detach", "HEAD^")
        launcher = [sys.executable, str(ROOT / "bin/qk")]
        for words in (["run", "gate"], ["admit", "--", "true"], ["doctor", "--check-only"]):
            with self.subTest(words=words):
                done = subprocess.run([*launcher, *words], cwd=self.repo, capture_output=True, text=True)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("origin/main has one", done.stderr)
                self.assertIn("the checkout is behind the commit that added it", done.stderr)
                self.assertIn("Update the checkout to origin/main", done.stderr)
                self.assertNotIn("restore queuekeeper.json from HEAD", done.stderr)

    def test_a_deleted_working_configuration_is_not_reported_as_behind_adoption(self):
        configuration = self.repo / "queuekeeper.json"
        configuration.unlink()
        project = [sys.executable, str(ROOT / "bin/qk")]
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged: run(self.repo, "git", "add", "-u", "queuekeeper.json")
                done = subprocess.run([*project, "run", "gate"], cwd=self.repo, capture_output=True, text=True)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("restore queuekeeper.json from HEAD", done.stderr)
                self.assertNotIn("behind the commit that added it", done.stderr)

    def test_the_commit_that_adds_the_configuration_lands_and_main_decides_after(self):
        """#10: the queue read main's queuekeeper.json alone, so it refused a project's first landing."""
        self.without_configuration()
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            adopted = mq.add(self.repo, "adopt", quiet_wait=True)
        self.assertIn("origin/main has no queuekeeper.json yet", said.getvalue())
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(adopted)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("has no queuekeeper.json yet: this round reads the batch's", said.getvalue())
        self.assertIn("queuekeeper.json", self.main_files())
        # Once main has one, a branch cannot choose a gate that passes.
        self.commit("bad", "skip")
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["nothing"] = {"command": ["true"]}
        config["queue"]["lanes"] = ["nothing"]
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Choose a gate that passes")
        [skip] = self.add("skip")
        self.work()
        self.assertEqual(self.state(skip)["state"], "failed")
        self.assertNotIn("bad", self.main_files())

    def test_a_first_landing_runs_the_gate_it_brings(self):
        self.without_configuration()
        (self.repo / "bad").write_text("x")
        run(self.repo, "git", "add", "bad")
        run(self.repo, "git", "commit", "-qm", "Fail the gate")
        [adopted] = self.add("adopt")
        self.work()
        self.assertEqual(self.state(adopted)["state"], "failed")
        self.assertEqual(self.gates(), 1)
        self.assertNotIn("queuekeeper.json", self.main_files())

    def test_a_first_landing_cannot_skip_the_gate_by_its_docs_paths(self):
        """What only main may say, a branch does not say for itself while main has no configuration."""
        self.without_configuration()
        config = json.loads((self.repo / "queuekeeper.json").read_text())
        config["lanes"]["nothing"] = {"command": ["true"]}
        config["queue"]["unread"] = {"paths": {"queuekeeper.json": "it says so", "bad": "it says so"},
                                     "lanes": ["nothing"], "defaults": False}
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        (self.repo / "bad").write_text("x")
        run(self.repo, "git", "add", "bad", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "Call everything docs")
        [adopted] = self.add("adopt")
        self.work()
        self.assertEqual(self.state(adopted)["state"], "failed")
        self.assertNotIn("bad", self.main_files())

    def test_a_commit_is_refused_when_neither_it_nor_main_has_a_configuration(self):
        self.without_configuration()
        self.commit("other", "other")
        with self.assertRaisesRegex(ValueError, "neither origin/main nor .* has a queuekeeper.json"): self.add("other")
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def without_main(self):
        """Origin as a repository created empty is, with no main at all, and the clone's commit, which holds a
        queuekeeper.json, on a branch of its own: the landing that creates main (#10). Returns the commit."""
        shutil.rmtree(self.origin)
        run(self.base, "git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        run(self.repo, "git", "update-ref", "-d", "refs/remotes/origin/main")
        run(self.repo, "git", "checkout", "-q", "-B", "first")
        return run(self.repo, "git", "rev-parse", "HEAD")

    def origin_main(self):
        """origin's main, or "" while it has none."""
        return run(self.origin, "git", "for-each-ref", "--format=%(objectname)", "refs/heads/main")

    def test_an_implicit_provision_failure_before_first_landing_leaves_no_verdict(self):
        self.without_main()
        config = self.config()
        config["lanes"]["provision"] = {"command": ["python3", "-c", "exit(4)"]}
        config["queue"]["noVerdictRuns"] = 1
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", "Add provisioning to the first gate")
        [identifier] = self.add("first")
        with contextlib.redirect_stdout(io.StringIO()) as said: self.work()
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed", said.getvalue())
        self.assertEqual(self.origin_main(), "")
        self.assertEqual(self.gates(), 0, said.getvalue())
        self.assertIn("gave no verdict in 1 run in a row, the last with exit 78", entry["why"])
        self.assertIn("the standalone provision lane exited 4", entry["why"])

    def test_the_landing_into_a_repository_with_no_main_creates_main_at_its_tip(self):
        """#10: the queue fetched origin's main to land anything, so an empty repository's first commit went in by
        hand."""
        tip = self.without_main()
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            first = mq.add(self.repo, "first", quiet_wait=True)
        self.assertIn("origin has no main yet, so this landing creates it", said.getvalue())
        self.assertIsNone(self.state(first)["base"])
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(first)["state"], "landed", said.getvalue())
        self.assertEqual(self.state(first)["landedAs"], tip)
        self.assertEqual(self.origin_main(), tip)
        self.assertEqual(self.gates(), 1)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("creating main", said.getvalue())
        # From then on main exists, and the next entry lands on it as any does.
        self.commit("a", "next")
        [after] = self.add("next")
        self.work()
        self.assertEqual(self.state(after)["state"], "landed")
        self.assertIn("a", self.main_files())

    def test_the_next_entry_can_create_main_after_a_definitive_rejection_of_the_first(self):
        base = self.without_main()
        (self.repo / "refused").write_text("x")
        run(self.repo, "git", "add", "refused")
        run(self.repo, "git", "commit", "-qm", "First candidate")
        run(self.repo, "git", "branch", "second", base)
        [first] = self.add("first")
        hook = self.origin / "hooks/pre-receive"
        hook.write_text('#!/bin/sh\nread old new ref\n'
                        'if git show "$new:refused" >/dev/null 2>&1; then exit 1; fi\n')
        host_isolation.executable(hook)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(first)["state"], "failed")
        self.assertEqual(self.origin_main(), "")
        self.assertIsNone(mq.Queue(self.repo).held())
        [second] = self.add("second")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(second)["state"], "landed")
        self.assertEqual(self.origin_main(), base)

    def test_a_rejected_first_main_retry_keeps_the_unanswered_push_for_reconciliation(self):
        tip = self.without_main()
        [identifier] = self.add("first")
        real = mq.git
        attempted = []

        def git(directory, *arguments, **options):
            if not arguments or arguments[0] != "push": return real(directory, *arguments, **options)
            attempted.append(arguments)
            said = UNREACHED["ssh dropped"] if len(attempted) == 1 else REFUSED["rejected"]
            return subprocess.CompletedProcess(arguments, 1, "", said)

        queue = mq.Queue(self.repo)
        with patch.object(mq, "git", git), patch.object(mq, "pause"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 1)
        self.assertIn("pushedBefore", self.state(identifier))
        self.assertEqual(agent_results.lookup(queue, identifier)["publication"],
                         {"status": "unverified", "heads": [tip]})
        run(self.repo, "git", "push", "-q", "origin", f"{tip}:refs/heads/main")
        queue.hold_file.unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.work(), 0)
        self.assertEqual(self.state(identifier)["landedAs"], tip)

    def test_a_landing_that_would_create_main_and_fails_its_gate_leaves_origin_without_main(self):
        self.without_main()
        (self.repo / "bad").write_text("x")
        run(self.repo, "git", "add", "bad")
        run(self.repo, "git", "commit", "-qm", "Fail the gate")
        [first] = self.add("first")
        self.work()
        self.assertEqual(self.state(first)["state"], "failed")
        self.assertIn("gated alone to create main", self.state(first)["why"])
        self.assertEqual(self.gates(), 1)
        self.assertEqual(self.origin_main(), "")
        self.assertIsNone(mq.Queue(self.repo).held())

    def test_a_commit_without_a_configuration_is_refused_when_origin_has_no_main(self):
        self.without_main()
        run(self.repo, "git", "rm", "-q", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "No Queuekeeper")
        with self.assertRaisesRegex(mq.Refused, "origin has no main yet, and .* has no queuekeeper.json"):
            self.add("first")
        with self.assertRaisesRegex(mq.Refused, "without --no-gate"), patch.object(mq.Queue, "start"), \
                patch("builtins.print"):
            mq.add(self.repo, "HEAD~1", no_gate=True, why="an empty repository")
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_only_one_entry_waits_to_create_main(self):
        self.without_main()
        [first] = self.add("first")
        self.commit("a", "second", start="first")
        with self.assertRaises(mq.Refused) as refused, patch("builtins.print"): mq.add(self.repo, "second")
        self.assertIn("creates main, gated alone", str(refused.exception))
        self.assertEqual(refused.exception.waits_for, [first])
        self.assertEqual([entry["id"] for entry in mq.Queue(self.repo).all()], [first])
        # The same branch added again replaces its own entry rather than waiting for it.
        run(self.repo, "git", "checkout", "-q", "first")
        self.commit("b", "first", start="first")
        [again] = self.add("first")
        self.assertEqual(self.state(first)["state"], "removed")
        self.assertEqual(self.state(again)["state"], "queued")

    def test_main_created_during_the_gate_sends_the_landing_back_to_the_queue(self):
        """The push creates main only while there is none (--force-with-lease), so that nothing is rewritten."""
        start = self.without_main()
        self.commit("a", "first", start="first")
        real = mq.Worker.gate
        def gate(worker, lanes, round_name):
            outcome = real(worker, lanes, round_name)
            if not self.origin_main(): run(self.repo, "git", "push", "-q", "origin", f"{start}:refs/heads/main")
            return outcome
        [first] = self.add("first")
        said = io.StringIO()
        with patch.object(mq.Worker, "gate", gate), contextlib.redirect_stdout(said): self.work()
        self.assertIn("main was created while", said.getvalue())
        self.assertEqual(self.state(first)["state"], "landed", said.getvalue())
        self.assertEqual(self.gates(), 2)
        # Landed on top of the main made by hand, which it did not rewrite.
        run(self.repo, "git", "fetch", "-q", "origin")
        self.assertEqual(run(self.repo, "git", "rev-parse", "origin/main~1"), start)
        self.assertIn("a", self.main_files())

    def test_qk_land_wait_exits_by_whether_the_landing_that_creates_main_landed(self):
        """Through the real command line: git's "couldn't find remote ref" made qk land fail with exit 2, and with 0
        before that."""
        tip = self.without_main()
        # A commit without the configuration, which the working tree keeps, is refused, exit 1.
        run(self.repo, "git", "rm", "-q", "--cached", "queuekeeper.json")
        run(self.repo, "git", "commit", "-qm", "No Queuekeeper")
        land = ["python3", "scripts/qk", "land", "--wait", "--limit", str(stretched(120))]
        done = subprocess.run(land, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("has no queuekeeper.json", done.stderr)
        self.assertNotIn("couldn't find remote ref", done.stderr)
        # A commit whose gate fails comes back, exit 1.
        run(self.repo, "git", "reset", "-q", "--hard", tip)
        (self.repo / "bad").write_text("x")
        run(self.repo, "git", "add", "bad")
        run(self.repo, "git", "commit", "-qm", "Fail the gate")
        done = subprocess.run(land, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.origin_main(), "")
        # And one that passes creates main, exit 0.
        run(self.repo, "git", "reset", "-q", "--hard", tip)
        done = subprocess.run(land, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.origin_main(), tip)

    def test_a_session_in_another_repository_lands_here(self):
        """Through the real command line, from another project's checkout, as a session fixing a
        dependency does: this repository's queue takes it, and its own session's entry waits beside it."""
        other = self.base / "dependent"
        other.mkdir()
        (other / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "dependent"}))
        run(other, "git", "init", "-q")
        (other / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/qk", other / "scripts/qk")
        self.commit("fix", "fix")
        self.commit("own", "own")
        [own] = self.add("own")
        done = subprocess.run(["python3", "scripts/qk", "land", "--repo", "project", "fix", "--wait",
                               "--limit", str(stretched(120))], cwd=other, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertLessEqual({"fix", "own"}, self.main_files())
        self.assertEqual(self.state(own)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        landed = done.stdout.rsplit("landed: ", 1)[1].strip()
        self.assertEqual(run(self.repo, "git", "rev-parse", "origin/main"), landed)
        self.assertEqual(mq.Queue(other).all(), [])

    def test_another_repository_needs_a_named_commit_and_a_real_project(self):
        other = self.base / "dependent"
        other.mkdir()
        (other / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/qk", other / "scripts/qk")
        (other / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "dependent"}))
        run(other, "git", "init", "-q")
        # A checkout neither of whose working tree and origin/main holds a configuration is said to be one (#188).
        plain = self.base / "plain"
        plain.mkdir()
        run(plain, "git", "init", "-q")
        (plain / "inside").mkdir()
        for words, said in ((["land", "--repo", "project"], "you name"), (["land", "--repo", "absent", "x"], "names no project"),
                            (["land", "--repo", "plain", "x"], "plain is a Git checkout, but neither its working tree nor its origin/main"),
                            (["land", "--repo", str(plain / "inside"), "x"], "names no project")):
            done = subprocess.run(["python3", "scripts/qk", *words], cwd=other, capture_output=True, text=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(said, done.stderr)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_a_session_started_worker_lands_in_the_background(self):
        self.commit("a", "a")
        with patch("builtins.print"): mq.add(self.repo, "a")
        identifier = mq.Queue(self.repo).all()[0]["id"]
        with patch("builtins.print"): self.assertEqual(mq.wait(self.repo, identifier, stretched(120)), 0)
        self.assertIn("a", self.main_files())

    def test_a_worker_that_ended_leaves_no_child_of_this_process(self):
        # Unreaped, it stayed a zombie, with its own process group and this process as its parent,
        # for test_core to take for the command it supervises when one process ran both (#99).
        def children():
            listing = subprocess.Popen(["ps", "-axo", "pid=,ppid=,stat="], stdout=subprocess.PIPE, text=True)
            listed = listing.communicate()[0]
            # Without ps itself, a child of this process while it lists.
            return {pid: stat for pid, parent, stat in map(str.split, listed.splitlines())
                    if int(parent) == os.getpid() and int(pid) != listing.pid}
        before = set(children())
        self.commit("a", "a")
        with patch("builtins.print"): mq.add(self.repo, "a")
        identifier = mq.Queue(self.repo).all()[0]["id"]
        with patch("builtins.print"): self.assertEqual(mq.wait(self.repo, identifier, stretched(120)), 0)
        self.assertIn("a", self.main_files())
        deadline = time.monotonic() + stretched(30)
        while (left := {pid: stat for pid, stat in children().items() if pid not in before}) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(left, {})


class MainConfigurationUnreadable(Fixture):
    """origin/main's queuekeeper.json, which the queue judges every entry by, holds what this Queuekeeper refuses: a
    setting a release turned from warned into refused (vocaro/queuekeeper#295), or a key added after a branch left main,
    which the branch's Queuekeeper predates (vocaro/queuekeeper#279)."""

    def push_main(self, config, message):
        run(self.repo, "git", "fetch", "-q", "origin")
        run(self.repo, "git", "checkout", "-q", "-B", "main-change", "origin/main")
        (self.repo / "queuekeeper.json").write_text(json.dumps(config))
        run(self.repo, "git", "commit", "-qam", message)
        run(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def good(self):
        return json.loads(run(self.repo, "git", "show", "origin/main:queuekeeper.json"))

    def test_an_entry_that_fixes_mains_configuration_lands_gated_by_its_own(self):
        """#295: every entry was refused, the fix included, with a message that read as if about the entry's file."""
        good = self.good()
        self.push_main({**good, "spelling": {"words": []}}, "A setting since refused")
        run(self.repo, "git", "checkout", "-q", "-B", "fix", "origin/main")
        (self.repo / "queuekeeper.json").write_text(json.dumps(good))
        run(self.repo, "git", "commit", "-qam", "Drop the refused setting")
        said = io.StringIO()
        with patch.object(mq.Queue, "start"), contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            fixed = mq.add(self.repo, "fix", quiet_wait=True)
        self.assertIn("origin/main's queuekeeper.json at", said.getvalue())
        self.assertIn("spelling is no longer a Queuekeeper setting", said.getvalue())
        self.assertIn("That is origin/main's file, not", said.getvalue())
        self.assertIn("'s own reads, so it gates this landing, all but its queue.hookCoveredBy", said.getvalue())
        said = io.StringIO()
        with contextlib.redirect_stdout(said): self.work()
        self.assertEqual(self.state(fixed)["state"], "landed")
        self.assertEqual(self.gates(), 1)
        self.assertIsNone(mq.Queue(self.repo).held())
        self.assertIn("cannot be read", said.getvalue())
        self.assertIn("so this round reads it, all but its queue.hookCoveredBy", said.getvalue())
        self.assertEqual(self.good(), good)

    def test_an_entry_that_leaves_mains_configuration_as_it_is_is_refused_naming_mains_file(self):
        """Negative control: an entry whose own file is main's, unchanged, cannot gate itself by it."""
        self.push_main({**self.good(), "spelling": {"words": []}}, "A setting since refused")
        self.commit("a", "a")
        with self.assertRaises(ValueError) as raised, patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, "a")
        message = str(raised.exception)
        self.assertNotIsInstance(raised.exception, mq.Refused)
        self.assertIn("origin/main's queuekeeper.json at", message)
        self.assertIn("That is origin/main's file, not", message)
        self.assertIn("own cannot be read either", message)
        self.assertEqual(mq.Queue(self.repo).all(), [])

    def test_a_branch_behind_a_key_main_added_is_told_to_rebase(self):
        """#279: a branch cut before main's file gained a key was told only "Unknown configuration keys"."""
        self.commit("a", "behind")
        self.push_main({**self.good(), "novel": True}, "A key this Queuekeeper does not know")
        with self.assertRaises(mq.Refused) as raised, patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, "behind")
        error = raised.exception
        self.assertIn("Unknown configuration keys: ['novel']", str(error))
        self.assertIn("the branch is behind origin/main", str(error))
        self.assertIn("git rebase origin/main", str(error))
        advice = error.recovery
        self.assertEqual((advice["reasonCode"], advice["responsibleParty"], advice["action"], advice["retryable"]),
                         ("behind-main", "session", "rebase", True))
        self.assertEqual(advice["suggestedCommands"], [["git", "rebase", "origin/main"]])
        self.assertEqual(mq.Queue(self.repo).all(), [])
        # Negative control: rebased, it holds main's file, which a rebase does not make this code read.
        run(self.repo, "git", "checkout", "-q", "behind")
        run(self.repo, "git", "rebase", "-q", "origin/main")
        with self.assertRaises(ValueError) as raised, patch.object(mq.Queue, "start"), patch("builtins.print"):
            mq.add(self.repo, "behind")
        self.assertNotIsInstance(raised.exception, mq.Refused)
        self.assertIn("own cannot be read either", str(raised.exception))


class MainCheckoutCopies(Fixture):
    """A rejection of an entry that changes a folder inside the project that its plugins load from says that the
    round's lanes loaded main's copy of it, not the entry's, and names the staged landing (vocaro/queuekeeper#186)."""

    def setUp(self):
        super().setUp()
        (self.repo / "kit").mkdir()
        (self.repo / "kit/fixture_inside.py").write_text("def register(): pass\n")
        run(self.repo, "git", "add", "kit")
        config = self.config()
        config["plugins"] = [{"module": "fixture_inside", "path": "kit"}]
        self.publish(config, "Load a plugin from a folder inside the project")

    def rejected(self, path, content):
        """The why of one entry that commits content to path, whose gate fails."""
        self.status.write_text("1")
        self.commit(path, "branch", content)
        [identifier] = self.add("branch")
        with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(self.work(), 0)
        entry = self.state(identifier)
        self.assertEqual(entry["state"], "failed")
        return entry["why"]

    def test_an_entry_that_changes_the_folder_is_told_main_judged_it(self):
        why = self.rejected("kit/fixture_inside.py", "def register(): pass\n# changed\n")
        self.assertIn("This entry changes kit/fixture_inside.py in kit, which fixture_inside loads from: the round's "
                      "lanes load the project's plugins from its main checkout, not from the batch, so main's copy "
                      "judged this entry. If the failure comes from that copy, land the change to the folder on its "
                      "own first, and what relies on it once that is on main.", why)

    def test_an_entry_that_changes_no_file_there_is_not(self):
        why = self.rejected("elsewhere", "x\n")
        self.assertIn("fail on this commit", why)
        self.assertNotIn("main's copy", why)

    def test_a_folder_beside_the_project_or_a_module_with_no_folder_is_not_named(self):
        changed = {"kit/a.py", "../kit/a.py", "src/a.py"}
        self.assertEqual(mq.main_copies({"plugins": ["fixture_inside", {"module": "beside", "path": "../kit"},
                                                        {"module": "absolute", "path": "/kit"}]}, changed), "")
        self.assertIn("src/a.py in src, which inside loads from",
                      mq.main_copies({"plugins": [{"module": "inside", "path": "./src/"}]}, changed))


if __name__ == "__main__":
    unittest.main()
