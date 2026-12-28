"""`qk pr check`: a pull request's lanes run on its merge with the base, and each result is posted as a commit status
(vocaro/queuekeeper#375). gh is a fake that records what it is asked; origin is a bare repository on disk."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli, pull_requests

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
case "$1 $2" in
  "pr view") cat "$FAKE_GH_PR" ;;
  "pr list") cat "${FAKE_GH_LIST:-$FAKE_GH_PR}" ;;
  "auth status") [ -z "$FAKE_GH_SIGNED_OUT" ] || { echo "You are not logged into any GitHub hosts." >&2; exit 1; } ;;
  "api --paginate") cat "$FAKE_GH_EVENTS" ;;
  "api repos/"*"/activity?"*) [ -e "$FAKE_GH_PUSHES" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    cat "$FAKE_GH_PUSHES" ;;
  "api repos/"*"/permission") [ -s "$FAKE_GH_PERMISSION" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    cat "$FAKE_GH_PERMISSION" ;;
  "api --method") exit "${FAKE_GH_POST_STATUS:-0}" ;;
  *) echo "fake gh: unexpected $*" >&2; exit 1 ;;
esac
"""


class PullRequestCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        bin_ = self.root / "bin"
        bin_.mkdir()
        host_isolation.executable(bin_ / "gh", FAKE_GH)
        self.log, self.request = self.root / "gh.log", self.root / "pr.json"
        self.events, self.pushes, self.permission = (self.root / name for name in ("events", "pushes", "permission"))
        identity = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
                    "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test",
                    "GIT_COMMITTER_EMAIL": "test@example.com"}
        without = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.enterContext(patch.dict(os.environ, {**without, **identity, "PATH": f"{bin_}:{os.environ['PATH']}",
                                                  "FAKE_GH_LOG": str(self.log), "FAKE_GH_PR": str(self.request),
                                                  "FAKE_GH_EVENTS": str(self.events), "FAKE_GH_PUSHES": str(self.pushes),
                                                  "FAKE_GH_PERMISSION": str(self.permission)},
                                     clear=True))
        self.origin, self.project = self.root / "origin.git", self.root / "project"
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.root, "init", "-q", "-b", "main", str(self.project))
        self.git(self.project, "remote", "add", "origin", str(self.origin))
        self.write("queuekeeper.json", json.dumps({"schemaVersion": 1, "name": "x", "integration": "pull-request",
                                                    "lanes": {"gate": {"command": ["true"]},
                                                              "build": {"command": ["true"]}}}))
        self.write("shared", "one\n")
        self.commit("First")
        self.git(self.project, "push", "-q", "origin", "main")
        # The pull request's branch changes a file of its own; main moves on after it forked.
        self.git(self.project, "checkout", "-q", "-b", "feature")
        self.write("feature", "new\n")
        self.head = self.commit("Feature")
        self.git(self.project, "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
        self.git(self.project, "checkout", "-q", "main")
        self.write("later", "main moved\n")
        self.commit("Later")
        self.git(self.project, "push", "-q", "origin", "main")
        self.git(self.project, "checkout", "-q", "feature")
        self.pull_request()
        self.approve()
        self.ran = []

    def git(self, directory, *words):
        return subprocess.run(["git", "-C", str(directory), *words], check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, name, text):
        (self.project / name).write_text(text)

    def commit(self, message):
        self.git(self.project, "add", "-A")
        self.git(self.project, "commit", "-q", "-m", message)
        return self.git(self.project, "rev-parse", "HEAD")

    def pull_request(self, **fields):
        self.request.write_text(json.dumps({"number": 7, "headRefOid": self.head, "baseRefName": "main",
                                            "url": "https://github.com/o/r/pull/7", "state": "OPEN", "isDraft": False,
                                            "headRefName": "feature", "headRepository": {"name": "r"},
                                            "headRepositoryOwner": {"login": "o"}, **fields}))

    def approve(self, *events, pushed="2026-12-01T10:00:00Z", after=None, permission="write"):
        """What GitHub records of the pull request: each (time, label, who) labeling, one after the push by default;
        when its branch was last pushed, and to what; and the access of whoever is asked about."""
        events = events or (("2026-12-01T11:00:00Z", "queue", "owner"),)
        self.events.write_text(json.dumps([[{"event": "labeled", "created_at": at, "label": {"name": label},
                                             "actor": {"login": who} if who else None} for at, label, who in events]]))
        self.pushes.write_text(json.dumps([{"after": after or self.head, "timestamp": pushed}] if pushed else []))
        self.permission.write_text(json.dumps({"permission": permission}) if permission else "")

    def lane(self, *statuses):
        """Patch the lane runner to exit with statuses in turn, recording each lane and what its tree held."""
        answers = iter(statuses)

        def run(checkout, lane):
            self.ran.append((lane, sorted(path.name for path in checkout.iterdir() if path.name != ".git")))
            return next(answers)
        return patch.object(pull_requests, "run_lane", run)

    def qk(self, *words):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = cli.main(["--project", str(self.project), "pr", "check", *words])
        return status, output.getvalue()

    def posted(self):
        """(state, context, description) of each status posted, in order."""
        found = []
        for line in self.log.read_text().splitlines() if self.log.exists() else []:
            if not line.startswith("api --method POST"): continue
            words = dict(part.split("=", 1) for part in line.split(" -f ")[1:])
            self.assertIn(f"/statuses/{self.head}", line)
            found.append((words["state"], words["context"], words["description"]))
        return found

    def test_a_passing_gate_is_posted_pending_then_success_on_the_head(self):
        with self.lane(0): status, said = self.qk("7")
        self.assertEqual(status, 0, said)
        # The lane ran on the merge: the pull request's file and main's later one both.
        self.assertEqual(self.ran, [("gate", ["feature", "later", "queuekeeper.json", "shared"])])
        self.assertEqual([(state, context) for state, context, _ in self.posted()],
                         [("pending", "queuekeeper/gate"), ("success", "queuekeeper/gate")])
        self.assertIn("pr view 7 --json", self.log.read_text())

    def test_a_requirement_on_the_merge_stops_every_lane_before_plugins_and_launchers(self):
        data = json.loads((self.project / "queuekeeper.json").read_text())
        data["lanes"]["gate"]["isolation"] = {"kind": "clean-vm", "profile": "cli-v1"}
        self.write("queuekeeper.json", json.dumps(data))
        self.head = self.commit("Require a fresh guest")
        self.git(self.project, "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        with self.lane(), patch.object(cli, "load_plugins") as load:
            status, said = self.qk("7", "--lane", "build", "--lane", "gate")
            load.assert_not_called()
        self.assertEqual(status, 78, said)
        self.assertIn("clean-vm:cli-v1", said)
        self.assertEqual(self.ran, [])
        self.assertEqual(self.posted(), [])

    def test_a_pass_says_when_the_pull_request_changes_what_the_lane_runs(self):
        data = json.loads((self.project / "queuekeeper.json").read_text())
        data["lanes"]["gate"]["command"] = ["echo", "nothing"]
        self.write("queuekeeper.json", json.dumps(data))
        self.head = self.commit("Loosen the gate")
        self.git(self.project, "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        with self.lane(0, 0): status, said = self.qk("7", "--lane", "build", "--lane", "gate")
        self.assertEqual(status, 0, said)
        self.assertIn("the pull request changes what gate runs", said)
        passed = {context: description for state, context, description in self.posted() if state == "success"}
        self.assertNotIn("changes what", passed["queuekeeper/build"])
        self.assertIn("; the pull request changes what gate runs", passed["queuekeeper/gate"])

    def test_each_lane_named_gets_its_own_context_and_a_failure_fails_the_check(self):
        with self.lane(0, 1): status, said = self.qk("--lane", "build", "--lane", "gate")
        self.assertEqual(status, 1, said)
        self.assertEqual([(state, context) for state, context, _ in self.posted()],
                         [("pending", "queuekeeper/build"), ("success", "queuekeeper/build"),
                          ("pending", "queuekeeper/gate"), ("failure", "queuekeeper/gate")])
        self.assertIn("pr view --json", self.log.read_text())

    def test_a_run_with_no_verdict_stays_pending_never_success(self):
        for code in (3, 75, 127, -15):
            with self.subTest(code=code):
                self.log.unlink(missing_ok=True)
                with self.lane(code): status, said = self.qk("7")
                self.assertEqual(status, 75, said)
                self.assertEqual([state for state, _, _ in self.posted()], ["pending", "pending"])
                self.assertIn("no verdict", self.posted()[-1][2])

    def test_a_head_that_conflicts_with_its_base_fails_without_running(self):
        self.git(self.project, "checkout", "-q", "main")
        self.write("feature", "main's own\n")
        self.commit("Conflicting")
        self.git(self.project, "push", "-q", "origin", "main")
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1, said)
        self.assertEqual(self.ran, [])
        self.assertEqual([(state, context) for state, context, _ in self.posted()], [("failure", "queuekeeper/gate")])
        self.assertIn("conflicts with main in feature: rebase its branch onto main and push it", self.posted()[0][2])
        self.assertNotIn("commit the result", self.posted()[0][2])
        # The kept checkout is left with no merge in progress, ready for the next check.
        checkout = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER / "7"
        self.assertEqual(self.git(checkout, "status", "--porcelain"), "")

    HOOKS = ("post-checkout", "post-index-change", "reference-transaction", "pre-merge-commit", "prepare-commit-msg",
             "commit-msg", "post-merge", "post-commit")

    def tracked_hooks(self):
        """Give the pull request hooks of its own, in the folder a relative core.hooksPath names, and return the file
        that each writes its name to when it runs."""
        ran = self.root / "hooks-ran"
        self.git(self.project, "config", "core.hooksPath", "hooks")
        (self.project / "hooks").mkdir()
        for name in self.HOOKS:
            host_isolation.executable(self.project / "hooks" / name, f"#!/bin/sh\necho {name} >> '{ran}'\n")
        self.git(self.project, "add", "-A")
        self.git(self.project, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "Hooks")
        self.head = self.git(self.project, "rev-parse", "HEAD")
        self.git(self.project, "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        ran.unlink(missing_ok=True)
        return ran

    def on_main(self, name, text):
        """Commit and push a file on main, running no hook, and return to the pull request's branch."""
        quiet = ("-c", "core.hooksPath=/dev/null")
        self.git(self.project, *quiet, "checkout", "-q", "main")
        self.write(name, text)
        self.git(self.project, *quiet, "add", "-A")
        self.git(self.project, *quiet, "commit", "-q", "-m", f"Change {name}")
        self.git(self.project, *quiet, "push", "-q", "origin", "main")
        self.git(self.project, *quiet, "checkout", "-q", "feature")

    def kept(self):
        return Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER / "7"

    def test_preparing_the_merge_runs_no_hook_of_the_pull_request(self):
        ran = self.tracked_hooks()
        # The second check starts from the first one's merge, which holds the hooks already.
        for _ in range(2):
            with self.lane(0): status, said = self.qk("7")
            self.assertEqual(status, 0, said)
            self.assertIn("hooks", self.ran[-1][1])
            self.assertFalse(ran.exists(), ran.exists() and ran.read_text())

    def test_a_conflicting_head_runs_no_hook_and_leaves_none_of_its_files(self):
        ran = self.tracked_hooks()
        self.on_main("feature", "main's own\n")
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1, said)
        self.assertIn("conflicts with main in feature:", said)
        self.assertFalse(ran.exists(), ran.exists() and ran.read_text())
        self.assertFalse((self.kept() / "hooks").exists())

    def test_isolation_is_decided_before_any_file_of_the_pull_request_is_written(self):
        """Whether main, the pull request or this Mac's operator requires it: a filter that the checkout's Git
        configuration names by a relative path would otherwise run the pull request's copy."""
        plain = json.loads((self.project / "queuekeeper.json").read_text())
        required = json.loads(json.dumps(plain))
        requirement = {"kind": "clean-vm", "profile": "cli-v1"}
        required["lanes"]["gate"]["isolation"] = requirement
        ran = self.tracked_hooks()

        def refused():
            for _ in range(2):
                with self.lane(): status, said = self.qk("7")
                self.assertEqual(status, 78, said)
                self.assertIn("Nothing ran", said)
                self.assertFalse(ran.exists(), ran.exists() and ran.read_text())
                self.assertEqual({name for name in ("feature", "hooks") if (self.kept() / name).exists()}, set())
                self.assertEqual(self.posted(), [])
        with self.subTest("operator"):
            policy = {"gate": pull_requests.isolation.requirement("gate", requirement)}
            with patch.object(pull_requests.isolation, "operator", return_value=policy): refused()
        with self.subTest("pull request"):
            before = self.head
            self.write("queuekeeper.json", json.dumps(required))
            self.git(self.project, "-c", "core.hooksPath=/dev/null", "commit", "-qam", "Require a fresh guest")
            self.head = self.git(self.project, "rev-parse", "HEAD")
            self.git(self.project, "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
            self.pull_request()
            ran.unlink(missing_ok=True)
            refused()
            self.git(self.project, "-c", "core.hooksPath=/dev/null", "reset", "-q", "--hard", before)
            self.git(self.project, "-c", "core.hooksPath=/dev/null", "push", "-q", "-f", "origin", f"{before}:refs/pull/7/head")
            self.head = before
            self.pull_request()
        with self.subTest("main"):
            self.on_main("queuekeeper.json", json.dumps(required))
            ran.unlink(missing_ok=True)
            refused()

    def test_a_merge_git_cannot_attempt_is_not_called_a_conflict(self):
        real = pull_requests.git

        def broken(directory, *words, env=None):
            return (128, "", "fatal: out of memory") if words[0] == "merge-tree" else real(directory, *words, env=env)
        with patch.object(pull_requests, "git", broken), self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1, said)
        self.assertIn("could not merge pull request 7 into main: fatal: out of memory", said)
        # Posted once, so that the launcher's look leaves the head alone, and without Git's own words.
        self.assertEqual(self.posted(), [("error", "queuekeeper/gate", "Git could not prepare the merge with main "
                                          "(exit 128): run qk pr check 7 to see why")])

    def test_a_history_unrelated_to_the_base_posts_an_error(self):
        self.git(self.project, "checkout", "-q", "--orphan", "elsewhere")
        self.head = self.commit("Unrelated")
        self.git(self.project, "push", "-q", "-f", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1, said)
        self.assertIn("unrelated histories", said)
        self.assertEqual([state for state, _, _ in self.posted()], ["error"])

    def test_programs_git_is_configured_to_run_from_the_tree_wait_for_isolation(self):
        """A relative path in Git's configuration names a file of the tree checked out: the pull request's copy, on a
        first check from its own branch and in a checkout that an earlier check left on its merge."""
        ran = self.root / "program-ran"

        def program(who):
            host_isolation.executable(self.project / "program", f"#!/bin/sh\necho {who} $1 >> '{ran}'\n"
                                      "[ \"$1\" = smudge ] && cat\nexit 0\n")
        self.git(self.project, "checkout", "-q", "main")
        program("base")
        self.write(".gitattributes", "*.dat filter=tracked\n")
        self.write("a.dat", "1\n")
        self.commit("A program")
        self.git(self.project, "push", "-q", "origin", "main")
        self.git(self.project, "checkout", "-q", "feature")
        self.git(self.project, "merge", "-q", "main")
        program("theirs")
        self.write("a.dat", "2\n")
        self.head = self.commit("Their program")
        self.git(self.project, "push", "-q", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        policy = {"gate": pull_requests.isolation.requirement("gate", {"kind": "clean-vm", "profile": "cli-v1"})}
        for name, settings, hook in (
                ("filter", {"filter.tracked.smudge": "./program smudge"}, False),
                ("monitor", {"core.fsmonitor": "./program"}, True),
                ("hook", {"hook.own.command": "./program hook", "hook.own.event": "post-checkout"}, True)):
            with self.subTest(name):
                for key, value in settings.items(): self.git(self.project, "config", key, value)
                theirs = lambda: "theirs" in (ran.read_text() if ran.exists() else "")
                with patch.object(pull_requests.isolation, "operator", return_value=policy):
                    with self.lane(): status, said = self.qk("7")
                    self.assertEqual(status, 78, said)
                    self.assertFalse(theirs(), "a first check")
                with self.lane(0): status, said = self.qk("7")
                self.assertEqual(status, 0, said)
                if hook: self.assertFalse(theirs(), "a check without isolation")
                ran.unlink(missing_ok=True)
                with patch.object(pull_requests.isolation, "operator", return_value=policy):
                    with self.lane(): status, said = self.qk("7")
                    self.assertEqual(status, 78, said)
                    self.assertFalse(ran.exists(), "a check of a kept checkout")
                for key in settings: self.git(self.project, "config", "--unset", key)
                self.git(self.project, "worktree", "remove", "--force", str(self.kept()))
                ran.unlink(missing_ok=True)

    def test_the_kept_checkout_of_a_merged_or_closed_pull_request_is_removed(self):
        """At the next check, of another pull request, once GitHub no longer lists it as open (vocaro/queuekeeper#393)."""
        with self.lane(0): self.qk("7")
        folder = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER
        self.assertTrue((folder / "7").is_dir())
        # Still open: kept. gh unable to list: kept.
        self.request.write_text(json.dumps([{"number": 7}]))
        self.assertEqual(pull_requests.dispose(self.project), [])
        self.request.write_text("not json")
        self.assertEqual(pull_requests.dispose(self.project), [])
        # While its check runs: kept.
        self.request.write_text(json.dumps([]))
        with open(folder / "7.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(pull_requests.dispose(self.project), [])
        # Merged or closed, and checked while another is: removed, worktree and lock both.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pull_requests.dispose(self.project, keep=8), [7])
        self.assertFalse((folder / "7").exists())
        self.assertFalse((folder / "7.lock").exists())
        self.assertNotIn(str(folder / "7"), self.git(self.project, "worktree", "list"))
        # The pull request being checked is never removed, open or not.
        self.pull_request()
        with self.lane(0): self.qk("7")
        self.request.write_text(json.dumps([]))
        self.assertEqual(pull_requests.dispose(self.project, keep=7), [])

    def test_a_closed_pull_requests_own_checkout_and_lone_locks_go_too(self):
        """Checking a closed pull request, or a look with nothing to check, still tidies (vocaro/queuekeeper#400)."""
        with self.lane(0): self.qk("7")
        folder = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER
        (folder / "3.lock").write_text("")
        # gh views PR 7 as closed, and lists no open pull request.
        self.pull_request(state="CLOSED")
        listed = self.root / "list.json"
        listed.write_text("[]")
        with patch.dict(os.environ, {"FAKE_GH_LIST": str(listed)}): status, said = self.qk("7")
        self.assertEqual(status, 0, said)
        self.assertIn("is closed, so nothing is checked", said)
        self.assertFalse((folder / "7").exists())
        self.assertFalse((folder / "3.lock").exists())
        # With nothing to check, the open look tidies as well.
        self.pull_request()
        with self.lane(0): self.qk("7")
        self.assertTrue((folder / "7").is_dir())
        with patch.dict(os.environ, {"FAKE_GH_LIST": str(listed)}):
            self.assertEqual(pull_requests.check_open(self.project, ["gate"], say=lambda line: None), 0)
        self.assertFalse((folder / "7").exists())

    def test_in_a_pull_request_queue_project_a_check_posts_apart_from_the_queues_status(self):
        """queuekeeper/gate is the queue's there; a check by hand posts queuekeeper/check/LANE (vocaro/queuekeeper#403)."""
        config = json.loads((self.project / "queuekeeper.json").read_text())
        self.git(self.project, "checkout", "-q", "main")
        self.write("queuekeeper.json", json.dumps({**config, "integration": "pull-request-queue"}))
        self.commit("Queue labeled pull requests")
        self.git(self.project, "push", "-q", "origin", "main")
        self.git(self.project, "checkout", "-q", "feature")
        self.git(self.project, "fetch", "-q", "origin")
        self.assertEqual(pull_requests.check_context(self.project), pull_requests.CHECK_CONTEXT)
        with self.lane(0): status, said = self.qk("7")
        self.assertEqual(status, 0, said)
        contexts = [line.split(" -f context=")[1].split(" -f ")[0] for line in self.log.read_text().splitlines()
                    if line.startswith("api --method POST")]
        self.assertEqual(set(contexts), {"queuekeeper/check/gate"})

    def test_the_kept_checkout_is_reused_and_cleaned_between_checks(self):
        with self.lane(0): self.qk("7")
        checkout = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER / "7"
        (checkout / "stray").write_text("left by a build\n")
        with self.lane(0): status, said = self.qk("7")
        self.assertEqual(status, 0, said)
        self.assertEqual(self.ran[-1], ("gate", ["feature", "later", "queuekeeper.json", "shared"]))

    def test_a_check_already_running_is_not_started_twice(self):
        with self.lane(0): self.qk("7")
        lock = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir")) \
            / pull_requests.FOLDER / "7.lock"
        with open(lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 75)
        self.assertIn("being checked already", said)

    def test_a_project_without_a_gate_must_name_its_lanes(self):
        self.write("queuekeeper.json", json.dumps({"schemaVersion": 1, "name": "x", "integration": "pull-request",
                                                    "lanes": {"build": {"command": ["true"]}}}))
        self.head = self.commit("No gate")
        self.git(self.project, "push", "-q", "-f", "origin", f"{self.head}:refs/pull/7/head")
        self.pull_request()
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1)
        self.assertIn("--lane", said)
        with self.lane(): status, said = self.qk("7", "--lane", "nowhere")
        self.assertIn("no lane nowhere", said)

    def test_a_closed_pull_request_is_not_checked(self):
        self.pull_request(state="MERGED")
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 0, said)
        self.assertEqual(self.posted(), [])

    def test_the_queue_takes_an_open_labeled_pull_request_on_main(self):
        self.pull_request(labels=[{"name": "queue"}], isDraft=False, title="Add the feature", headRefName="feature")
        found = pull_requests.for_queue(self.project, 7, "queue")
        self.assertEqual(found, {"number": 7, "head": self.head, "title": "Add the feature", "headRefName": "o/feature",
                                 "url": "https://github.com/o/r/pull/7", "label": "queue"})
        self.assertEqual(pull_requests.merge_message(found), "Merge pull request #7 from o/feature\n\nAdd the feature")
        # As GitHub's own merge subject names it, OWNER/BRANCH, when gh names the head's owner.
        self.pull_request(labels=[{"name": "queue"}], headRefName="feature", headRepositoryOwner={"login": "o"})
        self.assertEqual(pull_requests.for_queue(self.project, 7, "queue")["headRefName"], "o/feature")
        for fields, said in (({"labels": []}, "has no queue label"),
                             ({"labels": [{"name": "queue"}], "isDraft": True}, "is a draft"),
                             ({"labels": [{"name": "queue"}], "baseRefName": "develop"}, "targets develop"),
                             ({"labels": [{"name": "queue"}], "state": "CLOSED"}, "is closed"),
                             ({"labels": [{"name": "queue"}], "headRefOid": "0" * 40}, "land it again")):
            with self.subTest(said=said):
                self.pull_request(**fields)
                self.approve(after=fields.get("headRefOid"))
                with self.assertRaisesRegex(ValueError, said): pull_requests.for_queue(self.project, 7, "queue")
        self.pull_request(labels=[{"name": "queue"}], state="MERGED")
        with self.assertRaises(pull_requests.AlreadyMerged): pull_requests.for_queue(self.project, 7, "queue")
        # Another label name, as pullRequests.label gives.
        self.pull_request(labels=[{"name": "ship-it"}])
        self.approve(("2026-12-01T11:00:00Z", "ship-it", "owner"))
        self.assertEqual(pull_requests.for_queue(self.project, 7, "ship-it")["label"], "ship-it")

    def test_the_label_approves_only_the_commit_it_was_added_to(self):
        """By GitHub's own record of the last push to the branch and of the label, never a commit's date."""
        self.pull_request(labels=[{"name": "queue"}])
        request = {"number": 7, "label": "queue"}
        label = lambda at, who="owner", name="queue": (at, name, who)
        for name, events, fields, said in (
                ("pushed after the label", [label("2026-12-01T09:00:00Z")], {}, "pushed after its queue label"),
                ("pushed in the label's second", [label("2026-12-01T10:00:00Z")], {}, "pushed after its queue label"),
                ("another label since", [label("2026-12-01T09:00:00Z"), label("2026-12-01T11:00:00Z", name="docs")], {},
                 "pushed after its queue label"),
                ("the record still names another commit", [], {"after": "1" * 40}, "no record"),
                ("no push on record", [], {"pushed": None}, "no record"),
                ("labeled by someone who may not write", [], {"permission": "read"}, "not someone with write access"),
                ("labeled by no collaborator", [], {"permission": None}, "not someone with write access"),
                ("labeled again by someone who may not write",
                 [label("2026-12-01T11:00:00Z"), label("2026-12-01T12:00:00Z", None)], {},
                 "not someone with write access"),
                ("no labeling on record", [label("2026-12-01T11:00:00Z", name="docs")], {}, "no record")):
            with self.subTest(name):
                self.approve(*events, **fields)
                with self.assertRaisesRegex(pull_requests.NotApproved, said) as refused:
                    pull_requests.for_queue(self.project, 7, "queue")
                self.assertFalse(refused.exception.unsure)
                approved, why = pull_requests.recheck(self.project, request, self.head)
                self.assertIs(approved, False)
                self.assertIn(said, why)
        # The label taken off and put back after the push approves what was pushed.
        self.approve(label("2026-12-01T09:00:00Z"), label("2026-12-01T10:00:01Z"))
        self.assertEqual(pull_requests.for_queue(self.project, 7, "queue")["head"], self.head)
        self.assertEqual(pull_requests.recheck(self.project, request, self.head), (True, None))
        # Nor has a fork gh may not read, or one that is gone.
        self.pushes.unlink()
        with self.assertRaisesRegex(pull_requests.NotApproved, "no record") as refused:
            pull_requests.for_queue(self.project, 7, "queue")
        self.assertFalse(refused.exception.unsure)
        self.approve()
        self.pull_request(labels=[{"name": "queue"}], headRepository=None)
        with self.assertRaisesRegex(pull_requests.NotApproved, "no record"):
            pull_requests.for_queue(self.project, 7, "queue")

    def test_an_approval_github_cannot_confirm_is_neither_given_nor_refused(self):
        self.pull_request(labels=[{"name": "queue"}])
        for name in ("events", "pushes", "permission"):
            with self.subTest(name):
                self.approve()
                getattr(self, name).write_text("not json")
                with self.assertRaises(pull_requests.NotApproved) as refused:
                    pull_requests.for_queue(self.project, 7, "queue")
                self.assertTrue(refused.exception.unsure)
                self.assertIsNone(pull_requests.recheck(self.project, {"number": 7, "label": "queue"}, self.head)[0])
        # Nor does a lookup that failed before the approval was asked for refuse anything.
        self.approve()
        for name, text in (("no answer", "not json"), ("a head pushed over", None)):
            with self.subTest(name), self.assertRaises(pull_requests.NotApproved) as refused:
                if text: self.request.write_text(text)
                else:
                    self.pull_request(labels=[{"name": "queue"}], headRefOid="0" * 40)
                    self.approve(after="0" * 40)
                pull_requests.for_queue(self.project, 7, "queue")
            self.assertTrue(refused.exception.unsure)

    def test_the_push_is_looked_up_on_the_branch_it_was_made_to(self):
        self.pull_request(labels=[{"name": "queue"}], headRefName="fix/a&b#1", headRepository={"name": "fork"},
                          headRepositoryOwner={"login": "someone"})
        pull_requests.for_queue(self.project, 7, "queue")
        self.assertIn("repos/someone/fork/activity?ref=refs/heads/fix/a%26b%231&per_page=1", self.log.read_text())

    def test_the_queue_rechecks_a_pull_request_before_pushing_it(self):
        request = {"number": 7, "label": "queue"}
        self.pull_request(labels=[{"name": "queue"}])
        self.assertEqual(pull_requests.recheck(self.project, request, self.head), (True, None))
        for fields, said in (({"labels": []}, "taken off"), ({"labels": [{"name": "queue"}], "state": "CLOSED"}, "closed"),
                             ({"labels": [{"name": "queue"}], "headRefOid": "1" * 40}, "pushed again"),
                             ({"labels": [{"name": "queue"}], "isDraft": True}, "became a draft"),
                             ({"labels": [{"name": "queue"}], "baseRefName": "release"}, "now targets")):
            with self.subTest(said=said):
                self.pull_request(**fields)
                approved, why = pull_requests.recheck(self.project, request, self.head)
                self.assertIs(approved, False)
                self.assertIn(said, why)
        self.pull_request(labels=[{"name": "queue"}], isDraft=None)
        self.assertIsNone(pull_requests.recheck(self.project, request, self.head)[0])
        self.request.write_text("not json")
        self.assertIsNone(pull_requests.recheck(self.project, request, self.head)[0])

    def test_the_labeled_pull_requests_on_main_are_listed_less_drafts(self):
        self.request.write_text(json.dumps([
            {"number": 7, "headRefOid": "a" * 40, "headRefName": "one", "title": "One", "url": "u7", "isDraft": False},
            {"number": 8, "headRefOid": "b" * 40, "headRefName": "two", "title": "Two", "url": "u8", "isDraft": True}]))
        self.assertEqual(pull_requests.labeled(self.project, "queue"),
                         [{"number": 7, "head": "a" * 40, "title": "One", "headRefName": "one", "url": "u7",
                           "label": "queue"}])
        self.assertIn("pr list --state open --base main --label queue", self.log.read_text())

    def test_open_pull_requests_without_a_status_of_the_lanes_are_checked_one_by_one(self):
        self.request.write_text(json.dumps([
            {"number": 7, "isDraft": False, "isCrossRepository": False, "statusCheckRollup": []},
            {"number": 8, "isDraft": False, "isCrossRepository": False, "statusCheckRollup": [{"__typename": "StatusContext",
                                                                     "context": "queuekeeper/gate", "state": "SUCCESS"}]},
            {"number": 9, "isDraft": True, "statusCheckRollup": []},
            {"number": 10, "isDraft": False, "isCrossRepository": False,
             "statusCheckRollup": [{"__typename": "CheckRun", "name": "ci"}]}]))
        self.assertEqual(pull_requests.unchecked(self.project, ["gate"]), [7, 10])
        self.assertEqual(pull_requests.unchecked(self.project, ["gate", "build"]), [7, 8, 10])
        checked = []
        with patch.object(pull_requests, "check", lambda root, number, lanes: checked.append((number, lanes)) or 0):
            self.assertEqual(pull_requests.check_open(self.project, ["gate"], say=lambda line: None), 0)
        self.assertEqual(checked, [(7, ["gate"]), (10, ["gate"])])
        # One that fails makes the whole look fail; none to check is 0.
        with patch.object(pull_requests, "check", lambda root, number, lanes: 1 if number == 7 else 75):
            self.assertEqual(pull_requests.check_open(self.project, ["gate"], say=lambda line: None), 1)
        self.request.write_text(json.dumps([]))
        said = []
        self.assertEqual(pull_requests.check_open(self.project, ["gate"], say=said.append), 0)
        self.assertIn("every open pull request on main has its queuekeeper/gate status", said[0])
        self.request.write_text("not json")
        with self.assertRaisesRegex(ValueError, "JSON"): pull_requests.unchecked(self.project, ["gate"])

    def test_a_look_leaves_a_pull_request_from_another_repository_to_a_person(self):
        """One from a fork, or whose origin gh does not say, is named and not run; qk pr check NUMBER runs it."""
        self.request.write_text(json.dumps([
            {"number": 7, "isDraft": False, "isCrossRepository": True, "statusCheckRollup": []},
            {"number": 8, "isDraft": False, "statusCheckRollup": []},
            {"number": 9, "isDraft": False, "isCrossRepository": False, "statusCheckRollup": []},
            {"number": 11, "isDraft": False, "isCrossRepository": True,
             "statusCheckRollup": [{"context": "queuekeeper/gate"}]}]))
        checked, said = [], []
        with patch.object(pull_requests, "check", lambda root, number, lanes: checked.append(number) or 0):
            self.assertEqual(pull_requests.check_open(self.project, ["gate"], say=said.append), 0)
        self.assertEqual(checked, [9])
        self.assertIn("not checking pull requests 7, 8, from another repository", " ".join(said))
        self.assertIn("qk pr check NUMBER", " ".join(said))
        self.pull_request(isCrossRepository=True)
        with self.lane(0): status, told = self.qk("7")
        self.assertEqual((status, [lane for lane, _ in self.ran]), (0, ["gate"]), told)

    def test_a_check_runs_this_queuekeeper_and_never_the_pull_requests_launcher(self):
        (self.project / "scripts").mkdir()
        self.write("scripts/qk", "raise SystemExit(0)\n")
        with patch.object(pull_requests.subprocess, "run") as ran, \
                patch.dict(os.environ, {"QUEUEKEEPER_ROOT": "vendored"}):
            ran.return_value.returncode = 5
            self.assertEqual(pull_requests.run_lane(self.project, "gate"), 5)
        [command] = ran.call_args.args
        self.assertEqual(command[1:], [str(pull_requests.configuration.TOOLKIT_ROOT / "bin/qk"), "--project",
                                       str(self.project), "run", "gate"])
        # bin/qk hands over to the Queuekeeper this names, and would find "vendored" in the pull request's checkout.
        self.assertEqual(ran.call_args.kwargs["env"]["QUEUEKEEPER_ROOT"], str(pull_requests.configuration.TOOLKIT_ROOT))

    def test_qk_pr_check_open_takes_no_number(self):
        with self.assertRaises(SystemExit) as stopped: self.qk("--open", "7")
        self.assertEqual(stopped.exception.code, 2)

    def test_doctor_reports_what_a_pull_request_project_lacks_to_reach_github(self):
        """gh installed, signed in, and a GitHub origin (vocaro/queuekeeper#404)."""
        project = {"integration": "pull-request"}
        # This fixture's origin is a folder, not GitHub.
        [error] = pull_requests.doctor_errors(self.project, project)
        self.assertIn("not a GitHub repository", error)
        self.git(self.project, "remote", "set-url", "origin", "git@github.com:o/r.git")
        self.assertEqual(pull_requests.doctor_errors(self.project, project), [])
        self.assertEqual(pull_requests.doctor_errors(self.project, {"integration": "pull-request-queue"}), [])
        with patch.dict(os.environ, {"FAKE_GH_SIGNED_OUT": "1"}):
            [error] = pull_requests.doctor_errors(self.project, project)
        self.assertIn("not signed in (You are not logged into any GitHub hosts.): run `gh auth login`", error)
        with patch.object(pull_requests.shutil, "which", return_value=None):
            [error] = pull_requests.doctor_errors(self.project, project)
        self.assertIn("which is not installed", error)
        # Any other project asks nothing of gh.
        with patch.object(pull_requests, "run") as ran:
            self.assertEqual(pull_requests.doctor_errors(self.project, {}), [])
            self.assertEqual(pull_requests.doctor_errors(self.project, {"integration": "direct-main"}), [])
        ran.assert_not_called()

    def test_a_head_origin_does_not_have_says_to_check_again(self):
        self.pull_request(headRefOid="0" * 40)
        with self.lane(): status, said = self.qk("7")
        self.assertEqual(status, 1)
        self.assertIn("check again", said)


if __name__ == "__main__":
    unittest.main()
