import contextlib
import fcntl
from io import BytesIO, StringIO, TextIOWrapper
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config as configuration, disk, events, farm_copies, merge_queue, offload_host
import host_isolation

LATER = time.time() + 10 * 86400  # every fixture looks idle from here

def git(cwd, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                       GIT_AUTHOR_EMAIL="test@example.com", GIT_COMMITTER_NAME="Test",
                       GIT_COMMITTER_EMAIL="test@example.com")
    return subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True,
                          env=environment).stdout.strip()


def commit(cwd, name, text):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.home = self.root / "home"
        self.development = self.home / "Development"
        self.main = self.development / "Project"
        self.main.mkdir(parents=True)
        git(self.main, "init", "-q", "-b", "main")
        commit(self.main, "README", "first\n")
        self.publish()

    def publish(self):
        """Point origin/main at the main checkout's HEAD, as a fetch would."""
        git(self.main, "update-ref", "refs/remotes/origin/main", "HEAD")

    def worktree(self, name, parent=None, branch=None):
        path = (parent or self.main / ".claude/worktrees") / name
        git(self.main, "worktree", "add", "-q", *(["-b", branch] if branch else ["--detach"]), str(path), "origin/main")
        return path

    def host(self, processes=(), now=LATER, **values):
        return disk.Host(home=self.home, development=self.development, now=now, min_idle=86400,
                         processes=list(processes), **values)

    def items(self, host, categories=None):
        return {item.path: item for item in disk.inventory(host, disk.Sizes(measure=False), categories)}


SCRATCH = "Test scratch folders"


def scratch_items(root):
    """A plugin's items for these tests: each folder under root/tmp, a candidate once nothing uses it."""
    def items(host, usage, sizes, wanted):
        if "scratch" not in wanted: return []
        return [disk.cache_item(host, usage, sizes, "scratch", path, "a test's scratch folder")
                for path in sorted((root / "tmp").iterdir())]
    return items


class Extended(Fixture):
    """The inventory with one plugin's category, and none of the Apple plugin's, which the command would add."""

    def setUp(self):
        super().setUp()
        self.scratch, self.other = self.root / "tmp/scratch", self.root / "tmp/other"
        for folder in (self.scratch, self.other): folder.mkdir(parents=True)
        self.ledger = self.root / "ledger.jsonl"
        listed = scratch_items(self.root)
        for patched in (patch.object(configuration, "plugins_of", lambda *folders: []), patch.object(disk, "PLUGIN_HOSTS", []),
                        patch.object(disk, "PLUGIN_PRIMES", []),
                        patch.object(disk, "PLUGIN_ITEMS", [listed]),
                        patch.dict(disk.PLUGIN_CATEGORIES, {listed: ["scratch"]}),
                        patch.dict(disk.CATEGORIES, {"scratch": SCRATCH, "simulator": "Simulators",
                                                     "runtime": "Simulator runtimes"})):
            patched.start()
            self.addCleanup(patched.stop)

    def collect(self, processes=(), categories=None):
        return disk.inventory(self.host(processes), disk.Sizes(measure=False), categories)


class DeletionTests(Extended):
    def test_every_candidate_category_is_removed_without_asking_and_no_owner_item(self):
        # The owner's decision of 2026-11-05: a candidate is proven unowned, so --delete asks nobody, on a
        # terminal or not; an owner item's command never runs.
        stale = disk.Item("simulator", "U Example", disk.CANDIDATE, "test", command=["xcrun", "simctl", "delete", "U"])
        runtime = disk.Item("runtime", "R", disk.CANDIDATE, "test", command=["xcrun", "simctl", "runtime", "delete", "R"])
        owner = disk.Item("scratch", "/nowhere/kept", disk.OWNER, "test", command=["rm", "-rf", "--", "/nowhere/kept"])
        items = [*self.collect(), stale, runtime, owner]
        calls = []
        def run(command, **options):
            calls.append(command)
            if command[0] == "xcrun": return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.run(command, **options)
        def fresh(category):
            return [item for item in items if item.category == category] if category in ("simulator", "runtime") \
                else self.collect(categories=[category])
        with patch("builtins.input", side_effect=AssertionError("asked")), contextlib.redirect_stdout(StringIO()) as output:
            removed = disk.delete(items, fresh, self.ledger, out=print, run=run)
        self.assertEqual(removed, 4)
        self.assertFalse(self.scratch.exists() or self.other.exists())
        self.assertIn(stale.command, calls)
        self.assertIn(runtime.command, calls)
        self.assertNotIn(owner.command, calls)  # an owner item's command never runs
        self.assertIn("Removing 2 test scratch folders candidates, ", output.getvalue())
        records = {record["path"]: record for record in map(json.loads, self.ledger.read_text().splitlines())}
        self.assertEqual(set(records), {str(self.scratch), str(self.other), stale.path, runtime.path})
        self.assertTrue(all("approval" not in record for record in records.values()))  # nobody asked: none to name

    def test_yes_names_who_asked_on_every_entry(self):
        stale = disk.Item("simulator", "U Example", disk.CANDIDATE, "test", command=["xcrun", "simctl", "delete", "U"])
        items = [*self.collect(), stale]
        def run(command, **options):
            if command[0] == "xcrun": return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.run(command, **options)
        def fresh(category):
            return [item for item in items if item.category == category] if category == "simulator" \
                else self.collect(categories=[category])
        with contextlib.redirect_stdout(StringIO()) as output:
            removed = disk.delete(items, fresh, self.ledger, out=print, run=run, approval="owner, 2026-11-05 chat")
        self.assertEqual(removed, 3)
        self.assertIn("on the approval --yes: owner, 2026-11-05 chat.", output.getvalue())
        records = {record["path"]: record for record in map(json.loads, self.ledger.read_text().splitlines())}
        for path in (str(self.scratch), str(self.other), stale.path):
            self.assertEqual(records[path]["approval"], "--yes: owner, 2026-11-05 chat")

    def test_yes_still_checks_each_candidate_again_and_without_a_name_says_only_yes(self):
        items = self.collect()
        process = disk.Process(78, "swift-build", cwd=str(self.scratch))
        with contextlib.redirect_stdout(StringIO()):
            disk.delete(items, lambda category: self.collect([process], [category]), self.ledger, approval="")
        self.assertTrue(self.scratch.exists())
        self.assertFalse(self.other.exists())
        records = {record["path"]: record for record in map(json.loads, self.ledger.read_text().splitlines())}
        self.assertTrue(records[str(self.scratch)]["outcome"].startswith("skipped: in use: PID 78"))
        self.assertEqual(records[str(self.other)]["approval"], "--yes")

    def test_each_decision_is_recorded_with_its_outcome(self):
        with contextlib.redirect_stdout(StringIO()):
            removed = disk.delete(self.collect(), lambda category: self.collect(categories=[category]), self.ledger,
                                  out=print)
        self.assertEqual(removed, 2)
        self.assertFalse(self.scratch.exists() or self.other.exists())
        records = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(sorted((record["path"], record["outcome"]) for record in records),
                         sorted([(str(self.scratch), "removed"), (str(self.other), "removed")]))

    def test_the_space_freed_is_measured_on_the_volume_around_each_removal_and_the_run(self):
        readings = iter([100, 100, 103, 103, 104, 104])
        lines = []
        removed = disk.delete(self.collect(), lambda category: self.collect(categories=[category]), self.ledger,
                              out=lines.append, free=lambda: next(readings))
        self.assertEqual(removed, 2)
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([(entry["freeBefore"], entry["freeAfter"], entry["freed"]) for entry in entries],
                         [(100, 103, 3), (103, 104, 1)])
        self.assertIn("Measured change in free space was +4 B (100 B to 104 B free). "
                      "The removed items' allocated size was 0 B", lines[-1])
        readings = iter([104, 100])
        disk.delete([], lambda category: [], self.ledger, out=lines.append, free=lambda: next(readings))
        self.assertIn("Measured change in free space was -4 B (104 B to 100 B free)", lines[-1])
        lines.clear()
        disk.delete(self.collect(), lambda category: self.collect(categories=[category]), self.ledger,
                    out=lines.append, free=lambda: None)
        self.assertIn("free space could not be read", lines[-1])

    def test_a_candidate_is_checked_again_before_removal(self):
        items = self.collect()
        process = disk.Process(77, "swift-build", cwd=str(self.scratch))
        with contextlib.redirect_stdout(StringIO()):
            disk.delete(items, lambda category: self.collect([process], [category]), self.ledger)
        self.assertTrue(self.scratch.exists())
        self.assertIn("skipped: in use: PID 77", self.ledger.read_text())

    def test_a_removal_inside_a_working_tree_is_refused(self):
        inside = self.main / "build"
        inside.mkdir()
        item = disk.Item("scratch", str(inside), disk.CANDIDATE, "test", command=["rm", "-rf", "--", str(inside)])
        with contextlib.redirect_stdout(StringIO()):
            disk.delete([item], lambda category: [item], self.ledger)
        self.assertTrue(inside.exists())
        self.assertIn("inside a repository's working tree", self.ledger.read_text())


class KeptResultsTests(Fixture):
    """Lane results kept by commit beside the receipts in a repository's Git directory (#218)."""
    def setUp(self):
        super().setUp()
        from queuekeeper import remote
        self.remote, self.store, self.now = remote, self.main / ".git/queuekeeper/remote", time.time()

    def kept(self, commit, age, lane="gate"):
        """A passing run's results, kept by a process that has ended, age runs ago."""
        folder = self.store / commit / f"{lane}.results"
        (folder / "suites").mkdir(parents=True)
        (folder / "suites/shard.log").write_text("passed after 0.7 seconds\n")
        receipt = self.store / commit / f"{lane}.json"
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        receipt.write_text(json.dumps({"lane": lane, "commit": commit, "keptResults": folder.name,
                                       "keptByProcess": ended.pid, "result": {"exitStatus": 0}}))
        os.utime(receipt, (self.now - age,) * 2)
        return folder

    def fill(self):
        """The latest commit's results, which stay, and two earlier ones' that the rule removes."""
        folders = [self.kept(f"c{index:02}", index) for index in range(3)]
        return folders[:1], folders[1:]

    def test_results_past_the_rule_are_a_candidate_and_within_it_are_kept(self):
        young, old = self.fill()
        items = self.items(self.host(now=self.now), ["kept-results"])
        item = items[str(self.store)]
        self.assertEqual(item.status, disk.CANDIDATE, item.reason)
        self.assertIn(f"gate at {len(young) + len(old)} commits; {len(old)} past the rule", item.reason)
        self.assertIn(self.remote.KEPT_RESULTS_RULE, item.reason)
        self.assertEqual(item.command, ["python3", str(disk.TOOLKIT_ROOT / "bin/qk"), "remote", "prune-results",
                                        str(self.main)])
        # In use, it is kept.
        processes = [disk.Process(301, "grep", paths=(str(old[0] / "suites/shard.log"),))]
        self.assertEqual(self.items(self.host(processes, now=self.now), ["kept-results"])[str(self.store)].status,
                         disk.KEPT)
        # The negative control: within the rule, they are counted and kept, and the inventory removed nothing.
        for folder in old: shutil.rmtree(folder)
        item = self.items(self.host(now=self.now), ["kept-results"])[str(self.store)]
        self.assertEqual(item.status, disk.KEPT)
        self.assertIn("none past the rule", item.reason)
        self.assertTrue(all(folder.exists() for folder in young))
        # A repository with no kept results is not listed.
        shutil.rmtree(self.store)
        self.assertEqual(self.items(self.host(now=self.now), ["kept-results"]), {})

    def test_delete_prunes_by_the_rule_through_eng_remote_and_leaves_every_receipt(self):
        young, old = self.fill()
        host = self.host(now=self.now)
        [item] = disk.inventory(host, disk.Sizes(measure=False), ["kept-results"])
        # The dry run of the command it runs removes nothing.
        with contextlib.redirect_stdout(StringIO()) as said:
            self.assertEqual(cli.main(item.command[2:] + ["--dry-run"]), 0)
        self.assertIn(f"would prune {old[0]}", said.getvalue())
        self.assertTrue(all(folder.exists() for folder in young + old))
        def run(command, **_):
            with contextlib.redirect_stdout(StringIO()): status = cli.main(command[2:])
            return subprocess.CompletedProcess(command, status, "", "")
        with contextlib.redirect_stdout(StringIO()):
            removed = disk.delete([item], lambda category: disk.inventory(host, disk.Sizes(measure=False), [category]),
                                  self.root / "ledger.jsonl", out=lambda *_: None, run=run)
        self.assertEqual(removed, 1)
        self.assertEqual([folder.exists() for folder in young + old], [True] * len(young) + [False] * len(old))
        self.assertEqual(len(list(self.store.glob("*/gate.json"))), len(young) + len(old))
        entry = json.loads((self.root / "ledger.jsonl").read_text())
        self.assertEqual((entry["category"], entry["outcome"]), ("kept-results", "removed"))
        # Once within the rule, a further --delete finds nothing to do.
        self.assertEqual(self.items(self.host(now=self.now), ["kept-results"])[str(self.store)].status, disk.KEPT)


class PullRequestCheckoutTests(Fixture):
    """The checkouts qk pr check keeps per pull request, listed and kept (vocaro/queuekeeper#397)."""
    def test_each_kept_pull_request_checkout_is_listed_and_kept(self):
        self.assertEqual(self.items(self.host(), ["pull-request-checkouts"]), {})
        folder = self.main / ".git/queuekeeper-pr-checks"
        for number in (12, 7):
            self.worktree(str(number), parent=folder)
        (folder / "7.lock").write_text("")
        items = self.items(self.host(), ["pull-request-checkouts"])
        self.assertEqual(list(items), [str(folder / "7"), str(folder / "12")])
        item = items[str(folder / "7")]
        self.assertEqual((item.category, item.status, item.command), ("pull-request-checkouts", disk.KEPT, None))
        self.assertIn("Project pull request 7's checkout", item.reason)
        self.assertIn("the next qk pr check removes it once GitHub says the pull request is merged or closed",
                      item.reason)
        # Listed by path however small, never folded into "and N smaller items" (vocaro/queuekeeper#401).
        lines = []
        disk.report(list(items.values()), None, [], 1024 ** 3, out=lines.append)
        self.assertTrue(any(str(folder / "7") in line for line in lines))
        self.assertFalse(any("smaller items" in line for line in lines))
        processes = [disk.Process(301, "python3", cwd=str(folder / "12"))]
        self.assertIn("in use", self.items(self.host(processes), ["pull-request-checkouts"])[str(folder / "12")].reason)


class QueueWorkerTests(Fixture):
    """The merge queue's checkouts beside the main checkouts: a gone project's reclaimed, a live project's idle ones
    candidates only when proven safe (vocaro/queuekeeper#407)."""
    def setUp(self):
        super().setUp()
        self.workers = self.development / "queuekeeper-workers"
        self.project_home = self.workers / "Project"
        self.checkout = self.worktree("Project", parent=self.project_home)
        self.beside = self.worktree("Project-beside", parent=self.project_home)
        for checkout, reason in ((self.checkout, merge_queue.CHECKOUT_REASON), (self.beside, merge_queue.BESIDE_REASON)):
            git(self.main, "worktree", "lock", "--reason", reason, str(checkout))
        self.ledger = self.root / "ledger.jsonl"

    def gone(self, name="Gone"):
        """A worker folder whose project's main checkout, and with it its Git directory, was deleted."""
        home = self.workers / name
        for child in (name, "queuekeeper"):
            (home / child).mkdir(parents=True)
            (home / child / ".git").write_text(f"gitdir: {self.development / name}/.git/worktrees/{child}\n")
            (home / child / "build.log").write_text("built\n")
        return home

    def remote(self, stderr, code=128):
        """A run that answers git ls-remote as stderr says, and runs everything else; calls lists each ls-remote."""
        calls = []
        def run(command, **options):
            if command[:2] == ["git", "ls-remote"]:
                calls.append(command)
                return subprocess.CompletedProcess(command, code, "", stderr)
            return subprocess.run(command, **options)
        git(self.main, "remote", "add", "origin", "git@github.com:vocaro/Project.git")
        self.publish()
        return run, calls

    def workers_of(self, host):
        return self.items(host, ["queue-workers"])

    def test_a_live_projects_checkouts_are_kept_while_recent_and_candidates_once_idle(self):
        recent = self.workers_of(self.host(now=time.time()))
        self.assertEqual(set(recent), {str(self.checkout), str(self.beside)})
        self.assertTrue(all(item.status == disk.KEPT for item in recent.values()))
        self.assertIn("Project's merge queue checkout for every gate; changed", recent[str(self.checkout)].reason)
        idle = self.workers_of(self.host())[str(self.beside)]
        self.assertEqual(idle.status, disk.CANDIDATE)
        self.assertIn("a bisect's newer half or a stacked gate; unchanged for", idle.reason)
        self.assertIn("HEAD landed on origin/main", idle.reason)
        self.assertEqual(idle.command[-5:], ["worktree", "remove", "--force", "--force", str(self.beside)])
        self.assertEqual(idle.command[2], str(self.main / ".git"))
        used = self.workers_of(self.host([disk.Process(41, "swift-build", cwd=str(self.beside))]))[str(self.beside)]
        self.assertEqual(used.status, disk.KEPT)
        self.assertIn("in use: PID 41", used.reason)
        # Queue-owned ignored caches are reconstructible.
        (self.main / ".git/info/exclude").write_text("cache/\n")
        (self.beside / "cache").mkdir()
        (self.beside / "cache/artifact").write_text("built")
        # A proven candidate is removed with its registration.
        with contextlib.redirect_stdout(StringIO()):
            disk.delete(list(self.workers_of(self.host()).values()),
                        lambda category: list(self.workers_of(self.host()).values()), self.ledger)
        self.assertFalse(self.beside.exists())
        self.assertNotIn(str(self.beside), git(self.main, "worktree", "list", "--porcelain"))

    def test_each_checkout_is_told_by_the_lock_the_queue_gives_its_role(self):
        # The queue locks those beside its own checkout with another reason, which once kept every one of them.
        own, beside = merge_queue.CHECKOUT_REASON, merge_queue.BESIDE_REASON
        roles = {"Project": own, "Project-beside": beside, "Project-docs": beside, "Project-isolation-stack": beside}
        for name, reason in roles.items():
            path = self.project_home / name
            if not path.exists():
                self.worktree(name, parent=self.project_home)
                git(self.main, "worktree", "lock", "--reason", reason, str(path))
            with self.subTest(name=name):
                self.assertEqual(self.workers_of(self.host())[str(path)].status, disk.CANDIDATE)
                week = self.workers_of(self.host(now=time.time() + 6 * 86400, cutoff=0.0))[str(path)]
                self.assertEqual(week.status, disk.CANDIDATE)
                for other in (beside if reason == own else own, "the owner's own checkout"):
                    git(self.main, "worktree", "unlock", str(path))
                    git(self.main, "worktree", "lock", "--reason", other, str(path))
                    item = self.workers_of(self.host())[str(path)]
                    self.assertEqual((item.status, item.command), (disk.KEPT, None))
                    self.assertIn("its queue ownership cannot be proven", item.reason)

    def test_a_worker_with_changes_or_unlanded_head_is_kept(self):
        (self.checkout / "README").write_text("changed")
        commit(self.beside, "unlanded", "work")
        host = self.host(cutoff=3600)
        items = self.workers_of(host)
        self.assertEqual(items[str(self.checkout)].status, disk.KEPT)
        self.assertIn("changes", items[str(self.checkout)].reason)
        self.assertEqual(items[str(self.beside)].status, disk.KEPT)
        self.assertIn("not proven landed", items[str(self.beside)].reason)

    def test_primary_worker_waits_a_day_under_pressure_and_only_for_safety_at_critical_space(self):
        def status(hours, free):
            host = self.host(now=time.time() + hours * 3600)
            sizes = disk.Sizes(measure=False)
            items = disk.inventory(host, sizes, ["queue-workers"])
            found, _ = disk.loosen(host, sizes, items, free * disk.GIB, 50 * disk.GIB, 100 * disk.GIB, ["queue-workers"])
            return next(item.status for item in found if item.path == str(self.checkout))
        self.assertEqual(status(38, 50), disk.KEPT)
        self.assertEqual(status(38, 48), disk.CANDIDATE)
        self.assertEqual(status(23, 20), disk.KEPT)
        self.assertEqual(status(24, 20), disk.CANDIDATE)
        self.assertEqual(status(0.5, 19), disk.CANDIDATE)
        (self.checkout / "README").write_text("changed")
        self.assertEqual(status(0.5, 19), disk.KEPT)

    def test_pressure_does_not_override_unknown_ownership(self):
        git(self.main, "worktree", "unlock", str(self.checkout))
        item = self.workers_of(self.host())[str(self.checkout)]
        self.assertEqual(item.status, disk.KEPT)
        self.assertIn("ownership", item.reason)

    def test_a_spare_checkout_waits_only_the_ordinary_idle_window_which_pressure_shortens(self):
        def status(hours, **values):
            items = self.workers_of(self.host(now=time.time() + hours * 3600, **values))
            self.assertEqual(items[str(self.checkout)].status, disk.KEPT)
            return items[str(self.beside)].status
        self.assertEqual(status(23), disk.KEPT)
        self.assertEqual(status(25), disk.CANDIDATE)
        self.assertEqual(status(2), disk.KEPT)
        self.assertEqual(status(2, cutoff=0.0), disk.CANDIDATE)
        self.assertEqual(status(0.5, cutoff=0.0), disk.KEPT)

    def test_a_spare_checkout_with_a_recent_failures_results_keeps_its_seven_days(self):
        (self.main / ".git/info/exclude").write_text(".build/\n")
        results = self.beside / ".build/queuekeeper/gate/results"
        results.mkdir(parents=True)
        def record(state, named, settled=time.time()):
            self.entry("qk1", [], state, settled=settled, why=f"1 test failed; see {named}.\nThen rebase")
            return self.workers_of(self.host(now=time.time() + 2 * 86400, cutoff=0.0))[str(self.beside)]
        kept = record("failed", results)
        self.assertEqual((kept.status, kept.command), (disk.KEPT, None))
        self.assertIn("holds the results of qk1", kept.reason)
        self.assertEqual(record("landed", results).status, disk.CANDIDATE)
        self.assertEqual(record("failed", results.parent / "gone").status, disk.CANDIDATE)
        self.assertEqual(record("failed", self.checkout / "README").status, disk.CANDIDATE)
        self.assertEqual(record("failed", results, time.time() - 6 * 86400).status, disk.CANDIDATE)

    def entry(self, identifier, commits, state, **fields):
        entries = self.main / ".git/queuekeeper-queue/entries"
        entries.mkdir(parents=True, exist_ok=True)
        (entries / f"{identifier}.json").write_text(json.dumps(
            {"id": identifier, "commits": commits, "tip": commits[-1] if commits else None, "state": state, **fields}))

    def gated(self, head, *identifiers, kind="gate.began"):
        directory = self.main / ".git/queuekeeper-queue"
        directory.mkdir(exist_ok=True)
        self.assertIsNotNone(events.emit(directory, kind, head=head, entries=list(identifiers)))

    def stacked(self):
        """The queue's copies in the spare checkout of a batch's commit and of a stacked entry's two on top, each with
        another hash and patch than its original; the originals, and the copies."""
        branch = self.worktree("branch", branch="branch")
        originals = [commit(branch, name, "work\n") for name in ("one", "two", "three")]
        copies = []
        for each in originals:
            git(self.beside, "cherry-pick", "--no-commit", each)
            (self.beside / "README").write_text(f"resolved {each}\n")  # as when it settled a conflict
            git(self.beside, "add", "README")
            git(self.beside, "commit", "-q", "-C", each)
            copies.append(git(self.beside, "rev-parse", "HEAD"))
        self.assertFalse(set(originals) & set(copies))
        self.entry("qk1", originals[:1], "landed")
        self.entry("qk2", originals[1:], "failed")
        self.gated(copies[0], "qk1", kind="round.began")
        self.gated(copies[2], "qk2")
        return originals, copies

    def spare(self):
        return self.workers_of(self.host())[str(self.beside)]

    def assertUntraced(self, words):
        item = self.spare()
        self.assertEqual((item.status, item.command), (disk.KEPT, None), item.reason)
        self.assertIn("not proven landed on origin/main, and " + words, item.reason)

    def test_a_spare_checkout_whose_commits_all_came_from_settled_entries_is_removed(self):
        originals, _ = self.stacked()
        for state in ("landed", "failed", "conflict", "removed"):
            self.entry("qk2", originals[1:], state)
            item = self.spare()
            self.assertEqual(item.status, disk.CANDIDATE, item.reason)
            self.assertIn("came from a settled entry of its queue", item.reason)
            self.assertNotIn("HEAD landed", item.reason)
        with contextlib.redirect_stdout(StringIO()):
            disk.delete([item], lambda category: list(self.workers_of(self.host()).values()), self.ledger)
        self.assertFalse(self.beside.exists())
        self.assertTrue(self.checkout.exists())

    def test_a_spare_checkout_whose_entries_wait_is_kept(self):
        originals, _ = self.stacked()
        for state in ("queued", "testing", "passed"):
            self.entry("qk2", originals[1:], state)
            item = self.spare()
            self.assertEqual((item.status, item.command), (disk.KEPT, None))
            self.assertIn("entries still wait", item.reason)

    def test_a_commit_the_queues_records_do_not_trace_keeps_a_spare_checkout(self):
        originals, copies = self.stacked()
        self.entry("qk1", [], "landed")
        self.assertUntraced(f"{copies[0][:12]} is not traced")
        other = self.worktree("other", branch="other")
        commit(other, "one", "another\n")
        git(other, "commit", "-q", "--amend", "--no-edit", "--date", "2001-01-01T00:00:00Z")
        self.entry("qk1", [git(other, "rev-parse", "HEAD")], "landed")  # another commit with the same subject
        self.assertUntraced(f"{copies[0][:12]} is not traced")
        self.entry("qk1", ["0" * 40], "landed")  # an original that Git no longer has
        self.assertUntraced(f"{copies[0][:12]} is not traced")
        (self.main / ".git/queuekeeper-queue/entries/qk1.json").unlink()
        self.assertUntraced("the record of qk1 cannot be read")
        self.entry("qk1", originals[:1], "landed")
        self.assertEqual(self.spare().status, disk.CANDIDATE)
        # A commit someone amended there is no head the queue gated, though it still looks like an entry's.
        (self.beside / "README").write_text("by hand\n")
        git(self.beside, "commit", "-q", "--amend", "--no-edit", "-a")
        self.assertUntraced("its queue's journal names no entry it gated")

    def test_a_pull_requests_merge_is_traced_by_the_head_it_merged(self):
        branch = self.worktree("branch", branch="branch")
        tip = commit(branch, "one", "work\n")
        git(self.beside, "merge", "-q", "--no-ff", "-m", "Merge pull request #1 from branch", tip)
        self.gated(git(self.beside, "rev-parse", "HEAD"), "qk1")
        self.entry("qk1", [tip], "landed", pullRequest={"number": 1})
        self.assertEqual(self.spare().status, disk.CANDIDATE)
        self.entry("qk1", [tip], "landed")
        self.assertUntraced(git(self.beside, "rev-parse", "HEAD")[:12])

    def test_the_queues_own_checkout_is_not_traced(self):
        branch = self.worktree("branch", branch="branch")
        original = commit(branch, "one", "work\n")
        git(self.checkout, "checkout", "-q", "--detach", original)
        self.entry("qk1", [original], "landed")
        self.gated(original, "qk1")
        item = self.workers_of(self.host())[str(self.checkout)]
        self.assertEqual(item.status, disk.KEPT)
        self.assertIn("not proven landed", item.reason)

    def test_queue_lock_and_waiting_entry_keep_workers(self):
        from queuekeeper import merge_queue
        queue = merge_queue.Queue(self.main)
        with queue.worker() as held:
            self.assertTrue(held)
            self.assertEqual(self.workers_of(self.host())[str(self.checkout)].status, disk.KEPT)
        item = self.workers_of(self.host())[str(self.checkout)]
        (queue.entries / "qk1.json").write_text(json.dumps({"state": "queued"}))
        with contextlib.redirect_stdout(StringIO()):
            disk.delete([item], lambda category: list(self.workers_of(self.host()).values()), self.ledger)
        self.assertTrue(self.checkout.exists())

    def test_a_gone_projects_folder_is_a_candidate_and_delete_removes_it(self):
        home = self.gone()
        item = self.workers_of(self.host())[str(home)]
        self.assertEqual(item.status, disk.CANDIDATE)
        self.assertIn("no checkout under", item.reason)
        self.assertIn("its checkout's Git directory is gone", item.reason)
        self.assertEqual(item.command, ["rm", "-rf", "--", str(home)])
        self.assertNotIn(str(home / "Gone"), self.workers_of(self.host()))  # one item for the whole folder
        with contextlib.redirect_stdout(StringIO()):
            removed = disk.delete([item], lambda category: list(self.workers_of(self.host()).values()), self.ledger)
        self.assertEqual(removed, 1)
        self.assertFalse(home.exists())
        self.assertTrue(self.checkout.exists() and self.beside.exists())

    def test_a_gone_projects_folder_is_kept_while_used_or_recent_and_checked_again(self):
        home = self.gone()
        used = self.workers_of(self.host([disk.Process(42, "python3", cwd=str(home / "queuekeeper"))]))[str(home)]
        self.assertEqual((used.status, used.command), (disk.KEPT, None))
        self.assertIn("in use: PID 42", used.reason)
        recent = self.workers_of(self.host(now=time.time()))[str(home)]
        self.assertEqual(recent.status, disk.KEPT)
        self.assertIn("but changed", recent.reason)
        item = self.workers_of(self.host())[str(home)]
        later = [disk.Process(43, "swift-build", cwd=str(home / "Gone"))]
        with contextlib.redirect_stdout(StringIO()):
            disk.delete([item], lambda category: list(self.workers_of(self.host(later)).values()), self.ledger)
        self.assertTrue(home.exists())
        self.assertIn("skipped: ", self.ledger.read_text())
        self.assertIn("in use: PID 43", self.ledger.read_text())

    def test_a_worker_whose_checkout_names_a_living_repository_is_not_gone(self):
        # No main checkout of that name, but the worker's own Git directory is there: the project only moved.
        moved = self.workers / "Moved"
        self.worktree("Moved", parent=moved)
        items = self.workers_of(self.host())
        self.assertNotIn(str(moved), items)
        self.assertEqual(items[str(moved / "Moved")].status, disk.KEPT)

    def test_a_project_whose_origin_is_not_found_is_a_candidate(self):
        run, calls = self.remote("ERROR: Repository not found.\nfatal: Could not read from remote repository.\n")
        item = self.workers_of(self.host(run=run))[str(self.project_home)]
        self.assertEqual(item.status, disk.CANDIDATE)
        self.assertIn("its origin, git@github.com:vocaro/Project.git, says the repository is not found", item.reason)
        self.assertIn("no entry waits in its queue", item.reason)
        self.assertEqual(len(calls), 1)

    def test_an_unanswered_origin_proves_nothing(self):
        for stderr, code in (("ssh: Could not resolve hostname github.com\n", 128),
                             ("git@github.com: Permission denied (publickey).\n", 128), ("", 0)):
            git(self.main, "remote", "remove", "origin") if "origin" in git(self.main, "remote") else None
            run, calls = self.remote(stderr, code)
            items = self.workers_of(self.host(run=run))
            self.assertNotIn(str(self.project_home), items, stderr)
            self.assertEqual(items[str(self.beside)].status, disk.CANDIDATE)
            self.assertEqual(len(calls), 1)

    def test_no_origin_a_waiting_entry_a_process_or_recent_work_keeps_a_project_without_asking_its_remote(self):
        def calls_with(*extra, **values):
            run, calls = self.remote("ERROR: Repository not found.\n")
            items = self.workers_of(self.host(*extra, run=run, **values))
            git(self.main, "remote", "remove", "origin")
            return items, calls
        entries = self.main / ".git/queuekeeper-queue/entries"
        entries.mkdir(parents=True)
        (entries / "qk1.json").write_text(json.dumps({"state": "landed"}))
        (entries / "qk2.json").write_text(json.dumps({"state": "queued"}))
        for items, calls in (calls_with(), calls_with([disk.Process(44, "python3", cwd=str(self.checkout))]),
                             calls_with(now=time.time())):
            self.assertNotIn(str(self.project_home), items)
            self.assertEqual(calls, [])
        (entries / "qk2.json").write_text(json.dumps({"state": "landed"}))
        items, calls = calls_with()
        self.assertEqual(items[str(self.project_home)].status, disk.CANDIDATE)
        # Without an origin, a project that only lives here is never gone.
        none = []
        run = lambda command, **options: none.append(command) if command[:2] == ["git", "ls-remote"] \
            else subprocess.run(command, **options)
        self.assertNotIn(str(self.project_home), self.workers_of(self.host(run=run)))
        self.assertEqual(none, [])


class RenamedProjectWorkerTests(Fixture):
    """The merge queue's checkouts of a project whose main checkout has another name since: its queue makes new ones
    under that name, so these go once they are proven unused, and the report names the rename."""
    def setUp(self):
        super().setUp()
        self.ledger = self.root / "ledger.jsonl"
        self.workers = self.development / "queuekeeper-workers"
        self.old_home = self.workers / "Project"
        self.checkout = self.worktree("Project", parent=self.old_home)
        self.beside = self.worktree("Project-beside", parent=self.old_home)
        self.kit = self.development / "queuekeeper"
        self.kit.mkdir()
        git(self.kit, "init", "-q", "-b", "main")
        commit(self.kit, "README", "toolkit\n")
        git(self.kit, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.copy = self.old_home / "queuekeeper"
        git(self.kit, "worktree", "add", "-q", "--detach", str(self.copy), "origin/main")
        for repository, checkout, reason in ((self.main, self.checkout, merge_queue.CHECKOUT_REASON),
                                             (self.main, self.beside, merge_queue.BESIDE_REASON),
                                             (self.kit, self.copy, merge_queue.TOOLKIT_REASON)):
            git(repository, "worktree", "lock", "--reason", reason, str(checkout))
        self.old_main = self.main
        self.main = self.development / "Renamed"
        self.old_main.rename(self.main)
        git(self.main, "worktree", "repair", str(self.checkout), str(self.beside))

    def workers_of(self, processes=(), **values):
        return self.items(self.host(processes, **values), ["queue-workers"])

    def delete(self, items, processes=(), goal=None, run=subprocess.run, **values):
        """What the ledger records of --delete for items, by path, each checked again with processes."""
        self.ledger.unlink(missing_ok=True)
        with contextlib.redirect_stdout(StringIO()):
            disk.delete(items, lambda category: list(self.workers_of(processes, **values).values()), self.ledger,
                        goal=goal, run=run)
        return [(entry["path"], entry["outcome"]) for entry in map(json.loads, self.ledger.read_text().splitlines())]

    def assertKept(self, items, *words, path=None):
        """The project's own checkout, or the one at path, is kept for a reason with words, and no command is given."""
        item = items[str(path or self.checkout)]
        self.assertEqual((item.status, item.command), (disk.KEPT, None), item.reason)
        for each in words: self.assertIn(each, item.reason)

    def test_the_renamed_projects_queue_uses_a_folder_of_its_new_name(self):
        queue = merge_queue.Queue(self.main)
        self.assertEqual(queue.checkout, self.workers / "Renamed/Renamed")
        self.assertEqual(merge_queue.Queue(self.checkout).checkout, queue.checkout)

    def test_each_checkout_is_a_candidate_that_names_the_rename_and_delete_removes_them_all(self):
        items = self.workers_of()
        self.assertEqual(set(items), {str(self.checkout), str(self.beside), str(self.copy)})
        for path, repository in ((self.checkout, self.main), (self.beside, self.main), (self.copy, self.kit)):
            item = items[str(path)]
            self.assertEqual(item.status, disk.CANDIDATE, item.reason)
            self.assertIn("Project is now Renamed", item.reason)
            self.assertIn("HEAD landed on origin/main", item.reason)
            self.assertNotIn("makes the checkout again", item.reason)
            self.assertEqual(item.command, ["git", "--git-dir", str(repository / ".git"), "worktree", "remove",
                                            "--force", "--force", str(path)])
        outcomes = self.delete(list(items.values()))
        self.assertEqual(sorted(outcomes), sorted((path, "removed") for path in items))
        self.assertEqual(outcomes[-1][0], str(self.checkout))  # its registration proves the others' project
        self.assertFalse(self.old_home.exists())
        self.assertTrue(self.workers.exists() and (self.main / "README").exists() and (self.kit / "README").exists())
        for repository in (self.main, self.kit):
            self.assertNotIn(str(self.old_home), git(repository, "worktree", "list", "--porcelain"))
        self.assertEqual(self.workers_of(), {})

    def test_the_ordinary_idle_window_applies_not_a_living_queues_seven_days(self):
        day = time.time() + 25 * 3600
        self.assertTrue(all(item.status == disk.CANDIDATE for item in self.workers_of(now=day).values()))
        self.assertKept(self.workers_of(now=time.time() + 23 * 3600), "Project is now Renamed", "changed 23 h ago")
        # It shortens to the ordinary floor when the volume is short of space, as a gone project's does.
        hours = time.time() + 2 * 3600
        self.assertKept(self.workers_of(now=hours))
        self.assertTrue(all(item.status == disk.CANDIDATE for item in self.workers_of(now=hours, cutoff=0.0).values()))
        self.assertKept(self.workers_of(now=time.time() + 1800, cutoff=0.0))

    def test_under_pressure_the_checkout_that_proves_the_rename_still_goes_last(self):
        long_ago = time.time() - 30 * 86400
        real = disk.last_activity
        with patch.object(disk, "last_activity", lambda path: long_ago if path == self.checkout else real(path)):
            items = self.workers_of()
            self.assertGreater(items[str(self.checkout)].idle, items[str(self.copy)].idle)
            outcomes = self.delete(list(items.values()), goal=2 ** 80)
        self.assertEqual([outcome for _, outcome in outcomes], ["removed"] * 3)
        self.assertEqual(outcomes[-1][0], str(self.checkout))
        self.assertFalse(self.old_home.exists())

    def test_a_checkout_in_use_is_kept_and_checked_again(self):
        items = list(self.workers_of().values())
        used = [disk.Process(51, "swift-build", cwd=str(self.checkout))]
        self.assertKept(self.workers_of(used), "in use: PID 51", "Project is now Renamed")
        self.assertIn(str(self.checkout), [path for path, outcome in self.delete(items, used) if "in use: PID 51" in outcome])
        self.assertTrue(self.checkout.exists() and self.old_home.exists())

    def test_what_is_kept_beside_the_projects_checkout_keeps_that_checkout(self):
        # Without its registration the rest would read as a gone project's folder, which goes without any proof.
        used = self.workers_of([disk.Process(52, "python3", cwd=str(self.copy))])
        self.assertKept(used, "in use: PID 52", path=self.copy)
        self.assertKept(used, "kept as long as queuekeeper beside it")
        self.assertEqual(used[str(self.beside)].status, disk.CANDIDATE)
        (self.copy / "README").write_text("changed\n")
        items = self.workers_of()
        self.assertKept(items, "its worktree has changes", path=self.copy)
        self.assertKept(items, "kept as long as queuekeeper beside it")
        self.delete(list(items.values()))
        self.assertFalse(self.beside.exists())
        self.assertTrue(self.checkout.exists() and self.copy.exists())

    def test_a_checkout_with_work_is_kept(self):
        (self.checkout / "notes").write_text("untracked\n")
        self.assertKept(self.workers_of(), "its worktree has changes")
        (self.checkout / "notes").unlink()
        self.assertEqual(self.workers_of()[str(self.checkout)].status, disk.CANDIDATE)
        (Path(git(self.checkout, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").write_text("0" * 40)
        self.assertKept(self.workers_of(), "a Git operation is in progress")
        (Path(git(self.checkout, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").unlink()
        commit(self.checkout, "unlanded", "work\n")
        self.assertKept(self.workers_of(), "its HEAD is not proven landed")

    def test_an_entry_waiting_in_the_renamed_projects_queue_keeps_them(self):
        items = list(self.workers_of().values())
        entry = merge_queue.Queue(self.main).entries / "qk1.json"
        entry.write_text(json.dumps({"state": "queued"}))
        for path in (self.checkout, self.beside, self.copy):
            self.assertKept(self.workers_of(), "entries still wait in its queue", path=path)
        self.assertTrue(all("entries still wait" in outcome for _, outcome in self.delete(items)))
        self.assertTrue(self.checkout.exists())
        entry.write_text(json.dumps({"state": "landed"}))
        self.assertEqual(self.workers_of()[str(self.checkout)].status, disk.CANDIDATE)

    def test_the_renamed_projects_running_worker_keeps_them(self):
        items = list(self.workers_of().values())
        with merge_queue.Queue(self.main).worker() as held:
            self.assertTrue(held)
            for path in (self.checkout, self.beside, self.copy):
                self.assertKept(self.workers_of(), "its queue worker is running", path=path)
            outcomes = self.delete(items)
        self.assertEqual({outcome for _, outcome in outcomes}, {"skipped: queue locks unavailable"})
        self.assertTrue(self.checkout.exists())

    def test_the_renamed_projects_queue_is_locked_while_a_checkout_is_removed(self):
        states = []
        def run(command, **options):
            if "remove" in command:
                for name in ("worker.lock", "state.lock"):
                    with (self.main / ".git/queuekeeper-queue" / name).open("a") as lock:
                        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError: states.append(name)
            return subprocess.run(command, **options)
        self.delete(list(self.workers_of().values()), run=run)
        self.assertEqual(states, ["worker.lock", "state.lock"] * 3)

    def test_a_registration_that_cannot_be_read_or_is_not_the_queues_keeps_them(self):
        admin = Path(git(self.checkout, "rev-parse", "--absolute-git-dir"))
        for name, words in (("gitdir", "/nowhere/.git\n"), ("gitdir", None), ("locked", "the owner's own checkout\n"),
                            ("locked", None), ("commondir", "/nowhere\n")):
            file = admin / name
            before = file.read_text()
            file.write_text(words) if words else file.unlink()
            with self.subTest(name=name, words=words):
                items = self.workers_of()
                self.assertNotIn(str(self.old_home), items)
                for path in (self.checkout, self.beside, self.copy):
                    self.assertKept(items, "the owning project cannot be proven", path=path)
            file.write_text(before)
        self.assertEqual(self.workers_of()[str(self.checkout)].status, disk.CANDIDATE)

    def test_a_link_to_the_repository_that_cannot_be_read_does_not_read_as_a_gone_project(self):
        link = self.checkout / ".git"
        link.chmod(0)
        self.addCleanup(link.chmod, 0o600)
        items = self.workers_of()
        self.assertNotIn(str(self.old_home), items)
        self.assertKept(items, "the owning project cannot be proven")

    def test_a_project_not_renamed_keeps_its_seven_days(self):
        for name in ("Renamed", "PROJECT"):
            self.main = self.main.rename(self.development / name)
            home = self.workers / name
            if name == "PROJECT":  # the same folder as Project's, where the volume ignores case, so a living queue's
                if not self.old_main.exists(): self.skipTest("this volume tells names apart by case")
                git(self.main, "worktree", "repair", str(self.checkout), str(self.beside))
                path = self.checkout
            else:
                path = self.worktree(name, parent=home)
                git(self.main, "worktree", "lock", "--reason", merge_queue.CHECKOUT_REASON, str(path))
            with self.subTest(name=name):
                items = self.workers_of(now=time.time() + 6 * 86400)
                self.assertKept(items, "changed 6.0 days ago", path=path)
                self.assertNotIn("is now", items[str(path)].reason)

    def test_a_new_project_of_the_old_name_and_a_project_elsewhere_are_no_rename(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.main.rename(elsewhere / "Renamed")
        git(elsewhere / "Renamed", "worktree", "repair", str(self.checkout), str(self.beside))
        self.assertKept(self.workers_of(), "the owning project cannot be proven")
        (elsewhere / "Renamed").rename(self.main)
        git(self.main, "worktree", "repair", str(self.checkout), str(self.beside))
        day = time.time() + 25 * 3600
        items = self.workers_of(now=day)
        self.assertEqual({item.status for item in items.values()}, {disk.CANDIDATE})
        self.old_main.mkdir()
        self.assertEqual(self.workers_of()[str(self.checkout)].status, disk.CANDIDATE)  # a folder is no checkout
        git(self.old_main, "init", "-q")
        # That project's queue uses the folder again, so its seven days apply, also to what was a candidate before.
        outcomes = self.delete(list(items.values()), now=day)
        self.assertEqual([outcome.split(": ")[0] for _, outcome in outcomes], ["skipped"] * 3)
        self.assertTrue(self.checkout.exists() and self.beside.exists() and self.copy.exists())
        self.assertKept(self.workers_of(), "its registration belongs to another repository")


class ProgressTests(Extended):
    """vocaro/queuekeeper#212: a run says on stderr which pass it is in and how far it has got, at most one line
    each interval besides the forced ones, and its stdout reaches a file line by line."""

    def test_progress_is_throttled_apart_from_forced_lines(self):
        clock, lines = [0.0], []
        progress = disk.Progress(lines.append, interval=10, clock=lambda: clock[0])
        for second in range(31):
            clock[0] = float(second)
            progress(f"tick {second}")
            if second == 15: progress("pass", force=True)
        # The first line, one 10 s after each line written, and the forced one, which restarts the interval.
        self.assertEqual(lines, ["tick 0", "tick 10", "pass", "tick 25"])

    def test_each_pass_and_item_checked_is_reported(self):
        lines = []
        sizes = disk.Sizes(measure=False, progress=lambda line, force=False: lines.append((line, force)))
        disk.inventory(self.host(), sizes)
        self.assertIn(("Inventorying scratch.", True), lines)
        self.assertIn((f"Inventorying scratch: 2 items checked, now {self.scratch}.", False), lines)

    def test_delete_says_which_removal_it_starts_before_it_runs(self):
        said = []
        disk.delete(self.collect(), lambda category: self.collect(categories=[category]), self.ledger,
                    out=said.append, progress=lambda line, force=False: said.append(line))
        self.assertEqual(said[1:6], ["Checking the scratch candidates again.",
                                     f"Removing 1 of 2 scratch candidates: {self.other}",
                                     f"removed: {self.other}",
                                     f"Removing 2 of 2 scratch candidates: {self.scratch}",
                                     f"removed: {self.scratch}"])

    def test_json_carries_no_progress_and_stdout_is_line_buffered(self):
        stdout, stderr = TextIOWrapper(BytesIO(), encoding="utf-8"), StringIO()
        with patch.object(disk.Host, "current", return_value=self.host()), \
                patch.object(disk, "PLUGIN_PRIMES", [lambda host: [(self.root / "tmp", 1)]]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(cli.main(["--project", str(self.root), "disk", "--json"]), 0)
        self.assertTrue(stdout.line_buffering)
        stdout.seek(0)
        found = json.loads(stdout.read())
        self.assertEqual({item["path"] for item in found["items"]}, {str(self.scratch), str(self.other)})
        progress = stderr.getvalue().splitlines()
        self.assertEqual(progress[:3], ["Listing the account's processes with lsof and ps.",
                                        f"Measuring {self.root / 'tmp'} in one du pass, 1 of 1.",
                                        "Inventorying kept-results."])
        self.assertIn("Inventorying scratch.", progress)


class CommandTests(Extended):
    def run_disk(self, *arguments, processes=()):
        host = self.host(processes)
        output = StringIO()
        with patch.object(disk.Host, "current", return_value=host), \
                patch.object(disk.Sizes, "prime", autospec=True) as prime, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--project", str(self.root), "disk", *arguments]), 0)
        return {(str(call.args[1]), call.args[2]) for call in prime.call_args_list}, output.getvalue()

    def test_disk_reports_and_changes_nothing(self):
        _, text = self.run_disk("--min-size-mb", "0")
        self.assertIn("This inventory changed nothing", text)
        self.assertIn(f"$ rm -rf -- {self.scratch}", text)
        self.assertTrue(self.scratch.exists())

    def test_disk_measures_only_the_folders_a_plugin_names(self):
        scanned, text = self.run_disk()
        self.assertEqual(scanned, set())
        with patch.object(disk, "PLUGIN_PRIMES", [lambda host: [(self.root / "tmp", 1), (None, 2)]]):
            scanned, text = self.run_disk()
        self.assertEqual(scanned, {(str(self.root / "tmp"), 1)})
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            self.run_disk("--map")

    def test_a_dry_run_lists_only_what_delete_would_remove(self):
        busy = [disk.Process(79, "swift-build", cwd=str(self.other))]
        _, text = self.run_disk("--dry-run", processes=busy)
        self.assertIn("Dry run: nothing was removed", text)
        self.assertIn(f"$ rm -rf -- {self.scratch}", text)
        self.assertNotIn(str(self.other), text)  # kept: a process works in it
        self.assertIn("In all: 1 items", text)
        self.assertIn("allocated", text.splitlines()[-1])
        self.assertTrue(self.scratch.exists())
        _, text = self.run_disk("--dry-run", "--json", processes=busy)
        self.assertEqual([item["path"] for item in json.loads(text)["items"]], [str(self.scratch)])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            self.run_disk("--dry-run", "--delete")

    def test_yes_reaches_delete_only_with_delete(self):
        def approval(*arguments):
            with patch.object(disk, "delete") as delete:
                self.run_disk(*arguments)
            return delete.call_args.kwargs["approval"] if delete.called else "not called"
        self.assertIsNone(approval("--delete"))
        self.assertEqual(approval("--delete", "--yes"), "")
        self.assertEqual(approval("--delete", "--yes", "owner, 2026-11-04 chat"), "owner, 2026-11-04 chat")
        error = StringIO()
        with patch.object(disk, "delete") as delete, contextlib.redirect_stderr(error):
            self.assertEqual(cli.main(["--project", str(self.root), "disk", "--yes"]), 2)
        self.assertFalse(delete.called)
        self.assertIn("--yes names who asked for --delete's removals", error.getvalue())


class PressureTests(Extended):
    """Under the low-space trigger every idle limit shortens to its floor, the likeliest to free space go first and
    deletion stops at the measured goal (owner's decisions, 2026-11-26 and 2026-12-12)."""
    GIB = disk.GIB

    def aged(self, idles):
        """A plugin's items, each kept for 7 days of idleness or, loosened, IDLE_FLOOR: (name, idle, GiB) each."""
        def items(host, usage, sizes, wanted):
            if "scratch" not in wanted: return []
            limit = host.window(7 * 86400)
            return [disk.Item("scratch", name, disk.CANDIDATE if idle >= limit else disk.KEPT, f"idle {idle}",
                              int(gib * self.GIB), ["true"], idle) for name, idle, gib in idles]
        return items

    def loosened(self, idles, free, low=50, goal=100):
        listed = self.aged(idles)
        with patch.object(disk, "PLUGIN_ITEMS", [listed]), patch.dict(disk.PLUGIN_CATEGORIES, {listed: ["scratch"]}):
            host, sizes = self.host(), disk.Sizes(measure=False)
            items = disk.inventory(host, sizes)
            found, pressure = disk.loosen(host, sizes, items, int(free * self.GIB), int(low * self.GIB),
                                          int(goal * self.GIB))
        return {item.path: item for item in found}, pressure, host

    def test_every_item_past_its_floor_is_a_candidate_whatever_the_goal_needs(self):
        days = 86400
        idles = [("old", 8 * days, 5), ("week", 6 * days, 20), ("days", 3 * days, 20), ("hours", 5 * 3600, 20),
                 ("now", 600, 20)]
        items, pressure, host = self.loosened(idles, free=40, goal=80)
        # Allocated size overstates what clones free, so the plan does not stop where its sum reaches the goal.
        self.assertEqual({path for path, item in items.items() if item.status == disk.CANDIDATE},
                         {"old", "week", "days", "hours"})
        self.assertEqual(items["now"].status, disk.KEPT)  # within IDLE_FLOOR
        self.assertEqual(pressure.standard, 5 * self.GIB)
        self.assertEqual(pressure.reached, 65 * self.GIB)
        self.assertEqual(pressure.cutoff, 0.0)
        self.assertEqual(host.cutoff, 0.0)
        self.assertIn("loosened: 40.0 GiB free is under 50.0 GiB, so every idle limit shortens to its floor",
                      items["days"].reason)
        self.assertNotIn("loosened", items["old"].reason)  # a candidate under the standard rules
        lines = []
        pressure.report(lines.append)
        self.assertIn("lists every candidate down to the floors, 65.0 GiB of allocated space", lines[1])
        self.assertIn("40.0 GiB must be freed to reach the 80.0 GiB goal", lines[1])
        self.assertIn("stops as soon as measured free space reaches the goal", lines[1])
        self.assertIn("How much space the removals can free is unknown", lines[1])

    def test_enough_free_space_or_no_trigger_keeps_the_standard_limits(self):
        idles = [("old", 8 * 86400, 60), ("days", 3 * 86400, 20)]
        items, pressure, host = self.loosened(idles, free=50)
        self.assertEqual(items["days"].status, disk.KEPT)
        self.assertIsNone(host.cutoff)
        # Under the trigger the standard candidates no longer end the search: everything up to the floors is listed.
        items, pressure, _ = self.loosened(idles, free=45)
        self.assertEqual(items["days"].status, disk.CANDIDATE)
        # The trigger at 0 keeps the standard limits however little is free.
        items, pressure, _ = self.loosened(idles[1:], free=1, low=0)
        self.assertEqual(items["days"].status, disk.KEPT)
        self.assertIsNone(pressure.cutoff)
        # With nothing past a floor, the standard rules stay.
        items, pressure, host = self.loosened([("now", 600, 1)], free=20)
        self.assertIsNone(host.cutoff)
        lines = []
        pressure.report(lines.append)
        self.assertIn("no rule's idle limit can shorten further", lines[0])

    def test_pressure_deletes_the_items_that_free_real_space_first_and_a_group_together(self):
        def item(name, idle, rank=0, group=None, status=disk.CANDIDATE):
            return disk.Item("scratch", name, status, "test", 1, ["true"], idle, rank=rank, group=group)
        found = [item("lone-old", 900, rank=1), item("cache", 100), item("kind-a", 500, rank=0, group="a"),
                 item("kind-a-template", 100, rank=0, group="a"), item("old-cache", 800),
                 item("lone-new", 50, rank=1), item("kept", 1000, status=disk.KEPT)]
        self.assertEqual([found.path for found in disk.deletion_order(found)],
                         ["old-cache", "kind-a", "kind-a-template", "cache", "lone-old", "lone-new"])

    def test_pressure_deletion_stops_when_measured_free_space_reaches_the_goal(self):
        names = ["a", "b", "c"]
        made = [disk.Item("scratch", name, disk.CANDIDATE, "test", 50, ["true"], idle)
                for name, idle in zip(names, (3, 2, 1))]
        readings = iter([10, 10, 14, 14, 16, 16, 19, 19, 19])
        lines, ran = [], []
        def run(command, **options):
            ran.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        disk.delete(made, lambda category: made, self.ledger, out=lines.append, run=run, free=lambda: next(readings),
                    goal=15)
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([entry["path"] for entry in entries], ["a", "b"])  # 14 < 15, then 16 reaches it
        self.assertEqual(len(ran), 2)
        self.assertIn("Stopped at the goal: measured free space 16 B reached 15 B; 1 further candidates", lines[-1])

    def test_pressure_deletion_that_runs_out_of_candidates_says_it_is_still_short(self):
        made = [disk.Item("scratch", "a", disk.CANDIDATE, "test", 50, ["true"], 1)]
        readings = iter([10, 10, 12, 12])
        lines = []
        run = lambda command, **options: subprocess.CompletedProcess(command, 0, "", "")
        disk.delete(made, lambda category: made, self.ledger, out=lines.append, run=run, free=lambda: next(readings),
                    goal=100)
        self.assertIn("Every candidate was tried and measured free space is 12 B, still 88 B short of the 100 B goal",
                      lines[-1])

    def test_without_the_trigger_delete_goes_by_category_and_never_stops_early(self):
        readings = iter([1000] * 20)
        lines = []
        disk.delete(self.collect(), lambda category: self.collect(categories=[category]), self.ledger,
                    out=lines.append, free=lambda: next(readings))
        self.assertEqual(sum(line.startswith("removed:") for line in lines), 2)
        self.assertNotIn("goal", " ".join(lines))

    def test_the_plan_says_it_lists_everything_up_to_the_floors(self):
        lines = []
        disk.plan(self.collect(), lines.append, goal=100 * self.GIB)
        self.assertIn("lists everything up to the floors", lines[1])
        self.assertIn("stops when measured free space reaches 100.0 GiB", lines[1])
        lines.clear()
        disk.plan(self.collect(), lines.append)
        self.assertNotIn("floors", " ".join(lines))

    def test_the_window_never_lengthens_a_limit_or_shortens_it_below_its_floor(self):
        host = self.host()
        self.assertEqual(host.window(86400), 86400)
        host.cutoff = 7200
        self.assertEqual((host.window(86400), host.window(3600), host.window(86400, 4 * 3600)), (7200, 3600, 14400))
        host.cutoff = 0
        self.assertEqual((host.window(86400), host.window(600)), (disk.IDLE_FLOOR, 600))

    def test_the_command_loosens_under_the_trigger_and_delete_checks_again_at_the_same_limit(self):
        # Changed 3 hours before the inventory: kept by the standard 24 hours, a candidate loosened.
        for folder in (self.scratch, self.other): os.utime(folder, (LATER - 3 * 3600, LATER - 3 * 3600))
        host = self.host()
        # host_isolation turns the trigger off; this test takes the defaults.
        defaults = patch.dict(os.environ, {"QUEUEKEEPER_DISK_LOW_GB": "50", "QUEUEKEEPER_DISK_GOAL_GB": "100"})
        defaults.start()
        self.addCleanup(defaults.stop)
        def run(*arguments, free=40):
            output = StringIO()
            with patch.object(disk.Host, "current", return_value=host), patch.object(disk.Sizes, "prime"), \
                    patch.object(disk, "volume_usage", return_value=(2000 * self.GIB, 1960 * self.GIB, free * self.GIB)), \
                    patch.object(disk, "ledger_path", return_value=self.ledger), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(StringIO()):
                self.assertEqual(cli.main(["--project", str(self.root), "disk", "--min-size-mb", "0", *arguments]), 0)
            return output.getvalue()
        self.assertIn("kept", run(free=60).split(str(self.scratch))[0].rsplit("\n", 1)[-1])
        text = run()
        self.assertIn("Short of space: 40.0 GiB free is under 50.0 GiB", text)
        self.assertIn("loosened:", text)
        self.assertIn(f"$ rm -rf -- {self.scratch}", text)
        self.assertNotIn("loosened", run("--low-free-gb", "0"))
        value = json.loads(run("--json"))
        self.assertEqual(value["pressure"]["basis"], "allocated")
        self.assertEqual(value["pressure"]["low"], 50 * self.GIB)
        self.assertIsNotNone(value["pressure"]["cutoff"])
        with patch.dict(os.environ, {"QUEUEKEEPER_DISK_LOW_GB": "30"}):
            self.assertNotIn("loosened", run())
        os.utime(self.scratch, (LATER - 60, LATER - 60))
        self.assertIn("below the critical", run("--delete", free=19))
        self.assertFalse(self.scratch.exists())
        self.assertFalse(self.other.exists())
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual({entry["outcome"] for entry in entries}, {"removed"})

    def test_an_item_whose_folder_went_with_an_earlier_removal_is_skipped(self):
        gone = disk.Item("scratch", "Project Duo template", disk.CANDIDATE, "goes with its kind", 1, ["false"],
                         location=str(self.root / "deleted-device"))
        removed = disk.delete([gone], lambda category: [gone], self.ledger, out=lambda line: None)
        self.assertEqual(removed, 0)
        self.assertEqual(json.loads(self.ledger.read_text())["outcome"], "skipped: already removed with an earlier item")


class FarmCopiesTests(Extended):
    """What `qk disk` lists of the copies other Macs' dispatches left on this one (vocaro/queuekeeper#677)."""

    def setUp(self):
        super().setUp()
        self.farm = self.home / offload_host.FARM_ROOT
        (self.farm / "repositories").mkdir(parents=True)
        self.old = self.copy("old", 40)
        self.new = self.copy("new", 2)

    def copy(self, name, days, slots=(0,)):
        """A name's repository and checkouts as dispatches leave them, last used so many days before LATER."""
        repository = self.farm / f"repositories/{name}.git"
        git(self.root, "init", "-q", "--bare", str(repository))
        git(self.main, "push", "-q", str(repository), "HEAD:refs/queuekeeper/checkouts/first")
        for slot in slots:
            tree = self.farm / f"checkouts/{name}/{slot}/{name}"
            git(repository, "worktree", "add", "-q", "--detach", str(tree), "refs/queuekeeper/checkouts/first")
            (tree.parents[1] / f"{slot}.lock").write_text("{}\n")
        self.used(name, days)
        return repository

    def used(self, name, days):
        repository, at = self.farm / f"repositories/{name}.git", LATER - days * 86400
        for path in (*(self.farm / f"checkouts/{name}").glob("*.lock"), repository / "packed-refs",
                     *(repository / part for part in ("refs", "refs/queuekeeper", "refs/queuekeeper/checkouts"))):
            if path.exists(): os.utime(path, (at, at))

    def listed(self, **options):
        return {Path(item.path).name.removesuffix(".git"): item for item in farm_copies.items(self.host(), **options)}

    def tree(self):
        """Every path under the farm with what a write would change of it."""
        return {str(path): (path.lstat().st_mtime_ns, path.lstat().st_size) for path in self.farm.rglob("*")}

    def run_disk(self, *arguments, free=None):
        output, error = StringIO(), StringIO()
        volume = patch.object(disk, "volume_usage", lambda path=None: (10 ** 12, 10 ** 12 - free, free)) if free \
            else contextlib.nullcontext()
        with patch.object(disk.Host, "current", side_effect=lambda *_: self.host()), \
                patch.object(disk.Host, "local", side_effect=lambda *_: self.host()), \
                patch.object(disk, "ledger_path", return_value=self.ledger), volume, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            self.assertEqual(cli.main(["--project", str(self.root), "disk", *arguments]), 0, error.getvalue())
        return output.getvalue()

    def test_each_name_says_what_is_known_and_changes_nothing(self):
        git(self.old, "config", "remote.origin.url", "https://me:secret@example.com/me/old.git")
        (self.farm / "checkouts/old/0/old/.build/queuekeeper/tests").mkdir(parents=True)
        before = self.tree()
        found = self.listed()
        self.assertEqual(self.tree(), before)
        self.assertEqual(set(found), {"old", "new"})
        for item in found.values(): self.assertEqual((item.status, item.command, item.measured), (disk.KEPT, None, True))
        old = found["old"]
        self.assertGreater(old.size, 0)
        self.assertAlmostEqual(old.idle, 40 * 86400, delta=60)
        for words in ("last used by a dispatch 40.0 days ago", "no run holds a checkout of it", "1 checkout slot ",
                      "results kept in slot 0", "origin https://example.com/me/old.git",
                      "whether origin has its commits is not known"):
            self.assertIn(words, old.reason)
        self.assertNotIn("secret", old.reason)
        self.assertIn("no results found", found["new"].reason)
        self.assertIn("no origin", found["new"].reason)

    def test_a_held_slot_is_said_and_its_lock_is_never_taken(self):
        lock = self.farm / "checkouts/old/0.lock"
        real, taken = fcntl.flock, []
        with lock.open("r+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with patch.object(fcntl, "flock", side_effect=lambda *call: (taken.append(call), real(*call))[1]):
                found = self.listed()
        self.assertIn("a run holds its checkout in slot 0", found["old"].reason)
        self.assertNotIn("a run holds", found["new"].reason)
        self.assertEqual(taken, [])
        self.assertFalse(farm_copies.locked(lock))
        self.assertFalse(farm_copies.locked(self.farm / "checkouts/old/7.lock"))

    def test_commits_are_compared_with_origin_s_branches_only_where_those_were_fetched(self):
        git(self.old, "update-ref", "refs/remotes/origin/main", "refs/queuekeeper/checkouts/first")
        self.assertIn("every commit its refs and checkouts name is on origin's branches", self.listed()["old"].reason)
        # A checkout's own commit counts, which no ref names.
        tree = self.farm / "checkouts/old/0/old"
        commit(tree, "work.txt", "only here\n")
        self.assertIn("1 commit not on origin's branches as last fetched here", self.listed()["old"].reason)
        git(self.old, "pack-refs", "--all")
        self.assertIn("1 commit not on origin's branches", self.listed()["old"].reason)

    def test_a_toolkit_s_repository_names_the_projects_it_is_checked_out_beside(self):
        kit = self.copy("kit", 1, slots=())
        git(kit, "worktree", "add", "-q", "--detach", str(self.farm / "checkouts/new/0/kit"),
            "refs/queuekeeper/checkouts/first")
        self.used("kit", 3)
        with (self.farm / "checkouts/new/0.lock").open("r+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            item = self.listed()["kit"]
        self.assertEqual(item.path, str(kit))
        self.assertAlmostEqual(item.idle, 3 * 86400, delta=60)
        self.assertIn("also checked out beside new", item.reason)
        self.assertIn("a run holds a slot of new that has a checkout of it", item.reason)

    def test_a_size_not_measured_in_time_is_said_and_the_longest_unused_are_measured_first(self):
        measured = []
        def run(command, **options):
            if "du" not in command: return subprocess.run(command, **options)
            measured.append(command[-1])
            if "/new" in command[-1]: raise subprocess.TimeoutExpired(command, options["timeout"])
            return subprocess.CompletedProcess(command, 0, f"4\t{command[-1]}\n", "")
        host = self.host(run=run)
        found = {Path(item.path).name: item for item in farm_copies.items(host, seconds=600)}
        self.assertEqual([("/old" in path, "/new" in path) for path in measured],
                         [(True, False)] * 2 + [(False, True)] * 2)
        self.assertEqual((found["old"].size, found["old"].measured), (8192, True))
        self.assertEqual((found["new"].size, found["new"].measured), (0, False))
        self.assertIn("size not measured in time", found["new"].reason)
        # Out of time, nothing more is started.
        measured.clear()
        farm_copies.items(host, seconds=0)
        self.assertEqual(measured, [])

    def test_the_report_puts_names_long_unused_first_and_offers_no_command(self):
        text = self.run_disk("--min-size-mb", "0")
        self.assertIn("2 names, ", text)
        self.assertIn("; 1 not used for 30 days, ", text)
        self.assertLess(text.index(str(self.farm / "checkouts/old")), text.index(str(self.farm / "checkouts/new")))
        self.assertNotIn(f"{self.farm}/checkouts/old\n            $", text)
        self.assertNotRegex(text, rf"\$ .*{self.farm}")
        items = json.loads(self.run_disk("--only", "farm-copies", "--json"))["items"]
        self.assertEqual([(item["category"], item["status"], item["command"]) for item in items],
                         [("farm-copies", disk.KEPT, None)] * 2)

    def test_delete_leaves_every_copy_also_when_space_is_short(self):
        paths = [path for name in ("old", "new") for path in
                 (self.farm / f"repositories/{name}.git/HEAD", self.farm / f"checkouts/{name}/0/{name}/README")]
        for arguments, free in ((("--delete",), 10 ** 12 - 1), (("--delete", "--min-idle-hours", "0"), disk.GIB),
                                (("--only", "farm-copies", "--delete"), disk.GIB)):
            with self.subTest(arguments=arguments), patch.object(farm_copies, "items") as listed:
                text = self.run_disk(*arguments, free=free)
                self.assertNotRegex(text, rf"(removed|skipped).*{self.farm}")
                # Nor does it spend a waiting lane's time measuring them.
                listed.assert_not_called()
        self.assertFalse(self.scratch.exists())  # The positive control: --delete did remove a candidate.
        # Given the items themselves, it still removes none.
        items = farm_copies.items(self.host())
        for goal in (None, 10 ** 15):
            self.assertEqual(disk.delete(items, lambda category: items, self.ledger, out=lambda line: None,
                                         free=lambda: disk.GIB, goal=goal), 0)
        for path in paths: self.assertTrue(path.exists(), path)


if __name__ == "__main__":
    unittest.main()
