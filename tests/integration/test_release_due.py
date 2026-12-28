"""The warning that a release lane is due for a checkpoint, in a real Git repository with checkout receipts and no lane
run (release_due, vocaro/queuekeeper#705)."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import budgets, git_state, plugins, release_due, remote

LANE = {"command": ["true"], "timeout": 60}
DAY = 86400
MAX_COMMITS, MAX_DAYS = release_due.DEFAULTS["maxCommits"], release_due.DEFAULTS["maxDays"]
OVER = MAX_COMMITS + 1


class ReleaseDueTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.git("init", "-q", "-b", "main")
        self.commit({"README.md": "start\n"})
        # A platform's plugin names the paths that make every lane due at once.
        self.enterContext(patch.object(plugins, "RELEASE_DUE_AT_ONCE", [lambda path: path.endswith(("pins.lock", ".rights"))]))
        self.enterContext(patch.object(plugins, "LANDING_WARNINGS", []))
        self.config = {"name": "Example", "lanes": {"gate": LANE, "device": LANE, "corpus": LANE},
                       "release": {"lanes": ["device", "corpus"]}}

    def git(self, *words):
        """Git's stdout; on failure the error carries Git's stderr, which CalledProcessError alone does not print. Automatic
        maintenance is off: each commit would otherwise start `git maintenance run --auto --detach`."""
        run = subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                              "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *words],
                             capture_output=True, text=True)
        if run.returncode: raise AssertionError(f"git {' '.join(words)} exited {run.returncode}: {run.stderr.strip()}")
        return run.stdout.strip()

    def commit(self, files, message="change"):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "--", *files)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def commits(self, count, name="App/Source.swift"):
        for index in range(count): self.commit({name: f"{name} {index}\n"})

    def passed(self, lane, commit=None, at=None, place=None):
        """A checkout receipt of a pass of the whole lane at commit, written at the time at in
        place, self.root unless given."""
        commit = commit or self.git("rev-parse", "HEAD")
        path = (place or self.root) / ".build/queuekeeper" / lane / "source.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"project": {"revision": commit, "workingChangesSHA256": remote.CLEAN},
                                    "outcome": "passed"}))
        if at is not None: os.utime(path, (at, at))
        return commit

    def kept(self, lane, commit):
        """A receipt of the lane's pass at commit on this Mac, kept by commit in the common Git directory."""
        path = remote.store(self.root) / commit / f"{lane}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ranOn": remote.HERE, "lane": lane, "commit": commit,
                                    "result": {"outcome": "passed", "exitStatus": 0}}))

    def worktree(self, name):
        """A linked worktree of the temporary repository, outside its main checkout."""
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        place = Path(directory.name).resolve() / name
        self.git("worktree", "add", "-q", "--detach", str(place), "HEAD")
        return place

    def removing(self, place, after="checkouts"):
        """A patch under which another session removes the worktree place just after the check's step `after`."""
        step = getattr(release_due, after)

        def stepped(*arguments):
            found = step(*arguments)
            if place.exists(): self.git("worktree", "remove", "--force", str(place))
            return found
        return patch.object(release_due, after, side_effect=stepped)

    def warnings(self, now=None, config=None):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        with patch.object(release_due.time, "time", return_value=now) if now is not None else contextlib.nullcontext():
            return release_due.warnings(self.root, config or self.config)

    def test_a_name_that_git_quotes_counts_and_names_the_path_as_it_is(self):
        start = self.git("rev-parse", "HEAD")
        self.commit({"App/Café.swift": "x\n", "App/Two.swift": "x\n"})
        self.commit({"App/é.rights": "x\n"})
        self.commit({"doc/café.md": "x\n"})
        self.assertEqual(release_due.code_commits(self.root, self.config, start, "main"), (2, ["App/é.rights"]))

    def test_a_name_that_is_no_utf_8_is_read(self):
        blob = self.git("hash-object", "-w", "-t", "blob", "/dev/null")
        for reader in (remote.git, git_state.git):
            with self.subTest(reader=reader.__module__):
                subprocess.run(["git", "-C", str(self.root), "update-index", "-z", "--index-info"], check=True,
                               input=f"100644 {blob}\t".encode() + b"App/caf\xe9.swift\0")
                self.assertIn("App/caf\\xe9.swift", reader(self.root, "ls-files", "-z").split("\0"))

    def test_a_lane_counts_code_commits_since_its_own_pass(self):
        self.passed("device")
        self.passed("corpus")
        self.assertEqual(self.warnings(), [])
        self.commits(MAX_COMMITS)
        # At the limit, no warning; one more code commit, and the warning names both lanes and the count.
        self.assertEqual(self.warnings(), [])
        self.commits(1)
        found = self.warnings()
        self.assertEqual(len(found), 1, found)
        self.assertIn(f"device, {OVER} code commits, over release.maxCommits, {MAX_COMMITS}", found[0])
        self.assertIn(f"corpus, {OVER} code commits", found[0])
        self.assertIn("from a clean checkout of it: `qk run device`, `qk run corpus`", found[0])
        self.assertNotIn("Not due", found[0])

    def test_documents_tests_and_queue_merges_are_not_counted(self):
        base = self.passed("device")
        self.passed("corpus")
        for index in range(OVER):
            self.commit({"doc/guide.md": f"{index}\n"})
            self.commit({"AppUITests/LaunchTests.swift": f"{index}\n", "scripts/tests/test_tool.py": f"{index}\n"})
        # A branch's own commits that the queue's merge keeps in main's history, beside the one commit that landed them.
        self.git("checkout", "-q", "-b", "landed", base)
        self.commits(OVER + 4)
        self.git("checkout", "-q", "main")
        self.commit({"App/Source.swift": "landed\n"})
        self.git("merge", "-q", "--no-ff", "-s", "ours", "-m", "Keep the commits of 1 landed branch(es)", "landed")
        self.assertEqual(self.warnings(), [])
        # The positive control: code beside a test counts.
        self.commits(MAX_COMMITS, "scripts/run.py")
        self.assertIn(f"device, {OVER} code commits", self.warnings()[0])

    def test_a_document_queue_unread_does_not_name_counts(self):
        self.passed("device")
        self.passed("corpus")
        self.commits(OVER, "evidence/run.log")
        unread = {**self.config, "queue": {"unread": {"paths": {"evidence/": "recorded observations"}}}}
        self.assertEqual(self.warnings(config=unread), [])
        self.assertIn(f"{OVER} code commits", self.warnings()[0])

    def test_each_lane_is_judged_alone_and_one_never_run_resets_no_other(self):
        self.config["release"]["lanes"].append("contrast")
        self.config["lanes"]["contrast"] = LANE
        self.passed("device")
        self.commits(OVER)
        self.passed("corpus")
        found = self.warnings()
        self.assertEqual(len(found), 1, found)
        self.assertIn(f"device, {OVER} code commits", found[0])
        self.assertIn("contrast has no pass on main", found[0])
        self.assertNotIn(f"corpus, {OVER}", found[0])
        self.assertIn("`qk run device`, `qk run contrast`. Not due: corpus", found[0])

    def test_a_pass_older_than_the_day_limit_is_due(self):
        at = 1_800_000_000
        self.passed("device", at=at)
        self.passed("corpus", at=at + 5 * DAY)
        days = MAX_DAYS
        self.assertEqual(self.warnings(now=at + days * DAY), [])
        found = self.warnings(now=at + (days + 1) * DAY)
        self.assertIn(f"device, {days + 1}.0 days, over release.maxDays, {days}", found[0])
        self.assertIn("Not due: corpus", found[0])

    def test_a_path_a_plugin_names_makes_every_older_pass_due(self):
        self.passed("device")
        self.passed("corpus")
        # Negative controls: such a path of a test's, and a change to another file.
        self.commit({"AppUITests/pins.lock": "test\n", "App/pins.lock.txt": "x\n"})
        self.assertEqual(self.warnings(), [])
        self.commit({"pins.lock": "{}\n"})
        found = self.warnings()
        self.assertIn("device, a change to pins.lock, since its last pass", found[0])
        self.assertIn("corpus, a change to pins.lock", found[0])
        # A pass after the change is not due; the one before it still is, and names every such path since.
        self.commit({"App/App.rights": "rights\n"})
        self.passed("corpus")
        found = self.warnings()
        self.assertIn("device, a change to App/App.rights, pins.lock", found[0])
        self.assertIn("Not due: corpus", found[0])
        # Without a plugin that names it, the path is one change like any other.
        with patch.object(plugins, "RELEASE_DUE_AT_ONCE", []): self.assertEqual(self.warnings(), [])

    def test_false_turns_off_a_limit_for_every_lane_or_one_and_keeps_the_other(self):
        at = 1_800_000_000
        self.passed("device", at=at)
        self.passed("corpus", at=at)
        self.commits(OVER)
        late = at + (MAX_DAYS + 1) * DAY
        self.config["release"]["maxCommits"] = False
        found = self.warnings(now=late)[0]
        self.assertNotIn("code commits", found)
        self.assertIn(f"device, {MAX_DAYS + 1}.0 days", found)
        self.config["release"]["limits"] = {"device": {"maxDays": False}}
        found = self.warnings(now=late)[0]
        self.assertNotIn("device,", found)
        self.assertIn("Not due: device", found)
        # A lane's own number holds against a shared false.
        self.config["release"]["limits"] = {"device": {"maxCommits": 3, "maxDays": False}}
        self.assertIn(f"device, {OVER} code commits, over release.limits.device.maxCommits, 3, since", self.warnings(now=late)[0])
        # With both off, a path that makes every lane due still does.
        self.config["release"] = {"lanes": ["device", "corpus"], "maxCommits": False, "maxDays": False}
        self.assertEqual(self.warnings(now=late), [])
        self.commit({"pins.lock": "{}\n"})
        self.assertIn("device, a change to pins.lock, since", self.warnings(now=late)[0])

    def test_false_for_a_lane_or_for_limits_turns_its_check_off_whatever_the_reason(self):
        self.commit({"pins.lock": "{}\n"})
        self.config["release"]["limits"] = {"device": False}
        found = self.warnings()[0]
        self.assertIn("corpus has no pass on main", found)
        self.assertNotIn("device", found)
        self.config["release"]["limits"] = False
        with patch.object(release_due, "common_directory", side_effect=AssertionError("nothing to check")):
            self.assertEqual(self.warnings(), [])

    def test_a_project_adds_and_excludes_paths_that_make_every_lane_due(self):
        self.passed("device")
        self.passed("corpus")
        self.config["release"]["dueAtOnce"] = {
            "paths": {"project.yml": "build settings", "tests/books/": "what the lanes read", "probes/kept.yml": "why"},
            "exclude": {"probes/": "no product's"}}
        # Excluded, over a plugin and over paths alike; a name that only starts or ends as one does is not named.
        self.commit({"probes/pins.lock": "x\n", "probes/kept.yml": "x\n", "App/project.yml": "x\n", "project.yml.txt": "x\n"})
        self.assertEqual(self.warnings(), [])
        # An excluded path is still a code commit.
        self.config["release"]["maxCommits"] = 1
        self.commit({"probes/pins.lock": "y\n"})
        self.assertIn("device, 2 code commits, over release.maxCommits, 1, since", self.warnings()[0])
        del self.config["release"]["maxCommits"]
        # A path the project names counts even where it is a test's, and a plugin's own still does.
        self.commit({"project.yml": "x\n", "tests/books/one.epub": "x\n", "App/pins.lock": "x\n"})
        self.assertIn("device, a change to App/pins.lock, project.yml, tests/books/one.epub, since", self.warnings()[0])

    def test_release_max_commits_sets_the_limit(self):
        self.passed("device")
        self.passed("corpus")
        self.commits(4)
        self.config["release"]["maxCommits"] = 3
        self.assertIn("4 code commits, over release.maxCommits, 3", self.warnings()[0])
        self.config["release"]["maxCommits"] = 4
        self.assertEqual(self.warnings(), [])

    def test_release_max_days_sets_the_limit(self):
        at = 1_800_000_000
        self.passed("device", at=at)
        self.passed("corpus", at=at)
        self.config["release"]["maxDays"] = 3
        self.assertIn("device, 4.0 days, over release.maxDays, 3", self.warnings(now=at + 4 * DAY)[0])
        self.config["release"]["maxDays"] = 4
        self.assertEqual(self.warnings(now=at + 4 * DAY), [])

    def test_a_lane_limit_overrides_the_shared_one_for_that_lane_only(self):
        self.passed("device")
        self.passed("corpus")
        self.commits(4)
        self.config["release"]["maxCommits"] = 10
        self.config["release"]["limits"] = {"device": {"maxCommits": 3}}
        found = self.warnings()
        self.assertIn("device, 4 code commits, over release.limits.device.maxCommits, 3", found[0])
        self.assertIn("Not due: corpus", found[0])
        # The other way round: a lane's own higher limit holds against a lower shared one, which still binds the rest.
        self.config["release"]["maxCommits"] = 3
        self.config["release"]["limits"] = {"device": {"maxCommits": 4}}
        found = self.warnings()
        self.assertIn("corpus, 4 code commits, over release.maxCommits, 3", found[0])
        self.assertIn("Not due: device", found[0])

    def test_commits_and_days_fall_back_alone(self):
        at = 1_800_000_000
        self.passed("device", at=at)
        self.passed("corpus", at=at)
        self.commits(4)
        # The lane sets only maxDays, so its commits take the shared limit; nothing shared sets maxDays, so the other
        # lane's days take the default.
        self.config["release"]["maxCommits"] = 3
        self.config["release"]["limits"] = {"device": {"maxDays": 2}}
        found = self.warnings(now=at + 3 * DAY)
        self.assertIn("device, 4 code commits, over release.maxCommits, 3 and 3.0 days, over "
                      "release.limits.device.maxDays, 2", found[0])
        self.assertIn("corpus, 4 code commits, over release.maxCommits, 3, since", found[0])
        # The lane sets only maxCommits, so its days take the shared maxDays.
        self.config["release"] = {"lanes": ["device", "corpus"], "maxDays": 2, "limits": {"device": {"maxCommits": 10}}}
        found = self.warnings(now=at + 3 * DAY)
        self.assertIn("device, 3.0 days, over release.maxDays, 2, since", found[0])
        self.assertIn("corpus, 3.0 days, over release.maxDays, 2", found[0])
        # With nothing shared, a lane's own maxDays leaves the other lane on the default.
        self.config["release"] = {"lanes": ["device", "corpus"], "limits": {"corpus": {"maxDays": 30}}}
        self.assertEqual(self.warnings(now=at + 3 * DAY), [])
        found = self.warnings(now=at + 15 * DAY)
        self.assertIn(f"device, 15.0 days, over release.maxDays, {MAX_DAYS}", found[0])
        self.assertIn("Not due: corpus", found[0])

    def test_no_warning_without_release_lanes_or_a_main(self):
        self.commits(30)
        # No origin/main yet, then no release lanes.
        self.assertEqual(release_due.warnings(self.root, self.config), [])
        self.assertEqual(self.warnings(config={**self.config, "release": {}}), [])
        self.assertIn("device has no pass on main", self.warnings()[0])

    def test_a_failure_to_check_is_one_line_not_a_stop(self):
        with patch.object(release_due, "due_lanes", side_effect=OSError("no disk")):
            self.assertEqual(release_due.warnings(self.root, self.config),
                             ["could not check whether release lanes are due: no disk"])

    def test_a_worktree_removed_during_the_check_is_skipped(self):
        """One that went between the listing and the scan stopped the check for every lane."""
        # device is due by a pass kept by commit, corpus is not by a receipt in a worktree that stays.
        self.config["release"]["lanes"].append("contrast")
        self.config["lanes"]["contrast"] = LANE
        self.kept("device", self.git("rev-parse", "HEAD"))
        self.commits(OVER)
        self.passed("corpus", place=self.worktree("stays"))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        expected = release_due.warnings(self.root, self.config)
        self.assertIn(f"device, {OVER} code commits", expected[0])
        self.assertIn("contrast has no pass on main", expected[0])
        self.assertIn("Not due: corpus", expected[0])
        # Gone after the listing, or later, when its receipts have already named the commit to look at.
        for after in ("checkouts", "candidates"):
            with self.subTest(after=after):
                goes = self.worktree("goes")
                self.passed("contrast", place=goes)
                with self.removing(goes, after): found = release_due.warnings(self.root, self.config)
                self.assertFalse(goes.exists())
                self.assertEqual(found, expected)

    def test_the_check_outlives_the_worktree_it_started_from(self):
        """A landing can end after its own worktree is removed."""
        self.passed("device")
        self.commits(OVER)
        self.passed("corpus")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        expected = release_due.warnings(self.root, self.config)
        self.assertIn("Not due: corpus", expected[0])
        for after in ("checkouts", "candidates", "last_passes"):
            with self.subTest(after=after):
                own = self.worktree("own")
                with self.removing(own, after): found = release_due.warnings(own, self.config)
                self.assertFalse(own.exists())
                self.assertEqual(found, expected)

    def test_a_worktree_gone_before_the_check_started_from_it_is_reported(self):
        self.commits(1)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        own = self.worktree("own")
        self.git("worktree", "remove", "--force", str(own))
        self.assertEqual(release_due.warnings(own, self.config),
                         [f"could not check whether release lanes are due: {own}, the checkout the check was to start from, "
                          "is gone; `qk doctor` in another checkout of the repository makes it"])

    def test_a_git_failure_with_every_worktree_there_is_reported(self):
        self.kept("device", self.passed("corpus"))
        self.worktree("stays")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        real = remote.git

        def failing(root, *arguments, **options):
            if "--verify" in arguments: raise RuntimeError("fatal: unable to read the object")
            return real(root, *arguments, **options)
        with patch.object(remote, "git", side_effect=failing):
            self.assertEqual(release_due.warnings(self.root, self.config),
                             ["could not check whether release lanes are due: fatal: unable to read the object"])

    def test_worktrees_that_cannot_be_listed_are_reported_not_taken_for_none(self):
        """The check judged the lanes by its own checkout alone, so a pass in another worktree was missed."""
        self.passed("device", place=self.worktree("other"))
        self.passed("corpus")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(release_due.warnings(self.root, self.config), [])
        real = subprocess.run

        def broken(stop):
            def run(command, **options):
                if "worktree" in command: return stop(command)
                return real(command, **options)
            return run

        def failed(command): return subprocess.CompletedProcess(command, 128, "", "fatal: cannot read the worktrees")

        def slow(command): raise subprocess.TimeoutExpired(command, 120)
        for stop, reason in ((failed, "cannot read the worktrees"), (slow, "timed out after 120 seconds")):
            with self.subTest(reason=reason), patch.object(subprocess, "run", broken(stop)):
                found = release_due.warnings(self.root, self.config)
                self.assertEqual(len(found), 1, found)
                self.assertRegex(found[0], f"^could not check whether release lanes are due: .*{reason}")

    def test_a_landing_and_doctor_give_it_between_the_gate_s_and_a_plugin_s(self):
        self.passed("device")
        self.passed("corpus")
        self.commits(OVER)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        with patch.object(plugins, "LANDING_WARNINGS", [lambda root, config: ["the plugin's"]]), \
                patch.object(budgets, "gate_warnings", return_value=["the gate's"]):
            found = budgets.landing_warnings(self.root, self.config, [])
        self.assertEqual((found[0], found[2:]), ("the gate's", ["the plugin's"]))
        self.assertIn(f"release lanes due on origin/main: device, {OVER} code commits", found[1])

    def test_a_run_that_is_no_pass_of_the_whole_lane_does_not_count(self):
        commit = self.passed("device")
        path = self.root / ".build/queuekeeper/device/source.json"
        passing = json.loads(path.read_text())
        self.assertIsNotNone(release_due.checkout_pass(self.root, "device", commit))
        for change in ({"outcome": "failed"}, {"arguments": ["-k", "one"]}, {"project": None},
                       {"project": {"revision": commit, "workingChangesSHA256": "0" * 64}},
                       {"project": {"revision": "0" * 40, "workingChangesSHA256": remote.CLEAN}}):
            with self.subTest(change=change):
                path.write_text(json.dumps({**passing, **change}))
                self.assertIsNone(release_due.checkout_pass(self.root, "device", commit))
                self.assertIn("device has no pass on main", self.warnings()[0])

    def test_test_paths(self):
        for path in ("tests/test_release.py", "scripts/tests/helper.py", "AppUITests/Probe.swift",
                     "AppTests/Resources/book.epub", "scripts/test_lifecycle.py", "Sources/Tests/Case.swift"):
            with self.subTest(path=path): self.assertTrue(release_due.test_path(path))
        for path in ("App/Tests.swift", "scripts/run-tests.sh", "Sources/Testing/Case.swift", "App/contest_data.py",
                     "project.yml", "Package.resolved"):
            with self.subTest(path=path): self.assertFalse(release_due.test_path(path))


if __name__ == "__main__":
    unittest.main()
