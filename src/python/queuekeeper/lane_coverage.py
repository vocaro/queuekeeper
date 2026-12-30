"""Whether every test of a project has a lane: qk doctor's reading of what each lane selects (#289).

A test no lane selects goes stale unseen. This reads the tests from the source that Git tracks or would add,
without building or running anything, and each lane's selection from its command:

- qk unittest and python3 -m unittest discover select the modules their discovery reaches;
- qk docs, qk preflight and qk run (whose lane is read in its own right) select no test;
- a plugin reads its own language's tests and the commands that run them (plugins.TEST_READERS), as the Apple plugin
  does Swift's. Without the plugin those tests are not seen at all.

Any other command, a project's own script most often, cannot be read, and queuekeeper.json's testLanes.selects
states what it selects instead. So there are three answers, and could-not-tell is not a pass: a test no readable lane
selects has no lane only when every lane was read; while one could not be, that test may be in it. A test counts as
selected when any lane selects any of it, and which lanes run when is the guide's rule, not this check's.
"""
import argparse
from collections import Counter, namedtuple
import fnmatch
import os
from pathlib import Path
import posixpath
import re
import subprocess

from . import parallel, plugins
from .config import asked_labels

EVERY_TEST_HAS_A_LANE = "every-test-has-a-lane"
TESTS_WITHOUT_A_LANE = "tests-without-a-lane"
COULD_NOT_TELL = "could-not-tell"
NO_TESTS_FOUND = "no-tests-found"
# Frozen records at the top of a project, and code a project keeps but did not write, anywhere in it.
RECORDS = ("measurements/", "evidence/")
VENDORED = {"licenses", "ThirdParty", "Vendor"}
# How many names one warning spells out; qk doctor's testLanes holds the rest.
SHOWN = 10

Test = namedtuple("Test", "kind path name")
# filtered: selects by a pattern that may name single tests, so one that matches no class says nothing.
Selection = namedtuple("Selection", "selects filtered")
NOTHING = Selection(lambda test: False, False)

PYTHON_TEST = re.compile(r"^\s*(?:async\s+)?def\s+test|^\s*class\s+\w+\(.*TestCase.*\)\s*:", re.M)


class Unread(Exception):
    """A lane whose selection cannot be read, for the reason given."""


class Words(argparse.ArgumentParser):
    """A parser of a lane's words, which reports them as unread where argparse would exit."""
    def __init__(self, parents=()):
        super().__init__(add_help=False, allow_abbrev=False, parents=list(parents))

    def error(self, message):
        raise Unread(f"its arguments do not parse: {message}")


def tracked_files(root, new=False):
    """The checkout's tracked paths, and with new those of the untracked files that Git does not ignore, for a reader
    that must not pass over a test just written (vocaro/queuekeeper#737): none in a directory that is no repository,
    which tracks nothing, as qk doctor's other checks of a project's history take it. Any other failure of git is the
    caller's, as nothing was learned."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z",
                             *(["--cached", "--others", "--exclude-standard"] if new else [])],
                            capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    if listed.returncode:
        message = listed.stderr.decode(errors="replace").strip()
        if "not a git repository" in message: return []
        raise OSError(message or "git ls-files failed")
    return [os.fsdecode(path) for path in listed.stdout.split(b"\0") if path]


def under(path, directory):
    directory = posixpath.normpath(directory)
    return directory == "." or path.startswith(f"{directory}/")


def listed(path, keys):
    """Whether one of keys, a directory if it ends in / and otherwise a file, holds path."""
    return any(path.startswith(key) if key.endswith("/") else path == key for key in keys)


def is_record(path):
    return path.startswith(RECORDS) or bool(VENDORED & set(path.split("/")[:-1]))


def discover(root, tracked, skip):
    """The project's tests, how many were left out as records, and the files that could not be read."""
    sources, tests, unreadable, skipped = {}, set(), [], set()
    for path in tracked:
        name = posixpath.basename(path)
        python = name.endswith(".py") and (fnmatch.fnmatchcase(name, "test*.py") or name.endswith("_test.py"))
        reader = None if python else next((one for one in plugins.TEST_READERS if one.source(path)), None)
        if not python and reader is None: continue
        try: text = (root / path).read_text(errors="replace")
        except OSError as error:
            unreadable.append(f"{path}: {error.strerror or error}")
            continue
        if python and not PYTHON_TEST.search(text): continue
        if is_record(path) or listed(path, skip):
            if python or reader.holds(text): skipped.add(path)
            continue
        if python: tests.add(Test("python", path, posixpath.splitext(path)[0].replace("/", ".")))
        else: sources.setdefault(reader, {})[path] = text
    for reader, held in sources.items(): tests |= reader.tests(held)
    return sorted(tests), len(skipped), unreadable


def plugin_selection(root, words):
    """The selection of the first plugin that reads the command words, or None (plugins.TEST_READERS)."""
    return next((found for reader in plugins.TEST_READERS if (found := reader.selection(root, words)) is not None), None)


def unittest_discovery(root, words, discover_form):
    """The modules qk unittest or python3 -m unittest discover reaches."""
    # qk unittest's own options, each read by its role: the suite's and the names' are read here, a shape's or a pace's
    # changes nothing of what runs, and any other selection, or an option with no role, cannot be read
    # (parallel.UNITTEST_ROLES, vocaro/queuekeeper#259).
    parser = Words(parents=[parallel.unittest_parser(add_help=False)])
    known = parser.parse_args(words)
    for action in parser._actions:
        role = parallel.UNITTEST_ROLES.get(action.dest)
        if role not in (None, "selection") or action.dest == "names" or getattr(known, action.dest) == action.default:
            continue
        option = "/".join(action.option_strings) or action.dest
        if role is None: raise Unread(f"it gives {option}, an option of qk unittest whose role this does not know")
        raise Unread(f"it selects by {option}, which this does not read")
    if discover_form and known.names: raise Unread("it gives discover positional arguments")
    start, patterns = posixpath.normpath(known.start_directory), known.pattern or ["test*.py"]
    def selects(test):
        if test.kind != "python" or not under(test.path, start): return False
        relative = posixpath.relpath(test.path, start).split("/")
        # Discovery goes only into packages, so a module under a folder with no __init__.py is out of its reach.
        if not all((root / start / "/".join(relative[:depth]) / "__init__.py").is_file()
                   for depth in range(1, len(relative))): return False
        if not any(fnmatch.fnmatchcase(relative[-1], pattern) for pattern in patterns): return False
        module = ".".join(relative)[:-len(".py")]
        return not known.names or any(name == module or name.startswith(f"{module}.") or module.startswith(f"{name}.")
                                      for name in known.names)
    return Selection(selects, False)


def eng_command(root, words):
    # The --project that a lane's bare qk is run with (config.launched) names no tests.
    if words[0] == "--project": words = words[2:]
    elif words[0].startswith("--project="): words = words[1:]
    if not words: raise Unread("it runs queuekeeper with no command")
    # Whether a runner waits for admission changes nothing of what it selects (vocaro/queuekeeper#702).
    words = plugins.without_unadmitted(words)
    # A platform's commands are named by two words, as qk apple xctest.
    size = 2 if words[0] == "apple" else 1
    action, rest = " ".join(words[:size]), words[size:]
    if action in ("docs", "run", "preflight"): return NOTHING
    if action == "unittest": return unittest_discovery(root, rest, False)
    found = plugin_selection(root, ["qk", *words])
    if found is not None: return found
    raise Unread(f"it runs queuekeeper {action}, whose selection this does not read")


def read_command(root, command):
    """A lane command's selection, or Unread."""
    words = list(command)
    if posixpath.basename(words[0]) == "env":
        words = words[1:]
        while words and "=" in words[0] and not words[0].startswith("-"): words = words[1:]
    described = " ".join(words[:3])
    if not words: raise Unread("its env names no command")
    tool = posixpath.basename(words[0])
    if tool != "qk" and (found := plugin_selection(root, words)) is not None: return found
    if re.fullmatch(r"python[\d.]*", tool):
        words = words[1:]
        while words and words[0] in ("-B", "-u", "-E", "-I", "-s", "-S"): words = words[1:]
        if words[:3] == ["-m", "unittest", "discover"]: return unittest_discovery(root, words[3:], True)
        tool = posixpath.basename(words[0]) if words else ""
    if tool == "qk" and len(words) > 1: return eng_command(root, words[1:])
    raise Unread(f"this cannot read which tests `{described}` selects")


def declared(paths):
    """A lane's testLanes.selects: the tests under these paths, a directory ending in /, and none for an empty list."""
    return Selection(lambda test: listed(test.path, paths), False)


def report(root, config, tracked=None):
    """qk doctor's testLanes: the result, one of the four above, and what it rests on. tracked names the project's
    files where git cannot, and otherwise git lists them."""
    root, problems = Path(root).resolve(), []
    settings = config.get("testLanes", {})
    if tracked is None:
        try: tracked = tracked_files(root, new=True)
        except (OSError, subprocess.SubprocessError) as error:
            tracked = []
            problems.append(f"the project's files could not be listed: {error}")
    tests, skipped, unreadable = discover(root, tracked, settings.get("skip", {}))
    problems += [f"a test file could not be read: {line}" for line in unreadable]
    lanes = {name: lane for name, lane in config.get("lanes", {}).items() if "command" in lane}
    statements = settings.get("selects", {})
    problems += [f"testLanes.selects names {name}, which is no lane with a command" for name in sorted(set(statements) - set(lanes))]
    selections, unread = [], {}
    for name, lane in sorted(lanes.items()):
        try:
            selection = declared(statements[name]) if name in statements else read_command(root, lane["command"])
            if selection.filtered and not any(selection.selects(test) for test in tests):
                raise Unread("its filter matches no test class, so it may name single tests")
            selections.append(selection)
        except Unread as reason:
            unread[name] = str(reason)
    unselected = [test for test in tests if not any(selection.selects(test) for selection in selections)]
    # While a lane is unread, a test no other lane selects may be in it: not known to have a lane, nor to lack one.
    undetermined, missing = (unselected, []) if unread else ([], unselected)
    if problems or undetermined: result = COULD_NOT_TELL
    elif missing: result = TESTS_WITHOUT_A_LANE
    elif tests: result = EVERY_TEST_HAS_A_LANE
    else: result = NO_TESTS_FOUND
    return {"result": result, "tests": len(tests), "withLane": len(tests) - len(unselected), "skipped": skipped,
            "noLane": [f"{test.path}: {test.name}" for test in missing],
            "undetermined": dict(sorted(Counter(posixpath.dirname(test.path) for test in undetermined).items())),
            "unreadLanes": unread, "problems": problems}


Placement = namedtuple("Placement", "labels here lanes disagree")


def placement(root, config, words, tracked=None):
    """What the lanes that select the tests the runner `qk WORDS` reaches ask of the Mac that runs them (#464): a
    Placement of their labels, each once; the reasons of those with `here`, {lane: reason}; the lanes, {lane:
    what it selects}; and the lanes that select some of them and ask for less. None where no lane selecting them
    asks anything, or nothing can be told: a runner whose selection is not read, a lane whose is not, and any
    failure to list the files, since a run that starts by hand must not stop for a question of placement.
    Where lanes differ the most restrictive placement is taken: here if any lane says so, and every label."""
    lanes = {name: lane for name, lane in config.get("lanes", {}).items() if "command" in lane}
    if not any("here" in lane or asked_labels(lane) for lane in lanes.values()): return None
    root = Path(root).resolve()
    try:
        runner = read_command(root, ["qk", *words])
        if tracked is None: tracked = tracked_files(root, new=True)
    except (Unread, OSError, subprocess.SubprocessError, SystemExit): return None
    settings = config.get("testLanes", {})
    tests = [test for test in discover(root, tracked, settings.get("skip", {}))[0] if runner.selects(test)]
    if not tests: return None
    statements, asking, others = settings.get("selects", {}), {}, []
    for name, lane in sorted(lanes.items()):
        try: selection = declared(statements[name]) if name in statements else read_command(root, lane["command"])
        except Unread: continue
        if not any(selection.selects(test) for test in tests): continue
        if "here" in lane or asked_labels(lane):
            asking[name] = (lane, "selects " + ", ".join(f"`{path}`" for path in statements[name]) if name in statements
                            and statements[name] else "runs a command that selects them")
        else: others.append(name)
    if not asking: return None
    labels = tuple(dict.fromkeys(label for lane, _ in asking.values() for label in asked_labels(lane)))
    here = {name: lane["here"] for name, (lane, _) in asking.items() if "here" in lane}
    return Placement(labels, here, {name: what for name, (_, what) in asking.items()},
                     sorted(others) + sorted(name for name, (lane, _) in asking.items()
                                             if ("here" in lane) != bool(here) or set(asked_labels(lane)) != set(labels)))


def named(items):
    items = list(items)
    return ", ".join(items[:SHOWN]) + (f" and {len(items) - SHOWN} more" if len(items) > SHOWN else "")


def doctor_warnings(result):
    """qk doctor's words for a result that is not a pass. They are warnings: nothing here stops a gate."""
    if result["result"] == TESTS_WITHOUT_A_LANE:
        return [f"{len(result['noLane'])} test(s) belong to no lane, so nothing runs them and they go stale unseen: "
                f"{named(result['noLane'])}; give each a lane or delete it, and name a record kept on purpose in "
                "testLanes.skip"]
    if result["result"] != COULD_NOT_TELL: return []
    parts = []
    if result["undetermined"]:
        count = sum(result["undetermined"].values())
        parts.append(f"{count} test(s), in {named(result['undetermined'])}, are selected by no lane this can read, and "
                     f"{len(result['unreadLanes'])} lane(s) cannot be read ({named(result['unreadLanes'])}): state what "
                     "each selects in testLanes.selects, an empty list for one that runs no test")
    parts += result["problems"]
    return [f"could not tell whether every test has a lane, which is not a pass: {'; '.join(parts)}"]


def affected_paths(root, config, tracked=None):
    """qk doctor's affectedPaths, for a project whose gate lanes give inputs, else None: skipping, the tracked files
    that no gate lane's inputs and no queue.unread path name, a batch of which skips the gate, and unmatched, each
    lane's globs that match no tracked file, as those for a moved folder would."""
    from .config import lane_inputs, matches, skips_by_inputs
    inputs = lane_inputs(config)
    if not inputs: return None
    problems = []
    if tracked is None:
        try: tracked = tracked_files(root)
        except (OSError, subprocess.SubprocessError) as error:
            tracked = []
            problems.append(f"the project's files could not be listed: {error}")
    return {"skipping": [path for path in tracked if skips_by_inputs(config, path)],
            "unmatched": [f"{name}: {pattern}" for name, patterns in inputs.items() for pattern in patterns
                          if not any(matches(path, pattern) for path in tracked)],
            "problems": problems}


def skipping_notes(result):
    """qk doctor's note of the files a project's lane inputs leave to skip the gate (affected_paths), for a person to
    review: a file a gate lane reads that is among them lands untested by it."""
    if not result or not result.get("skipping"): return []
    return [f"{len(result['skipping'])} tracked file(s) are named by no gate lane's inputs nor by queue.unread, so a "
            f"batch that changes only such files skips the gate: {named(result['skipping'])}; check that no gate lane "
            "reads one; qk doctor's affectedPaths.skipping lists them all"]


def affected_warnings(result):
    """qk doctor's warnings for affectedPaths (affected_paths): the files that could not be listed, and the globs
    that match none."""
    if not result: return []
    return [f"could not tell which files the gate lanes' inputs name: {problem}" for problem in result["problems"]] \
        + ([f"the inputs glob(s) {named(result['unmatched'])} match no tracked file: correct or remove each"]
           if result["unmatched"] else [])
