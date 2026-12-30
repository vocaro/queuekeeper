"""Which test classes a change can affect, by the functions each was seen to enter (vocaro/queuekeeper#378).

A whole passing run of a `qk unittest` lane that sets "testMap" records, for each test class, the repository functions it
entered, the files it opened and the folders it listed, and the repository modules its processes loaded
(function_recorder.py). That map is kept by lane and commit in the repository's Git directory, beside the receipts. The
merge queue's gate of a later batch asks `choose` which classes the batch's changes reach by it, and runs only those.

A Python lane records by function_recorder.py. Any other lane records by a plugin's Recorder (plugins.TEST_RECORDERS,
vocaro/queuekeeper#491), which gives the same records plus the lines each function spans, and selection places a changed
line of a file that is not Python by those ranges, without a parser for the language.

Anything it cannot trace runs the whole lane (Whole): no map, a map too many commits behind, a changed file that cannot be
parsed, a changed path no class was seen to read, a class that cannot be named, and a change that selects no class. The
batch then lands as it did, and a selection lands as a partialGate, which the queue's full run on main covers.
"""
import ast
import fnmatch
import gzip
import json
import os
from pathlib import Path
import re
import subprocess

from . import function_recorder as recorder, plugins

MAP_FILE = "test-map.json.gz"      # the run's own, in its results/
SELECTION_VARIABLE = "QUEUEKEEPER_TEST_SELECTION"  # a file the queue's gate names how it chose a run's tests in
KEPT = "queuekeeper/test-maps"      # under the repository's Git directory: LANE/COMMIT.json.gz
VERSION = 1
KEEP_MAPS = 4                       # the newest maps kept for each lane
MAX_COMMITS = 40                    # how far behind the batch a map may be: git's commits between it and the batch
GIT_SECONDS = 120
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# The paths that every lane reads, whatever any test did: they hold the lanes' own commands.
EVERY_LANE = ("queuekeeper.json", "queuekeeper-workspace.json")


class Whole(Exception):
    """The map cannot say which classes a change reaches, so the whole lane runs. The message says why."""


def settings(lane):
    """(enabled, most commits behind) of a lane's "testMap": true, or {"maxCommits": N}."""
    value = lane.get("testMap") if isinstance(lane, dict) else None
    if value is True: return True, MAX_COMMITS
    if isinstance(value, dict): return True, value.get("maxCommits", MAX_COMMITS)
    return False, MAX_COMMITS


class PythonRecorder(plugins.Recorder):
    """The core's recorder, of a `qk unittest` lane: the command records and writes the map itself (parallel.recording)."""
    def records(self, lane):
        from . import config
        command = lane.get("command") if isinstance(lane, dict) else None
        return config.queuekeeper_at(command, "unittest") is not None \
            and not any(word.partition("=")[0] == "--record-map" for word in command)

    def arguments(self, lane, results):
        return ["--record-map", str(Path(results) / MAP_FILE)]


def recorder_of(lane):
    """The Recorder that records a whole run of lane, or None: lane sets testMap, and either runs qk unittest, which the
    core records, or a plugin's recorder says it records the lane's command."""
    if not settings(lane)[0]: return None
    for each in (PythonRecorder(), *plugins.TEST_RECORDERS):
        if each.records(lane): return each
    return None


def records(lane):
    """Whether a whole run of lane records a map."""
    return recorder_of(lane) is not None


def collect(recorded, lane, results):
    """Write the map that a whole passing run of lane, recorded by a plugin's recorder, left in results, as the file
    MAP_FILE there. The core's own recorder writes its own. Nothing is written when the recorder read nothing or
    something that is no map: the lane then keeps no map of this run, and its gate stays whole. Returns the file or None."""
    if isinstance(recorded, PythonRecorder): return None
    try:
        classes = normalize(recorded.read(lane, results))
        found = assemble(classes) if classes else None
    except Exception:  # noqa: BLE001 -- whatever a plugin's reader raises, the run records no map
        return None
    if found is None: return None
    place = Path(results) / MAP_FILE
    write(place, found)
    return place


def validate(name, value):
    """Refuse a lane's testMap that is neither true, false nor {"maxCommits": a positive integer}."""
    if type(value) is bool: return
    if not isinstance(value, dict) or set(value) - {"maxCommits"}:
        raise ValueError(f"{name}.testMap must be true, false or an object that takes only maxCommits")
    if "maxCommits" in value and (type(value["maxCommits"]) is not int or value["maxCommits"] < 1):
        raise ValueError(f"{name}.testMap.maxCommits must be a whole number of commits, at least 1")


# What a process records (function_recorder) becomes a map: {"version", "functions": [[path, qualname]], "ranges":
# [[first line, last line] or null, one for each function: the lines it spans at the commit the map was recorded at; a
# map from before ranges has none], "paths": [path], "classes": {class: {"functions": [index], "files": [index], "dirs": [index], "modules": [index],
# "opaque": bool}}}, indexes into the two tables, and, once kept, "commit" and "lane".

def aggregate(directory):
    """The map the records in directory describe, or None when no test process wrote one. A class whose children left
    no record, or could not record, is opaque, and always runs."""
    shards, children, marks = [], [], []
    for path in sorted(Path(directory).glob("*" + recorder.RECORD_SUFFIX)):
        try: record = json.loads(path.read_text())
        except (OSError, ValueError): continue
        (shards if path.name.startswith("shard-") else children).append(record)
    for path in Path(directory).iterdir():
        if path.name.startswith(("live-", "opaque-")):
            try: marks.append(path.read_text().strip() or recorder.IMPORT)
            except OSError: marks.append(recorder.IMPORT)
    if not shards: return None
    classes = {}
    owned = {}

    def merge(into, bucket, importing=False):
        into["functions"].update(map(tuple, bucket["functions"]))
        into["opaque"] = into["opaque"] or bucket["opaque"]
        # A module the process read while importing is its code, which the functions and modules already say.
        into["data"].update(path for path in bucket["files"] if not (importing and path.endswith(".py")))
        into["dirs"].update(bucket["dirs"])

    pids = {record["pid"] for record in shards}
    importing = {}   # what a shard's own children did before its first test: shared by that shard's classes alone
    for record in children:
        table = importing if record["owner"] == recorder.IMPORT and record.get("parent") in pids else owned
        key = record["parent"] if table is importing else record["owner"]
        into = table.setdefault(key, {"functions": set(), "opaque": False, "modules": set(), "dirs": set(), "data": set()})
        into["modules"].update(record["modules"])
        into["opaque"] = into["opaque"] or record["opaque"]
        for bucket in record["buckets"].values(): merge(into, bucket)
    for name in marks:
        owned.setdefault(name, {"functions": set(), "opaque": False, "modules": set(), "files": set(), "dirs": set(),
                                "data": set()})["opaque"] = True
    for record in shards:
        entered = record["buckets"].get(recorder.IMPORT)
        base = {"functions": set(), "opaque": record["opaque"], "modules": set(record["modules"]), "files": set(),
                "dirs": set(), "data": set()}
        if entered: merge(base, entered, importing=True)
        shared = importing.get(record["pid"])
        if shared:
            for key in ("functions", "modules", "dirs", "data"): base[key].update(shared[key])
            base["opaque"] = base["opaque"] or shared["opaque"]
        for name, bucket in record["buckets"].items():
            if name.startswith("<"): continue
            into = classes.setdefault(name, {"functions": set(), "opaque": False, "modules": set(), "files": set(),
                                             "dirs": set(), "data": set()})
            for key in ("functions", "modules", "dirs", "data"): into[key].update(base[key])
            into["opaque"] = into["opaque"] or base["opaque"]
            merge(into, bucket)
    for name, into in owned.items():
        for target in ([classes[name]] if name in classes else list(classes.values()) if name == recorder.IMPORT else []):
            for key in ("functions", "modules", "dirs", "data"): target[key].update(into[key])
            target["opaque"] = target["opaque"] or into["opaque"]
        if name not in classes and name != recorder.IMPORT:
            # A child of a class no process of this run reports: nothing says which tests it belongs to.
            for target in classes.values(): target["opaque"] = True
    return assemble(classes)


def normalize(classes):
    """What a plugin's Recorder.read returns, as the sets assemble takes, or ValueError if it is not that shape."""
    if classes is None: return None
    if not isinstance(classes, dict): raise ValueError("a recorder's classes must be an object")
    found = {}
    for name, entry in classes.items():
        if not isinstance(name, str) or not name or not isinstance(entry, dict):
            raise ValueError("a recorder's class must be named and an object")
        got = {"functions": set(), "data": set(), "dirs": set(), "modules": set(), "opaque": entry.get("opaque", False)}
        if type(got["opaque"]) is not bool: raise ValueError(f"{name}: opaque must be true or false")
        for item in entry.get("functions", ()):
            if not isinstance(item, (list, tuple)) or len(item) != 4 \
                    or not all(isinstance(word, str) and word for word in item[:2]) \
                    or not all(type(line) is int for line in item[2:]) or not 1 <= item[2] <= item[3]:
                raise ValueError(f"{name}: a function is [path, name, first line, last line], from line 1")
            got["functions"].add(tuple(item))
        for key, into in (("files", "data"), ("dirs", "dirs"), ("modules", "modules")):
            paths = entry.get(key, ())
            if not isinstance(paths, (list, tuple)) or not all(isinstance(word, str) and word for word in paths):
                raise ValueError(f"{name}: {key} must be a list of paths")
            got[into].update(paths)
        found[name] = got
    return found


def assemble(classes):
    """The map of classes, {name: {"functions": {(path, name, first line, last line)}, "data", "dirs", "modules": sets of
    paths, "opaque"}}, as tables the classes hold indexes into."""
    functions, paths = {}, {}

    def number(table, key, listing):
        if key not in table:
            table[key] = len(listing)
            listing.append(key)
        return table[key]

    function_list, path_list = [], []
    out = {}
    for name, found in sorted(classes.items()):
        out[name] = {"functions": sorted(number(functions, item, function_list) for item in found["functions"]),
                     "files": sorted(number(paths, item, path_list) for item in found["data"]),
                     "dirs": sorted(number(paths, item, path_list) for item in found["dirs"]),
                     "modules": sorted(number(paths, item, path_list) for item in found["modules"]),
                     "opaque": found["opaque"]}
    found = {"version": VERSION, "functions": [list(item[:2]) for item in function_list], "paths": path_list,
             "classes": out}
    if any(len(item) == 4 for item in function_list):
        found["ranges"] = [list(item[2:]) if len(item) == 4 else None for item in function_list]
    return found


def write(path, found):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(str(path) + ".tmp", "wt") as stream: json.dump(found, stream, separators=(",", ":"))
    os.replace(str(path) + ".tmp", path)


def read(path):
    """A kept or recorded map, or None when it cannot be read or is of another version."""
    try:
        with gzip.open(path, "rt") as stream: found = json.load(stream)
    except (OSError, ValueError, EOFError): return None
    return found if isinstance(found, dict) and found.get("version") == VERSION and "classes" in found else None


def git(root, *arguments, check=False):
    done = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=GIT_SECONDS)
    if check and done.returncode: raise Whole(f"git {' '.join(arguments[:2])} failed: {done.stderr.strip()[:200]}")
    return done


def folder(root, lane):
    done = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True)
    return Path(done.stdout.strip()) / KEPT / lane


def keep(root, lane, commit, source):
    """Keep the map at source, a run's recorded one, for lane at commit, and drop the lane's oldest beyond KEEP_MAPS.
    Returns where it is kept, or None when source holds none."""
    found = read(source)
    if found is None or not commit: return None
    found.update(commit=commit, lane=lane)
    place = folder(root, lane) / f"{commit}.json.gz"
    write(place, found)
    mapped = sorted(place.parent.glob("*.json.gz"), key=lambda path: path.stat().st_mtime, reverse=True)
    for old in mapped[KEEP_MAPS:]: old.unlink(missing_ok=True)
    return place


def newest(root, lane, head, limit):
    """(the nearest kept map of lane to head, how many commits head is from it), by Git's count of the commits head has
    that it does not, or Whole."""
    place = folder(root, lane)
    best = None
    for path in sorted(place.glob("*.json.gz")) if place.is_dir() else ():
        commit = path.name.removesuffix(".json.gz")
        if git(root, "cat-file", "-e", f"{commit}^{{commit}}").returncode: continue
        counted = git(root, "rev-list", "--count", f"{commit}..{head}")
        if counted.returncode: continue
        distance = int(counted.stdout.strip())
        if best is None or distance < best[0]: best = (distance, path, commit)
    if best is None: raise Whole(f"no map of {lane} has been recorded yet")
    if best[0] > limit:
        raise Whole(f"the newest map of {lane}, at {best[2][:12]}, is {best[0]} commits behind, more than its limit "
                    f"of {limit}")
    found = read(best[1])
    if found is None: raise Whole(f"the map of {lane} at {best[2][:12]} cannot be read")
    found["commit"] = best[2]
    return found, best[0]


# What the functions of a Python file are, found as the interpreter names them (co_qualname).

class Scopes(ast.NodeVisitor):
    """The functions of a module, each as {name: the qualified name the interpreter gives it (co_qualname), start: its
    first line, decorators included, body: the first line of its body, end: its last, method: whether it sits directly in
    a class, quiet: whether merely defining it runs nothing but binding a name: no decorator, no call in a default}."""
    def __init__(self, tree):
        self.functions, self.stack, self.kinds = [], [], []
        self.visit(tree)

    def function(self, node):
        start = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
        body = min(child.lineno for child in node.body) if node.body else node.lineno
        defaults = [*node.args.defaults, *[each for each in node.args.kw_defaults if each is not None]]
        quiet = not node.decorator_list and not any(isinstance(inner, ast.Call) for default in defaults
                                                    for inner in ast.walk(default))
        self.functions.append({"name": ".".join(self.stack + [node.name]), "start": start, "body": body,
                               "end": node.end_lineno, "method": bool(self.kinds) and self.kinds[-1] == "class",
                               "quiet": quiet})
        self.stack += [node.name, "<locals>"]
        self.kinds.append("function")
        self.generic_visit(node)
        self.kinds.pop()
        del self.stack[-2:]

    visit_FunctionDef = visit_AsyncFunctionDef = function

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.kinds.append("class")
        self.generic_visit(node)
        self.kinds.pop()
        self.stack.pop()


def scopes(source):
    try: tree = ast.parse(source)
    except (SyntaxError, ValueError) as error: raise Whole(f"a changed file does not parse: {error}") from None
    return Scopes(tree).functions


def scope_of(functions, line):
    """The innermost function whose body holds line, or None for module-level code (a class body, a decorator, a
    signature and a default argument run when the code around them does)."""
    inside = [each for each in functions if each["body"] <= line <= each["end"]]
    return min(inside, key=lambda each: each["end"] - each["body"]) if inside else None


def hunks(root, old, new, path):
    """[(old lines, new lines)] changed in path between the commits old and new, as sets of line numbers."""
    done = git(root, "diff", "-U0", "--no-renames", "--no-color", old, new, "--", path, check=True)
    found = []
    for line in done.stdout.splitlines():
        match = HUNK.match(line)
        if not match: continue
        start, count, begin, size = int(match[1]), match[2], int(match[3]), match[4]
        count, size = 1 if count is None else int(count), 1 if size is None else int(size)
        found.append((set(range(start, start + count)), set(range(begin, begin + size))))
    return found


def old_spans(root, old, new, path):
    """[(first line, how many)] of the old side of each change to path between the commits old and new. A count of 0 is a
    pure insertion, after the line the first number names."""
    done = git(root, "diff", "-U0", "--no-renames", "--no-color", old, new, "--", path, check=True)
    found = []
    for line in done.stdout.splitlines():
        match = HUNK.match(line)
        if match: found.append((int(match[1]), 1 if match[2] is None else int(match[2])))
    return found


def blob(root, commit, path):
    done = git(root, "show", f"{commit}:{path}")
    return done.stdout if done.returncode == 0 else None


class Reach:
    """The classes a batch's changes reach, found by a map. A test module whose top level changed, or that the map has
    no class of, is chosen whole (whole), as no class of it can be named."""
    def __init__(self, found, root, old, new, unread, test_files, is_test=lambda path: False, python=True,
                 runs_whole=lambda path: False):
        self.map, self.root, self.old, self.new, self.unread = found, root, old, new, unread
        # python: whether a .py file is placed by ast. A lane of another language has no such files placed: one is a file
        # like any other. runs_whole says of a path that it is read whole by the build, which no function range places.
        self.python_files, self.runs_whole = python, runs_whole
        self.test_files = test_files  # {path: its module's dotted name}
        self.is_test = is_test  # whether a path is a test module, which discovery lists and the map names by class
        self.paths, self.functions = found["paths"], [tuple(item) for item in found["functions"]]
        self.classes = found["classes"]
        self.chosen, self.whole = {}, {}
        # What reached the classes, for a run that runs whole to name: {why: classes}, {path: changed top-level lines}.
        self.reached, self.top_lines = {}, {}
        self.index = {}
        # What a plugin's recorder gave of the files that are not Python: the lines each function spans, by file, and the
        # classes that entered anything in the file. A map from before ranges, or a function with none, gives no range.
        ranges = found.get("ranges")
        ranges = ranges if isinstance(ranges, list) and len(ranges) == len(self.functions) else []
        self.spans, self.ran = {}, {}
        for name, entry in self.classes.items():
            for number in entry["functions"]:
                self.index.setdefault(self.functions[number], set()).add(name)
                self.ran.setdefault(self.functions[number][0], set()).add(name)
                span = ranges[number] if number < len(ranges) else None
                if isinstance(span, list) and len(span) == 2 and all(type(line) is int for line in span):
                    self.spans.setdefault(self.functions[number][0], {}).setdefault(tuple(span), set()).add(name)
        self.importers, self.readers, self.listers = {}, {}, {}
        for name, entry in self.classes.items():
            for number in entry["modules"]: self.importers.setdefault(self.paths[number], set()).add(name)
            for number in entry["files"]: self.readers.setdefault(self.paths[number], set()).add(name)
            for number in entry["dirs"]: self.listers.setdefault(self.paths[number], set()).add(name)

    def take(self, names, why):
        if names: self.reached.setdefault(why, set()).update(names)
        for name in names: self.chosen.setdefault(name, why)

    def most(self, count=3):
        """The changes that reached the most classes, as a clause of the reason a lane runs whole."""
        said = []
        for why, names in sorted(self.reached.items(), key=lambda item: (-len(item[1]), item[0]))[:count]:
            kind, _, what = why.partition(" ")
            if kind == "imported":
                lines = self.top_lines.get(what, [])
                first = f", line {lines[0][0]} `{lines[0][1][:60]}`" if lines else ""
                more = f" and {len(lines) - 1} more" if len(lines) > 1 else ""
                what = f"{what} changed at its top level{first}{more}"
            elif kind == "entered": what = f"a change where classes entered {what}"
            elif kind == "read": what = f"{what} changed, which classes read"
            elif kind == "listed": what = f"a file added to or removed from {what}, which classes listed"
            said.append(f"{what}: {len(names)} of {len(self.classes)} classes")
        return "; ".join(said)

    def run(self, changed):
        """Take the classes each of changed, [(status, path)], reaches, or raise Whole."""
        for status, path in changed:
            if path in EVERY_LANE: raise Whole(f"{path} changed, which holds every lane's command")
            if self.unread(path): continue
            if self.runs_whole(path): raise Whole(f"{path} changed, which the lane's build reads whole")
            if path.endswith(".py") and self.python_files: self.python(status, path)
            elif path in self.ran: self.source(status, path)
            else: self.data(status, path)

    def python(self, status, path):
        parent = os.path.dirname(path) or "."
        # A source file a class read as data, and, when it is added or removed, a folder a class listed.
        self.take(self.readers.get(path, ()), f"read {path}")
        if status in ("A", "D") and not self.is_test(path):
            for folder in self.listed_for(status, path): self.take(self.listers.get(folder, ()), f"listed {folder}")
        if status == "A":
            if path in self.test_files: self.whole.setdefault(self.test_files[path], f"{path} is new")
            return
        before = blob(self.root, self.old, path)
        after = blob(self.root, self.new, path) if status != "D" else None
        if before is None: raise Whole(f"{path} cannot be read at {self.old[:12]}")
        old_scopes = scopes(before)
        new_scopes = scopes(after) if after is not None else []
        old_names, new_names = {each["name"] for each in old_scopes}, {each["name"] for each in new_scopes}
        changed = [(set(range(1, len(before.splitlines()) + 1)), set())] if status == "D" else \
            hunks(self.root, self.old, self.new, path)
        for gone, added in changed:
            for found, text, functions, others in ((gone, before, old_scopes, new_names),
                                                   (added, after, new_scopes, old_names)):
                for line in sorted(found): self.line(path, text, line, functions, others)

    def listed_for(self, status, path):
        """The folders whose listing adding or removing path changes: its own, and for a new file in a new folder each
        one above up to the first that was there, which is the one a search of the tree listed (vocaro/queuekeeper#607)."""
        folder = os.path.dirname(path) or "."
        yield folder
        while status == "A" and folder != "." and git(self.root, "cat-file", "-e", f"{self.old}:{folder}").returncode:
            folder = os.path.dirname(folder) or "."
            yield folder

    def line(self, path, text, line, functions, others):
        rows = (text or "").splitlines()
        # A blank or comment line changes no behavior, inside a function or out of one.
        if line > len(rows) or not rows[line - 1].strip() or rows[line - 1].lstrip().startswith("#"): return
        found = scope_of(functions, line)
        if found is not None:
            self.take(self.index.get((path, found["name"]), ()), f"entered {found['name']} in {path}")
            return
        # At the module's level the line runs when the module is imported, so every class that imported it is reached,
        # but not by the header of a function this change adds or removes, which only binds a name: unless it is
        # decorated, calls something in a default, or is a method, which may override one a class entered.
        header = next((each for each in functions if each["start"] <= line < each["body"]), None)
        if header is not None and header["quiet"] and not header["method"] and header["name"] not in others: return
        said = self.top_lines.setdefault(path, [])
        if (line, rows[line - 1].strip()) not in said: said.append((line, rows[line - 1].strip()))
        self.take(self.importers.get(path, ()), f"imported {path}")
        if path in self.test_files: self.whole.setdefault(self.test_files[path], f"{path} changed at its top level")

    def source(self, status, path):
        """A changed file that is not Python and that a plugin's recorder saw functions of. A change strictly inside the
        lines of recorded functions reaches the classes that entered them, by the ranges the map holds, with no parser
        for the language. Any other change, a line outside every range (a stored property, a type's layout, an import,
        a function's first or last line), a deleted file, or a map that holds no ranges for the file, reaches every class
        that entered anything in the file."""
        parent = os.path.dirname(path) or "."
        self.take(self.readers.get(path, ()), f"read {path}")
        if status in ("A", "D"): self.take(self.listers.get(parent, ()), f"listed {parent}")
        placed = self.place(path) if status == "M" else None
        if placed is None:
            self.take(self.ran.get(path, ()), f"entered a function in {path}, and the change is not inside one")
            return
        for (first, last), names in placed.items(): self.take(names, f"entered lines {first}-{last} of {path}")

    def place(self, path):
        """{(first, last): the classes that entered the function spanning them} of the recorded functions that hold every
        change to path, each strictly inside one (an insertion between two lines of it), or None when any change is not."""
        spans = self.spans.get(path)
        if not spans: return None
        found = {}
        for start, count in old_spans(self.root, self.old, self.new, path):
            # The lines a change touches: those it replaces, or, for an insertion, the two it falls between.
            low, high = (start, start + 1) if count == 0 else (start, start + count - 1)
            touched = {span: names for span, names in spans.items() if span[0] <= high and low <= span[1]}
            # Every recorded function it touches must hold it strictly inside: a first or last line, or a change that
            # spans a function's end, may add or end a function, which no range says.
            inside = (lambda span: span[0] <= start < span[1]) if count == 0 else \
                (lambda span: span[0] < low and high < span[1])
            if not touched or not all(inside(span) for span in touched): return None
            found.update(touched)
        return found or None

    def data(self, status, path):
        parent = os.path.dirname(path) or "."
        found = set(self.readers.get(path, ()))
        if status in ("A", "D"): found |= set(self.listers.get(parent, ()))
        if not found: raise Whole(f"{path} changed, and no class was seen to read it")
        self.take(found, f"read {path}" if path in self.readers else f"listed {parent}")


def changed_files(root, old, new):
    """[(status, path)] between the commits old and new, renames as a removal and an addition."""
    done = git(root, "diff", "--name-status", "--no-renames", "-z", old, new, check=True)
    parts = done.stdout.split("\0")
    return [(parts[index], parts[index + 1]) for index in range(0, len(parts) - 1, 2) if parts[index]]


def top_of(root, head, start):
    """The folder test names are relative to, as qk unittest finds it: the nearest folder of start's or its parents'
    that holds host_isolation.py, else start, as a path under the checkout."""
    parts = [] if start in (".", "") else os.path.normpath(start).split(os.sep)
    for count in range(len(parts), -1, -1):
        here = "/".join(parts[:count])
        if git(root, "cat-file", "-e", f"{head}:{(here + '/' if here else '')}host_isolation.py").returncode == 0:
            return here
    return "/".join(parts)


def test_modules(root, head, start, top, patterns):
    """{dotted module name: path} of the test modules head has under start that qk unittest's patterns reach."""
    listed = git(root, "ls-tree", "-r", "--name-only", "-z", head, "--", start, check=True)
    found = {}
    for path in listed.stdout.split("\0"):
        if not path.endswith(".py"): continue
        if not any(fnmatch.fnmatchcase(os.path.basename(path), pattern) for pattern in patterns or ["test*.py"]): continue
        relative = path[len(top) + 1:] if top and path.startswith(top + "/") else path
        found[relative[:-3].replace("/", ".")] = path
    return found


def bound(source):
    """The names a module binds at its top level, which a test id may name a class by."""
    names = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef): names.add(node.name)
        elif isinstance(node, ast.Assign): names.update(each.id for each in node.targets if isinstance(each, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((each.asname or each.name).split(".")[0] for each in node.names)
    return names


def home(name, modules):
    """(module, the class's name in it) of a test class's id, by the longest module of modules that starts it, or
    (None, name)."""
    parts = name.split(".")
    for count in range(len(parts) - 1, 0, -1):
        if ".".join(parts[:count]) in modules: return ".".join(parts[:count]), ".".join(parts[count:])
    return None, name


def choose(root, lane, head, suite, unread, limit=MAX_COMMITS, found=None, always=None):
    """What the map of lane says the batch at head needs of a qk unittest lane whose suite is (start directory, patterns),
    or raises Whole. unread says of a path whether no test can read it (config.unread). The result: {"names": the
    test names to run, classes and whole modules, "selected" and "total": classes, "map": its commit, "behind": how far
    it is from head in commits, "why": why each name was chosen, "left": why the rest were not, "arguments": the words that
    give the lane this selection}. always is {test name: why} of tests to run whatever the changes reach, each by its
    whole module."""
    behind = 0
    if found is None: found, behind = newest(root, lane, head, limit)
    old = found["commit"]
    start, patterns = suite
    top = top_of(root, head, start)
    modules = test_modules(root, head, start, top, patterns)
    prefix = start.rstrip("/") + "/" if start not in (".", "") else ""
    reach = Reach(found, root, old, head, unread, {path: module for module, path in modules.items()},
                  lambda path: path.startswith(prefix) and any(fnmatch.fnmatchcase(os.path.basename(path), pattern)
                                                               for pattern in patterns or ["test*.py"]))
    reach.run(changed_files(root, old, head))
    reached = bool(reach.chosen or reach.whole)
    for name, because in (always or {}).items():
        module = name if name in modules else home(name, modules)[0]
        if module is None: raise Whole(f"{name}, which must run, is in no test module")
        reach.whole.setdefault(module, because)
    classes = found["classes"]
    # The module each class of the map is in. One in no module qk unittest discovers is a class a test module imports from
    # a helper, which a test id names by that module; it stands while the module's file is at head.
    live, known = {}, {}

    def exists(module):
        if module not in known:
            base = f"{top + '/' if top else ''}{module.replace('.', '/')}"
            known[module] = any(git(root, "cat-file", "-e", f"{head}:{base}{tail}").returncode == 0
                                for tail in (".py", "/__init__.py"))
        return known[module]

    for name in classes:
        module = home(name, modules)[0]
        if module is None:
            module = name.rpartition(".")[0]
            if not exists(module): continue
        live[name] = module
    for name, entry in classes.items():
        if name in live and entry["opaque"]:
            reach.chosen.setdefault(name, "a child process of it could not be traced")
    # A discovered test module the map has no class of has never been seen to run: it runs whole.
    for module, path in modules.items():
        if module not in live.values(): reach.whole.setdefault(module, f"{path} is not in the map")
    names, why = [], {}
    for module, because in sorted(reach.whole.items()):
        names.append(module)
        why[module] = because
    for name, because in sorted(reach.chosen.items()):
        if name not in live or live[name] in reach.whole: continue
        module = live[name]
        path = modules.get(module) or f"{top + '/' if top else ''}{module.replace('.', '/')}.py"
        source = blob(root, head, path) or blob(root, head, path[:-3] + "/__init__.py")
        if source is None or home(name, {module: 1})[1].split(".")[0] not in bound(source):
            raise Whole(f"{name} is in the map but {module} no longer binds it by name")
        names.append(name)
        why[name] = because
    if not reached or not names: raise Whole("no class entered or read anything the batch changes")
    new = sum(1 for module in reach.whole if module not in live.values())
    total = len(live) + new
    picked = sum(1 for name in live if live[name] in reach.whole or name in why) + new
    if picked >= total: raise Whole(f"the changes reach every class, most of them by {reach.most()}")
    left = ("none of the other classes entered a function the batch changes, imported a module it changes at its top "
            "level, or read a file it changes")
    # A change can keep a module from importing without reaching a class of it, as when it removes a function that the
    # module imports and no test of it enters: the run fails for any such module (vocaro/queuekeeper#730). The option comes
    # last, since argparse refuses names on both sides of one and the lane's command may end with names.
    return {"names": names, "arguments": [*names, "--require-imports"], "selected": picked, "total": total,
            "map": old[:12], "behind": behind,
            "why": {name: why[name] for name in names[:25]}, "left": left}


def choose_recorded(root, lane, head, recorder, unread, limit=MAX_COMMITS, found=None):
    """What the map of lane says the batch at head needs of a lane a plugin's recorder records, or raises Whole. Classes
    are the map's alone: a class the map has none of has never been seen to run, so the selection names the classes that
    need not run (skip) and a class it does not name runs. The result is choose's, with "names": the classes to run and
    "arguments": the words recorder.selection gives the lane for them."""
    behind = 0
    if found is None: found, behind = newest(root, lane, head, limit)
    old = found["commit"]
    reach = Reach(found, root, old, head, unread, {}, python=False, runs_whole=recorder.runs_whole)
    reach.run(changed_files(root, old, head))
    classes = found["classes"]
    for name, entry in classes.items():
        if entry["opaque"]: reach.chosen.setdefault(name, "it could not be traced")
    run = sorted(name for name in reach.chosen if name in classes)
    if not reach.chosen or not run: raise Whole("no class entered or read anything the batch changes")
    skip = sorted(set(classes) - set(run))
    if not skip: raise Whole(f"the changes reach every class, most of them by {reach.most()}")
    left = "none of the other classes entered a function the batch changes or read a file it changes"
    return {"names": run, "arguments": list(recorder.selection(lane, run, skip)), "selected": len(run),
            "total": len(classes), "map": old[:12], "behind": behind,
            "why": {name: reach.chosen[name] for name in run[:25]}, "left": left}


def said(choice):
    """A selection as a line says it: how many classes ran, by which map, and why the rest did not."""
    return (f"{choice['selected']} of {choice['total']} test classes, chosen by the function map of "
            f"{choice['map']}, {choice['behind']} commits behind; the others {choice['left']}")
