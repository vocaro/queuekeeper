"""Claude Code's hooks: what a starting session hears of its entries, and the guard against landing on main by hand."""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import agent_hooks, agent_setup, cli


class Repository(unittest.TestCase):
    """A repository on main with a linked worktree on the branch work, and a queue store of hand-written entries."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        identity = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
                    "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test",
                    "GIT_COMMITTER_EMAIL": "test@example.com"}
        without = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.enterContext(patch.dict(os.environ, {**without, **identity}, clear=True))
        os.environ.pop(agent_hooks.GUARD_SWITCH, None)
        self.main = self.root / "main"
        self.git(self.root, "init", "-q", "-b", "main", str(self.main))
        (self.main / "file").write_text("one\n")
        (self.main / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "guard-fixture", "lanes": {"gate": {"command": ["true"]}}}))
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-q", "-m", "First")
        self.linked = self.root / "linked"
        self.git(self.main, "worktree", "add", "-q", "-b", "work", str(self.linked))
        self.store = self.main / ".git" / "queuekeeper-queue"

    def git(self, directory, *words):
        return subprocess.run(["git", "-C", str(directory), *words], check=True, capture_output=True,
                              text=True).stdout.strip()

    def hook(self, name, payload):
        """What the hook prints, parsed, or None when it prints nothing; it always exits 0."""
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["hook", name]), 0)
        return json.loads(output.getvalue()) if output.getvalue().strip() else None


class SessionStart(Repository):
    def entry(self, identifier, state, ref=True, **fields):
        (self.store / "entries").mkdir(parents=True, exist_ok=True)
        entry = {"id": identifier, "state": state, "branch": "work", "directory": str(self.linked),
                 "subject": f"Subject of {identifier}", "submitted": time.time(), **fields}
        if state not in agent_hooks.WAITING: entry.setdefault("settled", time.time())
        (self.store / "entries" / f"{identifier}.json").write_text(json.dumps(entry))
        if ref: self.git(self.main, "update-ref", f"refs/queuekeeper/queue/{identifier}", "HEAD")
        return entry

    def context(self, directory=None):
        found = self.hook("session-start", {"hook_event_name": "SessionStart", "cwd": str(directory or self.linked)})
        if found is None: return None
        self.assertEqual(found["hookSpecificOutput"]["hookEventName"], "SessionStart")
        return found["hookSpecificOutput"]["additionalContext"]

    def test_a_sent_back_entry_of_this_worktree_is_reported_with_its_next_command(self):
        self.entry("work-1", "failed", why="The gate failed: test_a")
        said = self.context()
        self.assertIn("work-1", said)
        self.assertIn("The gate failed: test_a", said)
        self.assertIn(f"`qk --project {self.linked} queue result work-1 --json`", said)
        self.assertIn("qk land --wait", said)

    def test_a_held_queue_is_reported_for_a_waiting_entry_with_its_diagnosis(self):
        self.entry("work-1", "testing")
        self.store.joinpath("hold").write_text("for the owner: the signing key is refused\n")
        said = self.context()
        self.assertIn("work-1", said)
        self.assertIn("held", said)
        self.assertIn("the signing key is refused", said)
        self.assertIn("queue doctor --json", said)

    def test_a_waiting_entry_without_a_hold_is_followed_rather_than_queued_again(self):
        self.entry("work-1", "queued")
        self.assertIn("queue wait work-1 --json", self.context())

    def test_only_the_newest_entry_of_a_branch_counts(self):
        self.entry("work-1", "failed", submitted=time.time() - 60, why="old failure")
        self.entry("work-2", "landed")
        self.assertIsNone(self.context())

    def test_removed_old_and_landed_entries_say_nothing(self):
        for state, ref, settled in (("failed", False, time.time()), ("conflict", True, time.time() - 30 * 86400),
                                    ("landed", True, time.time()), ("removed", True, time.time())):
            with self.subTest(state=state, ref=ref):
                shutil.rmtree(self.store, ignore_errors=True)
                self.entry("work-1", state, ref=ref, settled=settled)
                self.assertIsNone(self.context())

    def test_another_branchs_entries_are_not_this_sessions(self):
        self.entry("other-1", "failed", branch="other", directory=str(self.root / "elsewhere"))
        self.assertIsNone(self.context())
        # The same branch checked out in another worktree is the same work.
        self.entry("work-1", "conflict", directory=str(self.root / "elsewhere"), why="file conflicts")
        self.assertIn("work-1", self.context())

    def test_an_earlier_sessions_entry_from_this_folder_on_another_branch_is_not_this_sessions(self):
        # Claude Code gives a finished session's worktree folder to a new session, on a branch of its own.
        self.entry("earlier-1", "failed", branch="earlier", why="its gate failed")
        self.assertIsNone(self.context())
        # Mid-rebase the checkout is on no branch, and the folder's entries are still its own.
        self.git(self.linked, "checkout", "-q", "--detach")
        self.assertIn("earlier-1", self.context())

    def test_a_repository_without_a_queue_is_not_given_one(self):
        self.assertIsNone(self.context())
        self.assertFalse(self.store.exists())
        self.assertIsNone(self.context(self.root))

    def test_unreadable_input_and_entries_say_nothing(self):
        (self.store / "entries").mkdir(parents=True)
        (self.store / "entries" / "broken.json").write_text("{")
        self.assertIsNone(self.context())
        output = io.StringIO()
        # Unreadable input leaves the hook the process's directory, which must not be a real worktree with real entries.
        with patch.object(sys, "stdin", io.StringIO("not json")), contextlib.redirect_stdout(output), \
                contextlib.chdir(self.root):
            self.assertEqual(cli.main(["hook", "session-start"]), 0)
        self.assertEqual(output.getvalue(), "")


class OutdatedRule(SessionStart):
    def write(self, text, name="AGENTS.md"):
        (self.linked / name).write_text(text)

    def test_an_intact_block_from_another_version_is_named_once_with_setup(self):
        self.write("Mine.\n\n" + agent_setup.block("Never push to main. An older rule.\n"))
        said = self.context()
        self.assertIn("AGENTS.md", said)
        self.assertIn("qk agents setup", said)
        self.assertIn("Do not run it yourself", said)
        self.assertEqual(len(said.splitlines()), 1)

    def test_the_current_rule_edited_blocks_and_no_block_say_nothing(self):
        self.write(agent_setup.block(agent_setup.RULE))
        self.assertIsNone(self.context())
        edited = agent_setup.block("An older rule.\n").replace("An older", "An edited")
        self.write(edited)
        self.assertIsNone(self.context())
        self.write("Nothing about queues here.\n")
        self.assertIsNone(self.context())

    def test_the_rule_is_judged_against_the_projects_integration(self):
        (self.linked / "queuekeeper.json").write_text(json.dumps({"integration": "pull-request"}))
        self.write(agent_setup.block(agent_setup.RULE))
        self.assertIn("qk agents setup", self.context())
        self.write(agent_setup.block(agent_setup.PULL_REQUEST_RULE))
        self.assertIsNone(self.context())

    def test_a_plugins_part_of_the_rule_counts_and_one_that_does_not_load_says_nothing(self):
        (self.linked / "queuekeeper.json").write_text(json.dumps({"simulatorPool": "Example"}))
        self.write(agent_setup.block(agent_setup.RULE))
        self.assertIn("qk agents setup", self.context())
        self.write(agent_setup.block(agent_setup.rule_for(self.linked)[1]))
        self.assertIsNone(self.context())
        self.entry("work-1", "failed", why="The gate failed")
        with patch.object(agent_hooks.plugins, "load", side_effect=ImportError("broken")):
            self.assertIn("work-1", self.context())

    def test_it_follows_a_queue_notice_and_needs_no_queue(self):
        self.write(agent_setup.block("An older rule.\n"), "CLAUDE.md")
        self.assertIn("CLAUDE.md", self.context())
        self.assertFalse(self.store.exists())
        self.entry("work-1", "failed", why="The gate failed")
        said = self.context()
        self.assertIn("work-1", said)
        self.assertIn("qk agents setup", said)


class Guard(Repository):
    def decision(self, command, directory=None, *, queue_advice=True):
        found = self.hook("pre-tool-use", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                           "tool_input": {"command": command}, "cwd": str(directory or self.linked)})
        if found is None: return None
        self.assertEqual(found["hookSpecificOutput"]["permissionDecision"], "deny")
        if queue_advice:
            self.assertIn("qk land --wait", found["hookSpecificOutput"]["permissionDecisionReason"])
        return found["hookSpecificOutput"]["permissionDecisionReason"]

    def test_landing_on_main_by_hand_is_refused(self):
        for command in ("git push origin main", "git push origin HEAD:main", "git push -f origin work:refs/heads/main",
                        "git push origin +main", "git push origin :main", "git push --all origin",
                        "git -C . push origin main", "FOO=1 sudo git push origin main",
                        "make && git push origin main > push.log 2>&1", "bash -c 'git push origin main'",
                        "git commit -m 'one\ntwo'\ngit push origin main", "git update-ref refs/heads/main HEAD",
                        "git branch -f main HEAD", "gh pr merge 12 --squash", "cd ../main && git merge work",
                        f"git -C {self.main} merge work"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.decision(command))

    def test_a_push_to_an_unconfigured_checkout_keeps_the_refusal_without_queue_advice(self):
        other = self.root / "other checkout"
        self.git(self.root, "init", "-q", "-b", "main", str(other))
        nested = other / "nested"
        nested.mkdir()
        for command in (f"cd '{nested}' && git push origin HEAD:main",
                        f"git -C '{other}' -C nested push origin HEAD:main",
                        f'''bash -c "cd '{nested}' && git push origin HEAD:main"'''):
            with self.subTest(command=command):
                why = self.decision(command, queue_advice=False)
                self.assertIn("git push would update main", why)
                self.assertIn(str(other), why)
                self.assertIn("no known queuekeeper.json", why)
                self.assertIn("follow the target repository's integration rules", why)
                self.assertNotIn("qk land", why)

    def test_the_target_branch_can_supply_its_first_queuekeeper_configuration(self):
        other = self.root / "adopting"
        self.git(self.root, "init", "-q", "-b", "work", str(other))
        (other / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "adopting",
                                                            "lanes": {"gate": {"command": ["true"]}}}))
        self.git(other, "add", "queuekeeper.json")
        self.git(other, "commit", "-q", "-m", "Adopt Queuekeeper")
        (other / "queuekeeper.json").unlink()
        why = self.decision(f"git -C '{other}' push origin HEAD:main")
        self.assertIn("qk land --wait", why)

    def test_the_target_fetched_main_controls_its_integration_mode(self):
        other = self.root / "reviews"
        self.git(self.root, "init", "-q", "-b", "main", str(other))
        config = other / "queuekeeper.json"
        config.write_text(json.dumps({"schemaVersion": 1, "name": "reviews", "integration": "pull-request"}))
        self.git(other, "add", "queuekeeper.json")
        self.git(other, "commit", "-q", "-m", "Use pull requests")
        self.git(other, "update-ref", "refs/remotes/origin/main", "HEAD")
        config.unlink()
        why = self.decision(f"git -C '{other}' push origin HEAD:main", queue_advice=False)
        self.assertIn("changes reach main only through a pull request", why)
        self.assertNotIn("qk land", why)

    def test_a_repository_override_or_an_unreadable_configuration_keeps_the_refusal(self):
        for command in ("git --git-dir=unknown push origin HEAD:main",
                        "GIT_DIR=unknown git push origin HEAD:main",
                        "GIT_WORK_TREE=unknown sh -c 'git push origin HEAD:main'",
                        "gh pr merge --repo owner/repo 12"):
            with self.subTest(command=command):
                why = self.decision(command, queue_advice=False)
                self.assertIn("could not identify a local target checkout", why)
                self.assertNotIn("qk land", why)
        (self.linked / "queuekeeper.json").write_bytes(b"\xff")
        why = self.decision("git push origin HEAD:main", queue_advice=False)
        self.assertIn("could not read the target's queuekeeper.json", why)
        self.assertNotIn("qk land", why)

    def test_ordinary_work_passes(self):
        for command in ("git push origin work", "git push -u origin HEAD", "git merge origin/main", "git status",
                        "echo 'git push origin main'", "git commit -m 'never git push origin main'",
                        "qk land --wait --json", "gh pr view 12", "git log main", "git branch -d other",
                        "cd ../main && git merge --abort", "git push origin main-notes", "echo \"unclosed"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))

    def test_a_push_or_merge_after_a_switch_in_the_same_command_is_judged_by_the_branch_switched_to(self):
        """With main checked out, an agent's chained switch then push or merge touches the branch it switched to, not
        main (vocaro/queuekeeper#390)."""
        self.git(self.main, "branch", "-q", "feature")
        for command in ("git switch -q feature; echo f >> f.txt; git commit -qam f; git push -q",
                        "git switch -qc fresh HEAD; git merge -q --no-ff --no-edit work",
                        "git checkout -q feature && git push", "git checkout -b other && git merge work",
                        "git switch --detach HEAD && git merge work", "bash -c 'git switch -q feature; git push'",
                        "git switch -q feature; git push origin HEAD"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command, self.main))
        # Back on main, or never off it, is still refused; so is a branch switched to in another checkout.
        for command in ("git switch -q feature; git switch -q main; git push",
                        "git checkout -- file && git push", "git switch -q feature; git push origin main",
                        f"git -C {self.linked} switch -q feature; git merge work"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.decision(command, self.main))
        # A switch whose branch the guard cannot read is judged by the branch checked out now, which it says.
        why = self.decision("git switch -q not-a-branch; git push", self.main, queue_advice=False)
        self.assertIn("judged by the branch checked out now, main", why)
        self.assertIn("could not identify the target branch", why)
        self.assertNotIn("qk land", why)

    def test_a_bare_push_is_refused_where_it_would_reach_main(self):
        self.assertIsNotNone(self.decision("git push", self.main))
        self.assertIsNone(self.decision("git push"))
        # A branch made from origin/main that tracks it, under push.default upstream, pushes to main.
        origin = self.root / "origin.git"
        self.git(self.root, "init", "-q", "--bare", str(origin))
        self.git(self.main, "remote", "add", "origin", str(origin))
        self.git(self.main, "push", "-q", "origin", "main")
        self.git(self.linked, "fetch", "-q", "origin")
        self.git(self.linked, "branch", "-q", "--set-upstream-to", "origin/main")
        self.git(self.linked, "config", "push.default", "upstream")
        self.assertIsNotNone(self.decision("git push"))

    def remote_ahead(self):
        """Give main an origin it tracks whose main is one commit ahead, fetched but not merged, and give work a
        commit the origin lacks."""
        origin = self.root / "origin.git"
        self.git(self.root, "init", "-q", "--bare", str(origin))
        self.git(self.main, "remote", "add", "origin", str(origin))
        self.git(self.main, "push", "-q", "-u", "origin", "main")
        other = self.root / "other"
        self.git(self.root, "clone", "-q", "-b", "main", str(origin), str(other))
        (other / "file").write_text("two\n")
        self.git(other, "commit", "-q", "-am", "Second")
        self.git(other, "push", "-q", "origin", "main")
        self.git(self.main, "fetch", "-q", "origin")
        (self.linked / "file").write_text("local\n")
        self.git(self.linked, "commit", "-q", "-am", "Local")

    def test_main_may_fast_forward_to_the_remotes_main(self):
        self.remote_ahead()
        for command in ("git merge --ff-only origin/main", "git merge --ff-only refs/remotes/origin/main",
                        "git merge -q --ff-only origin/main~1", "git merge --ff-only", "git pull --ff-only",
                        "git pull --ff-only origin", "git pull --ff-only -q origin main",
                        f"git -C {self.main} merge --ff-only origin/main"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command, self.main))
        self.git(self.main, "config", "pull.ff", "only")
        self.assertIsNone(self.decision("git pull", self.main))

    def test_main_may_not_merge_or_pull_anything_else(self):
        self.remote_ahead()
        for command in ("git merge origin/main", "git merge --ff-only work", "git merge --ff-only origin/main work",
                        "git merge --ff-only --squash origin/main", "git merge --ff-only -m x origin/main",
                        "git merge --ff-only nowhere", "git pull", "git pull origin main", "git pull --rebase",
                        "git pull --ff-only --rebase", "git pull --ff-only origin work",
                        "git pull --ff-only origin work:main", "git pull --ff-only elsewhere main",
                        "git pull --ff-only --ff"):
            with self.subTest(command=command):
                self.assertIn("fast-forwarding", self.decision(command, self.main))
        self.assertIsNone(self.decision("git pull origin main"))

    def test_without_a_remote_main_no_merge_into_main_passes(self):
        self.assertIsNotNone(self.decision("git merge --ff-only work", self.main))
        self.assertIsNotNone(self.decision("git pull --ff-only", self.main))

    def test_a_pull_request_project_is_pointed_to_a_pull_request(self):
        (self.linked / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "x",
                                                                  "integration": "pull-request"}))
        for command in ("git push origin main", "gh pr merge 12 --squash"):
            with self.subTest(command=command):
                found = self.hook("pre-tool-use", {"tool_name": "Bash", "tool_input": {"command": command},
                                                   "cwd": str(self.linked)})
                why = found["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertEqual(found["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("open a pull request", why)
                self.assertNotIn("qk land", why)
        self.assertIsNone(self.decision("git push origin work"))
        # The main checkout, whose queuekeeper.json does not say so, still lands through the queue.
        self.assertIsNotNone(self.decision("git push origin main", self.main))

    def test_a_pull_request_queue_project_is_pointed_to_a_labeled_pull_request(self):
        (self.linked / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "x",
                                                                  "integration": "pull-request-queue"}))
        found = self.hook("pre-tool-use", {"tool_name": "Bash", "tool_input": {"command": "git push origin main"},
                                           "cwd": str(self.linked)})
        why = found["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("labels for the merge queue", why)
        self.assertNotIn("qk land --wait", why)

    def test_an_agent_may_not_add_the_queue_label_in_a_pull_request_queue_project(self):
        """The label is a person's approval, and the queue merges what carries it (vocaro/queuekeeper#391)."""
        def decided(command, config):
            (self.linked / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "x", **config}))
            found = self.hook("pre-tool-use", {"tool_name": "Bash", "tool_input": {"command": command},
                                               "cwd": str(self.linked)})
            return found and found["hookSpecificOutput"]["permissionDecisionReason"]
        queue_mode = {"integration": "pull-request-queue"}
        for command in ("gh pr edit 5 --add-label queue", "gh pr edit 5 --add-label=bug,queue",
                        "gh issue edit 5 --add-label queue", "gh pr create --title x --label queue",
                        "gh pr create -l queue", "bash -c 'gh pr edit 5 --add-label queue'",
                        "gh api repos/o/r/issues/5/labels -f 'labels[]=queue'",
                        "gh api --method POST repos/o/r/issues/5/labels --input labels.json",
                        "gh api graphql -f query='mutation { addLabelsToLabelable(input: {}) { clientMutationId } }'"):
            with self.subTest(command=command):
                why = decided(command, queue_mode)
                self.assertIn("leave the label to a person", why)
        for command in ("gh pr edit 5 --remove-label queue", "gh api -X DELETE repos/o/r/issues/5/labels/queue",
                        "gh api repos/o/r/issues/5/labels", "gh pr edit 5 --add-label queued",
                        "gh pr edit 5 --add-label bug", "qk land --pr 5", "gh pr view 5 --json labels"):
            with self.subTest(command=command):
                self.assertIsNone(decided(command, queue_mode))
        # Another label, as pullRequests.label names it; and in other modes a label is no approval.
        self.assertIsNotNone(decided("gh pr edit 5 --add-label ship", {**queue_mode, "pullRequests": {"label": "ship"}}))
        self.assertIsNone(decided("gh pr edit 5 --add-label queue", {**queue_mode, "pullRequests": {"label": "ship"}}))
        self.assertIsNone(decided("gh pr edit 5 --add-label queue", {"integration": "pull-request"}))
        self.assertIsNone(decided("gh pr edit 5 --add-label queue", {}))

    def test_hosted_queue_agents_can_label_but_cannot_merge(self):
        config = {"schemaVersion": 1, "name": "x", "integration": "pull-request-queue",
                  "pullRequests": {"validation": "hosted"}}
        (self.linked / "queuekeeper.json").write_text(json.dumps(config))
        subprocess.run(["git", "-C", str(self.linked), "add", "queuekeeper.json"], check=True)
        subprocess.run(["git", "-C", str(self.linked), "commit", "-qm", "Configure hosted validation"], check=True)
        subprocess.run(["git", "-C", str(self.linked), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        self.assertIsNone(self.decision("gh pr edit 5 --add-label queue", self.linked))
        self.assertIn("merges passing batches through GitHub",
                      self.decision("gh pr merge 5", self.linked, queue_advice=False))

    def test_a_sleeping_loop_that_polls_for_a_run_is_refused(self):
        output = "/private/tmp/claude-501/project/session/tasks/b1x2y3.output"
        for command in ('until ! pgrep -f "qk land --wait" >/dev/null; do sleep 15; done; echo ended',
                        f"until grep -q '^exit ' {output}; do sleep 30; done",
                        f"until [ -s {output} ] && grep -q '^exit ' {output}; do sleep 5; done",
                        'until grep -q "queuekeeper unittest: [0-9]* tests" out.txt; do sleep 10; done',
                        "while pgrep -f scripts/qk >/dev/null\ndo\n  sleep 10\ndone",
                        "bash -c 'while true; do ps ax | grep qk; sleep 5; done'"):
            with self.subTest(command=command):
                why = self.decision(command, queue_advice=False)
                self.assertIsNotNone(why)
                self.assertIn("qk queue wait ID", why)
        for command in ('while read p; do kill "$p"; done < pids.txt; sleep 2',
                        "until curl -s localhost:8000; do sleep 1; done", "ps -Ao pid,command | grep scripts/qk",
                        "for i in 1 2; do pgrep qk; sleep 1; done", "while pgrep -f qk; do echo x; done; sleep 3",
                        f"grep -q '^exit ' {output}"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))

    def test_a_followed_file_piped_into_a_reader_that_quits_at_its_first_match_is_refused(self):
        # As a subagent watched its admitted test run: grep exits on the summary, the run's last line, and tail -f
        # waits for a next write that never comes (vocaro/queuekeeper#548's session, 2026-12-17).
        summary = '"queuekeeper unittest: .* tests"'
        for command in (f"tail -f /private/tmp/scratchpad/i548-t5.txt | grep -m1 {summary}",
                        f"tail -f out.txt | grep -m1 {summary}; tail -n 6 out.txt",
                        "tail -F run.log | grep -q 'exit 0'", "tail -n 0 -f run.log |& head -1",
                        "tail -f run.log | grep --line-buffered FAIL | head -n 1",
                        "tail --follow=name run.log | egrep --max-count=1 'OK|FAILED'",
                        "tail -f run.log | sed -n '/passed/{p;q;}'", "tail -f run.log | awk '/passed/ {print; exit}'",
                        "tail -f run.log | grep -E -m 1 done", "tail -f run.log | rg -qe done",
                        "sh -c 'tail -f run.log | grep -m1 done'"):
            with self.subTest(command=command):
                why = self.decision(command, queue_advice=False)
                self.assertIsNotNone(why)
                self.assertIn("qk progress", why)
        for command in ("tail -f run.log | grep --line-buffered FAIL", "tail -n 20 run.log | head -5",
                        "cat run.log | grep -m1 done", "grep -m1 done run.log", "tail -f run.log | grep -e -m done",
                        "tail -f run.log || grep -m1 done run.log", "tail -f run.log; grep -m1 done run.log",
                        "tail -f run.log >| copy.log; head -1 copy.log", "tail -n 6 run.log | head -1"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))

    # vocaro/queuekeeper#676
    MAKING = ("xcrun simctl create Mine iPhone-17-Pro iOS-27-2", "simctl clone UDID Mine",
              "/Applications/Xcode.app/Contents/Developer/usr/bin/simctl create Mine iPhone-17-Pro",
              "xcrun --sdk iphonesimulator simctl --set /tmp/set create Mine iPhone-17-Pro",
              "DEVELOPER_DIR=/X xcrun simctl create Mine iPhone-17-Pro > udid.txt", "bash -c 'xcrun simctl create Mine T'",
              "zsh -lc 'cd /tmp && xcrun simctl create Mine T'", "udid=$(xcrun simctl create Mine T)",
              'udid="$(xcrun simctl create "My Phone" T)" && xcrun simctl boot "$udid"',
              "for n in 1 2; do xcrun simctl create Mine$n T; done", "if ! xcrun simctl create Mine T; then exit 1; fi",
              "qk admit --here -- xcrun simctl create Mine T", "python3 scripts/qk admit -- bash -c 'xcrun simctl clone A B'",
              "cat > run.sh <<'EOF'\nset -e\nxcrun simctl create Mine T\nEOF")

    def pool(self, folder, **settings):
        os.environ.pop("CLAUDE_PROJECT_DIR", None)  # The outer agent's own project, when a hook's environment gives it.
        (folder / "queuekeeper.json").write_text(json.dumps({"name": "guard-fixture", **settings}))

    def test_making_a_simulator_is_refused_in_a_project_with_a_pool(self):
        self.pool(self.linked, simulatorPool="Example")
        for command in self.MAKING:
            with self.subTest(command=command):
                said = self.decision(command, queue_advice=False)
                self.assertIsNotNone(said)
                for part in ("outside the Example pool", "qk apple simulator-pool take --device", "qk apple simulator-pool release UDID"):
                    self.assertIn(part, said)

    def test_reading_simulators_and_queuekeepers_own_commands_pass(self):
        self.pool(self.linked, simulatorPool="Example")
        for command in ("xcrun simctl list devices -j", "xcrun simctl help create", "xcrun simctl io UDID screenshot create.png",
                        "xcrun simctl boot UDID", "xcrun simctl delete UDID", "xcrun simctl listapps clone", "xcrun --find simctl",
                        "qk admit --here -- qk apple simulator-pool take --device iPhone-17-Pro --runtime iOS-27-2",
                        "python3 scripts/qk apple simulator-tests --scheme Example --device iPhone-17-Pro",
                        "qk apple simulator-pool template --device iPhone-17-Pro --runtime iOS-27-2 # simctl create",
                        "grep -rn 'simctl create' src", "git commit -m 'Refuse simctl create and clone'",
                        "gh issue comment 1 --body \"simctl create is refused\"", "xcrun simctl create 'unclosed"):
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))

    def test_projects_without_a_pool_may_make_simulators(self):
        self.pool(self.linked)
        with patch.object(agent_hooks.plugins, "load", wraps=agent_hooks.plugins.load) as load:
            for command in self.MAKING:
                with self.subTest(command=command):
                    self.assertIsNone(self.decision(command))
            self.assertEqual([call.args[0] for call in load.call_args_list if call.args[0]], [])

    def test_the_sessions_project_counts_when_the_command_runs_outside_any(self):
        self.pool(self.linked, simulatorPool="Example")
        self.assertIsNone(self.decision("xcrun simctl create Mine T", self.root))
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.linked)}):
            self.assertIn("Example pool", self.decision("xcrun simctl create Mine T", self.root, queue_advice=False))

    def test_only_a_command_that_could_make_a_simulator_loads_the_plugin(self):
        self.pool(self.linked, simulatorPool="Example")
        with patch.object(agent_hooks.plugins, "load") as load, patch.object(agent_hooks, "project_settings") as settings:
            for command in ("make test", "xcrun simctl list devices", "git clone URL"):
                self.assertIsNone(self.decision(command))
            load.assert_not_called()
            settings.assert_not_called()

    def test_a_plugin_that_does_not_load_lets_the_command_through(self):
        self.pool(self.linked, simulatorPool="Example")
        with patch.object(agent_hooks.plugins, "load", side_effect=ImportError("broken")), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertIsNone(self.decision("xcrun simctl create Mine T"))
        self.assertIn("broken", said.getvalue())

    def test_other_tools_and_the_owners_switch_pass(self):
        found = self.hook("pre-tool-use", {"tool_name": "Write", "tool_input": {"command": "git push origin main"}})
        self.assertIsNone(found)
        with patch.dict(os.environ, {agent_hooks.GUARD_SWITCH: "off"}):
            self.assertIsNone(self.decision("git push origin main"))

    def test_what_codex_sends_is_read_and_refused_as_codex_honors(self):
        # vocaro/queuekeeper#734: the fields of codex-rs/hooks/schema/generated at 0.177.3, whose output schemas allow no
        # field but their own, and which blocks a command only for "deny" with a reason that is not empty.
        common = {"session_id": "0199", "transcript_path": None, "cwd": str(self.linked), "model": "gpt",
                  "permission_mode": "default"}
        call = {**common, "hook_event_name": "PreToolUse", "turn_id": "1", "tool_use_id": "call-1", "tool_name": "Bash",
                "tool_target_is_remote": False, "review_only": False}
        found = self.hook("pre-tool-use", {**call, "tool_input": {"command": "git push origin main"}})
        self.assertEqual(set(found), {"hookSpecificOutput"})
        self.assertEqual(set(found["hookSpecificOutput"]), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual(found["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(found["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("qk land --wait", found["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIsNone(self.hook("pre-tool-use", {**call, "tool_input": {"command": "git status"}}))
        self.assertIsNone(self.hook("pre-tool-use", {**call, "tool_name": "apply_patch",
                                                     "tool_input": {"command": "*** Begin Patch"}}))
        (self.linked / "AGENTS.md").write_text(agent_setup.block("Never push to main.\n"))
        found = self.hook("session-start", {**common, "hook_event_name": "SessionStart", "source": "startup"})
        self.assertEqual(set(found), {"hookSpecificOutput"})
        self.assertEqual(set(found["hookSpecificOutput"]), {"hookEventName", "additionalContext"})

    def test_an_unknown_hook_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["hook", "stop"]), 2)


if __name__ == "__main__":
    unittest.main()
