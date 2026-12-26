"""A lane's executed-test count, held against the count of its last passing whole run on main, so that a gate
that silently lost a bundle, a module or a file's tests fails without a floor typed by hand.

Every judged whole run of a lane is kept by commit in the repository's Git directory (remote.keep_here, and
remote.execute for a run on another Mac), and its lane's receipt records `tests`, the counts its log reports. A whole
run is held against the newest such run that passed at a commit of main below it on the same Mac: a Mac whose tests
skip apart from another's has its own count. A Mac with no such run is held against the newest that passed on any
Mac, by the tests each selected, executed and skipped together, so that a test that skips on one Mac and runs on the
other is no fall: on 2026-11-19 a gate on a Mac with no count of its own passed a batch that deleted 15 tests
(vocaro/queuekeeper#300). It fails when it executed fewer, unless a commit after that run says `Tests-Removed: LANE`,
or `*` for every lane. Additions need nothing. A run with arguments selects part of the lane and is compared with no
whole run.

A Mac's own run can predate commits main has taken since, which removed tests (vocaro/queuekeeper#446: nine iOS test
functions, 18 tests, were removed on main with no trailer, and the next unrelated entry on a Mac whose last pass
preceded them ran 18 fewer). Such a fall is not held against an entry when a later whole run passed on main, at a
commit at or below the run's base, on another Mac that selected as many tests as the baseline did (its own newest
pass at or below the baseline has the same executed plus skipped), and this run reaches the tests that run selected,
executed and skipped together, less those this run skipped: the lane's count was lower on main itself at that
commit. Nothing else explains a fall away: without such a run the failure names the commits main took since the
baseline, in the words the queue reads (MAIN_MOVED) to hold with no entry blamed when the sources show main removed
tests and no entry did.

A run whose parts, such as devices, select tests of their own (lane_record's countedApart, as qk apple simulator-tests
--device-test-arg asks) records each part's counts too, under `parts`, and each is held the same way to the same
baseline's count of that part, so that a test lost on one device is not hidden by one gained on another
(vocaro/queuekeeper#663). A baseline that recorded no parts holds the total alone.

A pass whose count the owner has shown to be inflated, such as a run that executed a whole bundle its lane's selection
leaves out (vocaro/queuekeeper#504), is retired by an audit record (retirement_plan, `qk test-count retire`): it is no
baseline, nor evidence for one, and the history lookup passes over it to the run below. The kept run is not changed.

A lane that runs other lanes, such as a gate that runs a group, counts their tests in its own total, and each of
them is held to its own history. A fall of such a lane's total needs no trailer of its own when the lanes within it
explain it: each fall of theirs that a trailer declares is told to the check of the lane around them (declared), and
the total passes when it fell by no more than those falls together. On 2026-12-26 a gate whose three lanes each ran
10 fewer tests, each with its trailer, failed with every test passing for want of a fourth trailer naming the gate.
A fall larger than the declared ones still fails, and says how much of it they leave unexplained.

Between 2026-10-01 and 2026-11-18 the projects committed about 100 edits to their lanes' minimumTests, 30 of them
ExampleProject's, the number following the tests rather than guarding them.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import lane_record

# The trailer by which a commit says its lane's count falls on purpose: `Tests-Removed: gate` or `Tests-Removed: *`.
TRAILER = "Tests-Removed"
EVERY_LANE = "*"
# How many commits of main below a run are searched for its last passing run, newest first.
DEPTH = 200
# How many commits of main a failure names that took tests since a baseline, and the words the merge queue reads it by.
MENTIONED = 5
MAIN_MOVED = "main took"
# The branch a run's history is read on, as the merge queue lands it: origin's first, else the local one.
MAINS = ("refs/remotes/origin/main", "refs/heads/main")
# A nested group on another Mac sends its verdict back through the outer lane's results.
# The folder, in a run's results, where each lane that ran within it leaves the falls of its count that a trailer
# declares (declare_up), for the check of that run's own total (declared_in).
DECLARED_FOLDER = "declared-count-falls"
GROUP_RECEIPT_PREFIX = ".queuekeeper-group-"
LANE_RECEIPT_PREFIX = ".queuekeeper-lane-"


def counts(log_counts):
    """A receipt's `tests` for a log's (ran, skipped), as lane_results.counted reads them: the tests executed, which
    leave out the skipped, and those skipped; or None when the log reports no count."""
    if log_counts is None: return None
    ran, skipped = log_counts
    return {"executed": ran - skipped, "skipped": skipped}


def by_part(apart):
    """{part: its counts} for lane_record.Measured.apart."""
    return {part: counts(found) for part, found in apart.items()}


def measured(found):
    """A receipt's `tests` for a run's log and records read together (lane_record.Measured), with the counts of the
    parts that are counted apart under `parts`, when there are any."""
    tests, parts = counts(found.counted), by_part(found.apart)
    return {**tests, "parts": parts} if tests is not None and parts else tests


def lane_receipt(kept):
    """The lane's own receipt within a run kept by commit: under result.receipt, for one kept here and one from another
    Mac alike."""
    result = kept.get("result") if isinstance(kept, dict) else None
    inner = result.get("receipt") if isinstance(result, dict) else None
    return inner if isinstance(inner, dict) else {}


def passing(kept, commit, lane, here):
    """Whether a run kept by commit is a pass of the whole lane at exactly commit: run with no arguments, not on a
    snapshot or a snapshot of the toolkit, nor a group's serial reference, and, for a run on this Mac (ranOn here),
    judged passed, which a zero exit that ran too few tests is not."""
    if not isinstance(kept, dict): return False
    result = kept.get("result") if isinstance(kept.get("result"), dict) else {}
    whole = kept.get("commit") == commit and kept.get("lane") == lane and not kept.get("arguments") \
        and not kept.get("snapshot") and not kept.get("toolkitSnapshot") and not kept.get("serial")
    judged = kept.get("ranOn") != here or result.get("outcome") == "passed"
    environment = lane_receipt(kept).get('isolation')
    if environment and not (isinstance(environment, dict) and environment.get('state') == 'released' and environment.get('cleanup') == 'confirmed'
                            and environment.get('outcome') == 'passed' and environment.get('actual') == environment.get('requested')):
        return False
    return whole and judged and result.get("exitStatus") == 0 and not result.get("stopped")


def git(root, *arguments):
    """git's output in root, or None when it fails: a run with no history to read is held against none."""
    try:
        done = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def below(root, commit):
    """The commits of main at or below commit, newest first along main's first parents: those of a branch not yet
    landed are left out, since a run there passed no merge queue's check of its count."""
    for main in MAINS:
        base = git(root, "merge-base", commit, main)
        if base: return (git(root, "rev-list", "--first-parent", f"--max-count={DEPTH}", base) or "").split()
    return []


class Baseline:
    """A passing whole run a run is held to: its commit, the tests it executed and skipped, the Mac it ran on and the
    file that keeps it. own says it ran on the Mac of the run held to it."""
    def __init__(self, commit, executed, skipped, mac, path, own=True, correction=None, parts=None):
        self.commit, self.executed, self.skipped, self.mac, self.path, self.own = \
            commit, executed, skipped, mac, path, own
        self.correction, self.parts = correction, parts or {}

    def of(self, part):
        """This baseline as it counts one of its parts, or the whole lane for None."""
        if part is None: return self
        executed, skipped = pair(self.parts, part)
        return Baseline(self.commit, executed, skipped, self.mac, self.path, self.own, self.correction)


def count(value):
    """value when it is a count of tests, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def part_tests(tests):
    """{part: {"executed", "skipped"}} of a receipt's `tests` whose parts are counted apart, leaving out a part with no
    whole pair of counts."""
    parts = tests.get("parts") if isinstance(tests, dict) else None
    return {part: {"executed": found["executed"], "skipped": found["skipped"]}
            for part, found in (parts.items() if isinstance(parts, dict) else ())
            if isinstance(found, dict) and None not in (count(found.get("executed")), count(found.get("skipped")))}


def pair(parts, part):
    """(executed, skipped) of part among part_tests, or (None, None) when it has none there."""
    found = parts.get(part, {})
    return found.get("executed"), found.get("skipped")


def selected(tests, part):
    """(executed, skipped) a receipt's `tests` counts for part, or for the whole lane for None, each None if absent."""
    return pair(part_tests(tests), part) if part is not None else \
        (count(tests.get("executed")), count(tests.get("skipped")))


def member_tests(member):
    """Read a member's tests in the same shape as a standalone lane's counts."""
    return {"executed": member.get("executedTests"), "skipped": member.get("skippedTests"),
            **({"parts": member["testsByPart"]} if member.get("testsByPart") else {})}


def correction_path(store, group, lane, original):
    """A correction belongs to one member of the exact kept group receipt."""
    key = hashlib.sha256(group.encode() + b"\0" + lane.encode() + b"\0" + original).hexdigest()
    return Path(store) / "count-corrections" / f"{key}.json"


def corrected(store, group, lane, original, mac, tests):
    """(the member's tests as an audit record corrects them, its path), or (tests, None) when none does."""
    path = correction_path(store, group, lane, original)
    try:
        record = json.loads(path.read_bytes())
        replacement = record["after"]
        if record["schemaVersion"] == 1 and record["mac"] == mac and record["before"] == tests \
                and same_selection(tests, replacement):
            return replacement, path
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return tests, None


def same_selection(before, after):
    """An execution-count correction accounts for the difference entirely through skips."""
    old, old_skips, new, new_skips = (count(tests.get(key)) for tests in (before, after)
                                    for key in ("executed", "skipped"))
    return None not in (old, old_skips, new, new_skips) and old_skips >= 0 \
        and 0 < new < old and old + old_skips == new + new_skips


def published_main(root, revision):
    """origin/main's commit, once revision is a full commit of the repository at root in its recent first-parent
    history; else ValueError saying which it is not. A revision of another repository is named as one: a bare qk
    started in one project's checkout works on that project, not the one that kept the run."""
    published = git(root, "rev-parse", "--verify", MAINS[0])
    if not published:
        raise ValueError(f"{root} has no origin/main to read the baseline's history on")
    found = git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    if not found:
        raise ValueError(f"{revision} is not a commit of the repository at {root}: run qk test-count in the checkout "
                         f"of the project that kept the run, or name it with qk --project PATH")
    if found != revision:
        raise ValueError(f"give the baseline as its full revision, {found}")
    if revision not in below(root, published):
        raise ValueError(f"{revision} is not in the recent first-parent history of origin/main in {root}: fetch "
                         f"origin, or check that the revision landed on main")
    return published


def correction_plan(root, store, group, lane, revision, mac, here, reason, member_command, clean):
    """Validate both kept runs against published main and the member's command at the recorded revision."""
    reason = reason.strip()
    if not reason or not mac.strip():
        raise ValueError("name the execution Mac and give the reviewed reason for the correction")
    if any(not name or Path(name).name != name or name in {".", ".."} for name in (group, lane)):
        raise ValueError("the group and member must be lane names")
    published = published_main(root, revision)
    members, command = member_command(revision, group, lane)
    found = baseline(root, store, lane, mac, published, here, group=group)
    if found is None or not found.own or found.commit != revision:
        raise ValueError(f"{revision} is not the current {group}/{lane} baseline on {mac}")

    original = found.path.read_bytes()
    historical = json.loads(original)
    group_receipt = lane_receipt(historical)
    source_path = Path(store) / revision / f"{lane}.json"
    try:
        source = source_path.read_bytes()
    except FileNotFoundError as error:
        raise ValueError(f"no kept standalone evidence at {source_path}") from error
    evidence = json.loads(source)
    standalone = lane_receipt(evidence)
    for kept, inner, name in ((historical, group_receipt, group), (evidence, standalone, lane)):
        if not passing(kept, revision, name, here) or kept.get("arguments") != [] \
                or kept.get("expect") is not None or kept.get("mac") != mac or inner.get("mac") != mac \
                or kept["result"].get("stage", "work") != "work" or inner.get("outcome") != "passed" \
                or inner.get("exitStatus") != 0 or (inner.get("project") or {}).get("revision") != revision \
                or any((inner.get(key) or {}).get("workingChangesSHA256") != clean for key in ("project", "toolkit")):
            raise ValueError(f"{name} must be a clean, passing whole run on {mac} at {revision}")
    if historical.get("macId") and evidence.get("macId") and historical["macId"] != evidence["macId"]:
        raise ValueError("the receipts report different execution Mac identities")
    member = group_receipt.get("lanes", {}).get(lane, {})
    if group_receipt.get("parallel") != members or group_receipt.get("notSelected") \
            or member.get("status") != 0 or member.get("outcome") != "passed":
        raise ValueError("the historical receipt must record a pass of the configured whole group and member")
    if standalone.get("arguments") != [] or standalone.get("command") != command:
        raise ValueError("the standalone receipt command must match the configured whole group member")
    before, after = member_tests(member), standalone.get("tests") or {}
    if not isinstance(after, dict) or not same_selection(before, after):
        raise ValueError("the evidence must execute fewer tests and select the same total, accounting for the difference in skips")
    path = correction_path(store, group, lane, original)
    return path, {
        "schemaVersion": 1, "recordedAt": datetime.now(timezone.utc).isoformat(), "reason": reason,
        "publishedMain": published, "revision": revision, "group": group, "member": lane, "mac": mac,
        "command": command, "before": before, "after": after,
        "baseline": {"path": str(found.path), "sha256": hashlib.sha256(original).hexdigest(), "receipt": historical},
        "evidence": {"path": str(source_path), "sha256": hashlib.sha256(source).hexdigest(), "receipt": evidence},
    }


def record_correction(path, record):
    """Publish the complete audit record atomically and refuse to replace an earlier review."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent) as staged:
        json.dump(record, staged, indent=2)
        staged.write("\n")
        staged.flush()
        try:
            os.link(staged.name, path)
        except FileExistsError as error:
            raise ValueError(f"a correction already exists at {path}") from error


def retirement_path(store, lane, original, group=None):
    """A retirement belongs to one lane, or one member of a group, of the exact kept receipt."""
    key = hashlib.sha256((group or "").encode() + b"\0" + lane.encode() + b"\0" + original).hexdigest()
    return Path(store) / "count-retirements" / f"{key}.json"


def retired(store, lane, original, mac, group=None):
    """The audit record that retires this kept run of the lane on the Mac named mac as a count baseline, or None."""
    path = retirement_path(store, lane, original, group)
    try:
        record = json.loads(path.read_bytes())
        if record["schemaVersion"] == 1 and record["lane"] == lane and record.get("group") == group \
                and record["mac"] == mac:
            return path
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def retirement_plan(root, store, lane, revision, mac, here, reason, group=None):
    """Validate that revision's kept run is the lane's current baseline on the Mac named mac in published main's
    history, and return (path, record) for the audit record that retires it, with the baseline that would follow."""
    reason = reason.strip()
    if not reason or not mac.strip():
        raise ValueError("name the execution Mac and give the reviewed reason for retiring the baseline")
    if any(not name or Path(name).name != name or name in {".", ".."} for name in (lane, group or lane)):
        raise ValueError("the lane and group must be lane names")
    published = published_main(root, revision)
    found = baseline(root, store, lane, mac, published, here, group=group)
    named_lane = f"{group}/{lane}" if group else lane
    if found is None or not found.own or found.commit != revision:
        raise ValueError(f"{revision} is not the current {named_lane} baseline on {mac}")
    original = found.path.read_bytes()
    path = retirement_path(store, lane, original, group)
    if path.exists():
        raise ValueError(f"a retirement already exists at {path}")
    following = baseline(root, store, lane, mac, published, here, group=group, passing_over={found.path})
    return path, {
        "schemaVersion": 1, "recordedAt": datetime.now(timezone.utc).isoformat(), "reason": reason,
        "publishedMain": published, "revision": revision, "lane": lane, "group": group, "mac": mac,
        "tests": {"executed": found.executed, "skipped": found.skipped},
        "following": None if following is None else {
            "revision": following.commit, "mac": following.mac, "own": following.own,
            "executed": following.executed, "skipped": following.skipped, "path": str(following.path)},
        "baseline": {"path": str(found.path), "sha256": hashlib.sha256(original).hexdigest(),
                     "receipt": json.loads(original)},
    }


def record_retirement(path, record):
    """Publish the audit record that retires a baseline, refusing to replace an earlier one."""
    try:
        record_correction(path, record)
    except ValueError as error:
        raise ValueError(f"a retirement already exists at {path}") from error


def read_count_receipt(path, store, older, lane, here, group=None, passing_over=()):
    """(path, the bytes kept, the lane's receipt, the tests it counted) of the pass of the whole lane kept at commit
    older, as baseline reads it; or None when none is kept, it did not pass, it recorded no executed count, or an audit
    record retired it (retired), as passing_over's paths are passed over. A group member reads the named member of
    the group's kept receipt (group), with the same eligibility rules."""
    recorded_lane = group or lane
    try:
        original = path.read_bytes()
        kept = json.loads(original)
    except (OSError, ValueError):
        return None
    if not passing(kept, older, recorded_lane, here) or path in passing_over: return None
    inner = lane_receipt(kept)
    if retired(store, lane, original, inner.get("mac"), group) is not None: return None
    tests = inner.get("tests") if isinstance(inner.get("tests"), dict) else {}
    if group is not None:
        members = inner.get("lanes")
        member = members.get(lane) if isinstance(members, dict) else None
        if inner.get("notSelected") or not isinstance(member, dict) or member.get("outcome") != "passed" \
                or member.get("status") != 0:
            return None
        tests = member_tests(member)
    if count(tests.get("executed")) is None: return None
    return path, original, inner, tests



def environment_counts(directory, lane):
    return Path(directory) / 'isolated-counts' / lane


def write_count_receipt(path, value):
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally: temporary.unlink(missing_ok=True)


def retain_environment_counts(directory, lane, receipt):
    """Under the ordinary receipt writer's lock, retain one latest receipt per physical environment.

    Native history keeps its existing latest-run behavior, even if an isolated run later replaces
    the ordinary receipt. No guest paths or per-attempt identities are used as history keys.
    """
    inner = lane_receipt(receipt)
    if not inner.get('isolation'): return
    folder = environment_counts(directory, lane)
    folder.mkdir(parents=True, exist_ok=True)
    previous = Path(directory) / f'{lane}.json'
    try:
        original = previous.read_bytes()
        existing = json.loads(original)
    except (OSError, ValueError): existing = None
    if existing and not lane_receipt(existing).get('isolation'):
        write_count_receipt(folder / 'native.json', original)
    key = hashlib.sha256(json.dumps(execution_key(inner)).encode()).hexdigest()
    write_count_receipt(folder / f'{key}.json', (json.dumps(receipt, indent=2) + '\n').encode())


def primary_count_path(store, older, lane):
    path = Path(store) / older / f'{lane}.json'
    return path if path.exists() else path.parent / 'reused' / path.name


def native_count_path(store, older, lane):
    path = primary_count_path(store, older, lane)
    try: isolated = lane_receipt(json.loads(path.read_text())).get('isolation')
    except (OSError, ValueError): isolated = False
    return environment_counts(Path(store) / older, lane) / 'native.json' if isolated else path


def read_run(store, older, lane, here, group=None, passing_over=()):
    path = native_count_path(store, older, group or lane)
    return read_count_receipt(path, store, older, lane, here, group, passing_over)


def matching_runs(store, older, lane, here, group, passing_over, environment):
    if environment is None or group:
        run = read_run(store, older, lane, here, group, passing_over)
        return [run] if run else []
    folder = environment_counts(Path(store) / older, lane)
    try: paths = sorted(folder.glob('*.json'), key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError: paths = []
    paths = [path for path in paths if path.name != 'native.json']
    # Also read a receipt kept by a sender that predates separate environment count records.
    paths.extend([primary_count_path(store, older, lane), native_count_path(store, older, lane)])
    found, seen = [], set()
    for path in dict.fromkeys(paths):
        run = read_count_receipt(path, store, older, lane, here, group, passing_over)
        if run is None: continue
        key = execution_key(run[2])
        if key in seen: continue
        seen.add(key)
        if compatible_history(run[2], environment): found.append(run)
    return found


def execution_key(receipt):
    environment = receipt.get('isolation')
    if not environment: return receipt.get('mac')
    return tuple(environment.get(key) for key in ('parentId', 'provider', 'profile', 'profileRevision'))


def compatible_history(receipt, environment):
    prior = receipt.get('isolation')
    if environment is None: return prior is None
    # A native baseline can establish a selected count on a new environment, but never its own executed count.
    return prior is None or all(prior.get(key) == environment.get(key) for key in ('provider', 'profile'))


def baseline(root, store, lane, mac, commit, here, group=None, passing_over=(), environment=None):
    """The newest passing whole run of the lane at a commit of main at or below commit, on the Mac named mac, that
    recorded its count, as a Baseline; else the newest on any Mac that recorded both its executed and its skipped
    count, as a Baseline that is not its own; or None. A kept run written before counts were recorded is passed
    over. A group member reads the named member of the group's kept receipt, with the same eligibility rules."""
    if not mac or not commit: return None
    other = None
    for older in below(root, commit):
        for path, original, inner, tests in matching_runs(store, older, lane, here, group, passing_over, environment):
            executed, skipped = count(tests.get("executed")), count(tests.get("skipped"))
            if execution_key(inner) == (execution_key({"isolation": environment}) if environment else mac):
                correction = None
                if group is not None: tests, correction = corrected(store, group, lane, original, mac, tests)
                return Baseline(older, count(tests.get("executed")), count(tests.get("skipped")), mac, path,
                                correction=correction, parts=part_tests(tests))
            if other is None and skipped is not None:
                other = Baseline(older, executed, skipped, inner.get("mac") or "another Mac", path, own=False,
                                 parts=part_tests(tests))
    return other


def main_since(root, found, commit):
    """The commits of main after the run found keeps, up to the base of commit, newest first, or [] when found is not
    among main's recent history below commit."""
    history = below(root, commit)
    return history[:history.index(found.commit)] if found.commit in history else []


def selects_alike(root, store, lane, found, mac, commit, here, group=None, part=None):
    """Whether the Mac named mac has a passing whole run at or below the baseline found, newest first, that recorded its
    skipped count and whose executed plus skipped equals the baseline's, so that it selects the tests the baseline's
    Mac does. Without that pair a Mac that selects fewer, such as one simulator or no bundle, would excuse a Mac that
    lost tests. With part, found is the baseline's count of that part, and so are the counts compared."""
    if found.skipped is None: return False
    history = below(root, commit)
    for older in history[history.index(found.commit):] if found.commit in history else []:
        run = read_run(store, older, lane, here, group)
        if run is None or run[2].get("isolation") or run[2].get("mac") != mac: continue
        executed, skipped = selected(run[3], part)
        return skipped is not None and executed + skipped == found.executed + found.skipped
    return False


def later_pass(root, since, store, lane, found, mac, commit, here, group=None, part=None):
    """The newest passing whole run of the lane at one of the commits of main in since (main_since), on another Mac
    than mac, that recorded its executed and skipped counts and that selects the tests the baseline found does
    (selects_alike), as a Baseline that is not its own; or None. It is the evidence that main's count fell since the
    baseline: a run that passed at that commit. With part, both are the counts of that part."""
    alike = {}
    for newer in since:
        run = read_run(store, newer, lane, here, group)
        if run is None: continue
        path, _, inner, tests = run
        executed, skipped = selected(tests, part)
        other = inner.get("mac") or "another Mac"
        if inner.get("isolation") or other == mac or skipped is None: continue
        if other not in alike: alike[other] = selects_alike(root, store, lane, found, other, commit, here, group, part)
        if alike[other]: return Baseline(newer, executed, skipped, other, path, own=False)
    return None


def named(root, commits):
    """The newest few of commits as short ids with their subjects."""
    shown = []
    for each in commits[:MENTIONED]:
        subject = git(root, "log", "-1", "--format=%s", each) or ""
        shown.append(f"{each[:12]} {subject}".strip())
    more = f" and {len(commits) - MENTIONED} more" if len(commits) > MENTIONED else ""
    return ", ".join(shown) + more


def acknowledged(root, since, commit, lane):
    """Whether a commit after since, up to commit, says `Tests-Removed:` the lane, or every lane."""
    said = git(root, "log", f"--format=%(trailers:key={TRAILER},valueonly,separator=%x2C)", f"{since}..{commit}")
    named = {name.strip() for line in (said or "").splitlines() for name in line.split(",")}
    return lane in named or EVERY_LANE in named


def misplaced(root, since, commit, lane):
    """The short ids of commits after since, up to commit, whose message has a `Tests-Removed:` line naming the lane, or
    every lane, that Git does not read as a trailer, because it is not in the message's final paragraph of trailers."""
    out = git(root, "log", f"--format=%h%x1f%(trailers:key={TRAILER},valueonly,separator=%x2C)%x1f%B%x1e",
              f"{since}..{commit}")
    line = re.compile(rf"^[ \t]*{TRAILER}[ \t]*:(.*)$", re.IGNORECASE | re.MULTILINE)
    found = []
    for record in (out or "").split("\x1e"):
        parts = record.strip("\n").split("\x1f", 2)
        if len(parts) != 3: continue
        short, trailers, message = parts
        read = {name.strip() for name in trailers.replace("\n", ",").split(",")}
        written = {name.strip() for said in line.findall(message) for name in said.split(",")}
        if {lane, EVERY_LANE} & (written - read): found.append(short)
    return found


def fall(lane, part, fewer, since):
    """A fall of a lane's count that a trailer declares: of the whole lane, or of part, by fewer tests, measured from
    the passing run at the commit since."""
    return {"lane": lane, "part": part, "fewer": fewer, "since": since}


def declare_up(lane, falls, environment=None):
    """Leave the declared falls of a lane that ran within another run in that run's results, which RESULTS_VARIABLE
    names in environment (os.environ), where the check of its total reads them (declared_in). Nothing is written
    outside such a run, or with no fall to tell."""
    outer = (os.environ if environment is None else environment).get(lane_record.RESULTS_VARIABLE)
    if not outer or not falls: return
    try:
        folder = Path(outer) / DECLARED_FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{lane}.json").write_text(json.dumps(falls) + "\n")
    except OSError as error:
        print(f"queuekeeper: {lane}'s declared fall could not be written into {outer}, so the lane around it wants "
              f"a {TRAILER} trailer of its own: {error}", file=sys.stderr, flush=True)


def declared_in(results):
    """The declared falls the lanes that ran within a run left in its results folder (declare_up), leaving out
    whatever is not one."""
    found = []
    try: paths = sorted((Path(results) / DECLARED_FOLDER).glob("*.json")) if results is not None else []
    except OSError: paths = []
    for path in paths:
        try: said = json.loads(path.read_text())
        except (OSError, ValueError): continue
        found += [each for each in (said if isinstance(said, list) else ())
                  if isinstance(each, dict) and isinstance(each.get("lane"), str) and isinstance(each.get("since"), str)
                  and (each.get("part") is None or isinstance(each["part"], str)) and (count(each.get("fewer")) or 0) > 0]
    return found


def explaining(lane, found, since, part, declared):
    """{lane: tests fewer} of the declared falls that explain a fall of lane's count below the baseline found: those of
    other lanes, of the same part, measured from a run at the baseline's commit or one of since, the commits of main
    after it (main_since), so that the trailer that declares each is in a commit after the baseline too. A fall
    measured from an older run may predate the baseline, which then counted it already."""
    spans = {found.commit, *since}
    told = {}
    for each in declared or ():
        if each["lane"] != lane and each["part"] == part and each["since"] in spans:
            told[each["lane"]] = told.get(each["lane"], 0) + each["fewer"]
    return told


def dropped(root, store, lane, receipt, here, say=None, group=None, declared=(), falls=None):
    """Why a whole run of the lane whose own receipt is receipt failed, having executed fewer tests than its last
    passing whole run on main on the same Mac, or None when it did not, or no run on main recorded a count. A Mac with
    no such run is held to the newest on any Mac: the tests that run selected, executed and skipped together, less
    those this run skipped, are the tests it should have executed. A run whose log reports no count at all is held as
    one that executed none. say, if given, is told of a fall a commit's trailer acknowledged. A run that counts parts
    apart is also held, part by part, to those the same baseline counted: one it no longer has executed none there.
    declared holds the falls (fall) that trailers declare for the lanes that ran within this run, which explain a fall
    of its total no larger than theirs together, part by part alike. falls, a list, is given each fall of this lane
    that a trailer declares, its own or those of the lanes within it, to tell the check of a lane around this one."""
    tests = receipt.get("tests") if isinstance(receipt.get("tests"), dict) else {}
    commit = (receipt.get("project") or {}).get("revision")
    environment = receipt.get("isolation")
    found = baseline(root, store, lane, receipt.get("mac"), commit, here, group=group, environment=environment)
    if found is None: return None
    why = fallen(root, store, lane, receipt, tests, here, found, say, group, declared=declared, falls=falls)
    if why is not None or not part_tests(tests): return why
    return " Also, ".join(filter(None, (
        fallen(root, store, lane, receipt, tests, here, found.of(part), say, group, part, declared, falls)
        for part in found.parts))) or None


def fallen(root, store, lane, receipt, tests, here, found, say, group, part=None, declared=(), falls=None):
    """dropped's reason for one count: the whole lane's, or that of part, one of those counted apart, for which found is
    the baseline's count of it."""
    executed, skipped = (value or 0 for value in selected(tests, part))
    commit = (receipt.get("project") or {}).get("revision")
    environment = receipt.get("isolation")
    what = lane if part is None else f"{lane} on {part}"
    # Another Mac's tests may skip apart from this one's: what it selected is what this Mac should select.
    expected = found.executed if found.own else max(found.executed + found.skipped - skipped, 0)
    if executed >= expected: return None
    fewer = expected - executed
    words = (f"{what} executed {executed} tests, {fewer} fewer than the {expected} its last passing whole run on "
             + (f"{found.mac} executed at {found.commit[:12]} ({found.path})" if found.own else
                f"main on any Mac selected, less the {skipped} this run skipped: {receipt.get('mac')} has no passing "
                f"whole run on main with a count, so it is held to {found.mac}'s at {found.commit[:12]}, which "
                f"executed {found.executed} and skipped {found.skipped} ({found.path})"))
    if found.correction is not None:
        words += f", as corrected in {found.correction}"
    since = main_since(root, found, commit)
    later = None if environment else later_pass(root, since, store, lane, found, receipt.get("mac"), commit, here,
                                             group=group, part=part)
    if later is not None and executed >= max(later.executed + later.skipped - skipped, 0):
        # Main itself selected no more than this run does at a commit after the baseline, on a Mac that passed there.
        if say:
            say(f"{words}, which main's own count explains: {later.mac}'s whole run passed at {later.commit[:12]} "
                f"({later.path}), executing {later.executed} and skipping {later.skipped}, after {named(root, since)}")
        return None
    if acknowledged(root, found.commit, commit, lane):
        if say: say(f"{words}, which a commit since says with {TRAILER}: {lane}")
        if falls is not None: falls.append(fall(lane, part, fewer, found.commit))
        return None
    told = explaining(lane, found, since, part, declared)
    within = ", ".join(f"{name} ({lost} fewer)" for name, lost in told.items())
    if told and fewer <= sum(told.values()):
        # Every lane within this one is held to its own count, so one that fell with no trailer has failed by itself.
        if say: say(f"{words}, which the lanes within it explain, each with a commit since that says {TRAILER}: {within}")
        if falls is not None: falls.append(fall(lane, part, fewer, found.commit))
        return None
    partly = (f". The lanes within it explain {sum(told.values())} of these, each with a commit since that says "
              f"{TRAILER}: {within}, which leaves {fewer - sum(told.values())} unexplained") if told else ""
    wrong = misplaced(root, found.commit, commit, lane)
    hint = (f". {', '.join(wrong)} {'has' if len(wrong) == 1 else 'have'} a {TRAILER} line that is not in the final "
            f"paragraph of its message, where Git reads trailers, so it does not count: move it beside the other "
            f"trailers, such as Co-Authored-By, with no blank line between them") if wrong else ""
    moved = (f". Since that run {MAIN_MOVED} {len(since)} commit{'' if len(since) == 1 else 's'} ({named(root, since)}), "
             f"none of which says {TRAILER}: {lane}") if since else ""
    return (f"{words}{partly}{moved}. If tests were removed on purpose, add the trailer `{TRAILER}: {lane}` to a commit after "
            f"{found.commit[:12]}; otherwise find what stopped running, such as a bundle, module or file the lane no "
            f"longer selects or whose tests now skip{hint}")
