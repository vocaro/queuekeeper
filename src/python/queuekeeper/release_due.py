"""The warning that keeps each release lane from falling far behind main, which a landing prints after its result and
`qk doctor` gives (budgets.landing_warnings). A lane in release.lanes is due when, since its own last pass on main:

- main holds more commits that change code the lane could see than its commit limit (limit);
- or the pass is older than its day limit;
- or a commit changed a path that can alter everything a lane checks (due_at_once);
- or there is no such pass at all.

A project can turn off a limit, a lane's check or the whole check with false (limit, checked_lanes).

Each lane counts from its own pass, so a lane that never ran resets no other. A pass is of the whole lane at exactly a
commit of main, with no changes in the checkout: one kept by commit in the common Git directory, from any Mac
(remote.passed), or the last run of the lane that a worktree's own receipt records."""
import json
import re
import subprocess
import time
from pathlib import Path

from . import config as configuration, git_state, plugins

# The limits a project's release settings replace, for every lane or for one (limit). A bisect over N commits takes
# about log2(N) runs of the lane, 6 at 50. Days catch drift that no commit shows, such as a new toolchain or macOS.
DEFAULTS = {"maxCommits": 50, "maxDays": 14}
COMMIT = re.compile(r"[0-9a-f]{40}")


def limit(config, lane, key):
    """(value, name) of the lane's limit key, maxCommits or maxDays, and the setting it came from: the lane's own
    release.limits.LANE.KEY, else release.KEY for every lane, else the default. Each key falls back alone, so a lane
    that sets only maxDays keeps the shared or default maxCommits. A value of false is no limit."""
    release = config.get("release") or {}
    own = ((release.get("limits") or {}).get(lane) or {}).get(key)
    if own is not None: return own, f"release.limits.{lane}.{key}"
    shared = release.get(key)
    return (DEFAULTS[key] if shared is None else shared), f"release.{key}"


def checked_lanes(config):
    """The lanes in release.lanes that can be due: none where release.limits is false, and not one whose own entry there
    is. A name that is no lane is qk doctor's warning, not this one's."""
    release = config.get("release") or {}
    limits = release.get("limits", {})
    if limits is False: return []
    return [lane for lane in release.get("lanes", []) if lane in config.get("lanes", {}) and limits.get(lane) is not False]


def common_directory(root):
    """The repository's common Git directory, which the check runs Git in: it stays when a worktree goes, root too, as
    when a landing ends after its own worktree was removed. A root gone already names no repository, so the check
    cannot be made from it."""
    from . import remote
    try: return remote.common_directory(root)
    except RuntimeError:
        if Path(root).is_dir(): raise
        raise RuntimeError(f"{root}, the checkout the check was to start from, is gone; `qk doctor` in another "
                           "checkout of the repository makes it") from None


def checkouts(common):
    """The worktrees of the repository that are there, each with its own lane receipts in .build/queuekeeper. A listing
    that fails stops the check: without a worktree that holds a lane's only pass, the lane would look due."""
    from . import remote
    listed = git_state.parse_worktrees(remote.git(common, "worktree", "list", "--porcelain"))
    paths = [Path(entry["worktree"]) for entry in listed if "prunable" not in entry]
    return [path for path in paths if path.is_dir()]


def receipt(place, lane):
    """(path, contents) of the lane's last run in the checkout at place, or (path, None) when there is none to read, as
    in a worktree removed since it was listed."""
    path = Path(place) / ".build/queuekeeper" / lane / "source.json"
    try: found = json.loads(path.read_text())
    except (OSError, ValueError): return path, None
    return path, found if isinstance(found, dict) and isinstance(found.get("project"), dict) else None


def checkout_pass(place, lane, commit):
    """The receipt's path when the checkout's last run of the lane passed, whole, at commit with no changes; else None."""
    from . import remote
    path, found = receipt(place, lane)
    passed = found is not None and found["project"].get("revision") == commit \
        and found["project"].get("workingChangesSHA256") == remote.CLEAN \
        and not found.get("arguments") and found.get("outcome") == "passed"
    return path if passed else None


def pass_times(common, store, places, lane, commit):
    """When each pass of the whole lane at commit was written, in seconds since the epoch; empty without a pass.
    store holds the receipts kept by commit (remote.store). remote.passed starts a Git process, so it is asked only of
    a receipt that is there: one project kept 272 of the 2,259 that its 9 lanes and 251 commits could have, and asking
    for each took half a minute after every landing."""
    from . import remote
    kept = store / commit / f"{lane}.json"
    paths = [kept] if kept.is_file() and remote.passed(common, lane, commit) is not None else []
    times = []
    for path in (*paths, *filter(None, (checkout_pass(place, lane, commit) for place in places))):
        try: times.append(path.stat().st_mtime)
        except OSError: pass  # Removed since it was read.
    return times


def candidates(store, places, lanes):
    """The commits any receipt of a release lane is of: those kept by commit, and each checkout's last run."""
    found = set()
    if store.is_dir():
        found |= {path.name for path in store.iterdir() if COMMIT.fullmatch(path.name)
                  and any((path / f"{lane}.json").is_file() for lane in lanes)}
    for place in places:
        for lane in lanes:
            revision = ((receipt(place, lane)[1] or {}).get("project") or {}).get("revision")
            if isinstance(revision, str): found.add(revision)
    return found


def last_passes(common, places, lanes, order):
    """{lane: (commit, time)}: each lane's newest commit on main, by order, with a pass of the whole lane, and when its
    newest run there passed. A pass at an older commit, run lately, is as fresh as its run. A lane with none is
    missing."""
    from . import remote
    found, store = {}, remote.store(common)
    for commit in sorted((c for c in candidates(store, places, lanes) if c in order), key=order.get):
        for lane in lanes:
            if lane in found: continue
            if times := pass_times(common, store, places, lane, commit): found[lane] = commit, max(times)
        if len(found) == len(lanes): break
    return found


def test_path(path):
    """Whether path is a test's, which no release lane's product holds: under a folder named tests or Tests, or one
    ending in Tests, such as AppUITests, or a test_*.py file."""
    *folders, name = path.split("/")
    return any(folder == "tests" or folder.endswith("Tests") for folder in folders) \
        or bool(re.fullmatch(r"test_.*\.py", name))


def code_change(config, path):
    """Whether a change to path changes code a release lane could see: one that a code lane reads (config.unread), and
    no test's."""
    return not configuration.unread(config, path) and not test_path(path)


def due_at_once(config, path):
    """Whether a change to path makes every release lane due: the project's release.dueAtOnce.paths names it, whatever
    kind of file it is, or a plugin does and it is code (plugins.RELEASE_DUE_AT_ONCE, code_change). One that
    release.dueAtOnce.exclude names never does, and still counts as any other change."""
    declared = (config.get("release") or {}).get("dueAtOnce", {})
    if any(configuration.names_path(path, key) for key in declared.get("exclude", {})): return False
    if any(configuration.names_path(path, key) for key in declared.get("paths", {})): return True
    return code_change(config, path) and any(asked(path) for asked in plugins.RELEASE_DUE_AT_ONCE)


def code_commits(common, config, base, main):
    """The number of commits main landed after base that change code (code_change), and the paths among them that make
    every lane due at once, newest first. Only main's first parents count, without merges: a merge that keeps a landed
    branch's own commits in main's history adds no change of its own."""
    from . import remote
    listed = remote.git(common, "log", "--first-parent", "--no-merges", "--no-renames", "--format=%x01%H",
                        "--name-only", "-z", f"{base}..{main}")
    count, due = 0, []
    for entry in listed.split("\x01")[1:]:
        # Git writes a line feed between a commit's own line and its files.
        changed = [path for path in entry.partition("\0")[2].removeprefix("\n").split("\0") if path]
        count += any(code_change(config, path) for path in changed)
        due += [path for path in changed if path not in due and due_at_once(config, path)]
    return count, due


def due_lanes(root, config, main=git_state.UPSTREAM, now=None):
    """({lane: why it is due}, [the lanes that are not]) for the release lanes that can be due (checked_lanes), against
    main as last fetched. Both are empty without such a lane or a main to count."""
    from . import remote
    lanes = checked_lanes(config)
    if not lanes: return {}, []
    common = common_directory(root)
    if not remote.git(common, "for-each-ref", "--format=%(refname)", main): return {}, []
    order = {commit: index for index, commit in enumerate(remote.git(common, "rev-list", main).split())}
    passes = last_passes(common, checkouts(common), lanes, order)
    now = time.time() if now is None else now
    counted, due = {}, {}
    for lane in lanes:
        if lane not in passes:
            due[lane] = f"{lane} has no pass on main"
            continue
        commit, passed_at = passes[lane]
        if commit not in counted: counted[commit] = code_commits(common, config, commit, main)
        (count, changed), days = counted[commit], (now - passed_at) / 86400
        (max_commits, commits_key), (max_days, days_key) = limit(config, lane, "maxCommits"), limit(config, lane, "maxDays")
        over = []
        if max_commits is not False and count > max_commits:
            over.append(f"{count} code commits, over {commits_key}, {max_commits}")
        if max_days is not False and days > max_days: over.append(f"{days:.1f} days, over {days_key}, {max_days}")
        if changed: over.append(f"a change to {', '.join(changed)}")
        if over: due[lane] = f"{lane}, {' and '.join(over)}, since its last pass at {commit[:12]}"
    return due, [lane for lane in lanes if lane not in due]


def warnings(root, config):
    """One warning that names each release lane that is due, with the commands that run them; none when none is; or one
    line saying that the check could not be made, rather than stopping a landing or doctor."""
    try: due, rest = due_lanes(root, config)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return [f"could not check whether release lanes are due: {error}"]
    if not due: return []
    return [f"release lanes due on origin/main: {'; '.join(due.values())}. Run each on origin/main's tip, from a clean "
            f"checkout of it: {', '.join(f'`qk run {lane}`' for lane in due)}"
            + (f". Not due: {', '.join(rest)}" if rest else "")]
