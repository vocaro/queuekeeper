"""Record which repository functions and files each test class used (vocaro/queuekeeper#378).

A `qk unittest` run given --record-map starts this file in each of its test processes and in every Python process those
start, and function_map.py reads what they wrote. It is standard library only and written so that Python 3.8 and later can
run its child half, since a test may start any interpreter: one that cannot record says so, and that class then always
runs.

A process loads it by path (SHARD in parallel.py, and the sitecustomize that RUNNER_DIRECTORY puts first on the
children's PYTHONPATH), never as part of the queuekeeper package, whose copy a test may import from another folder.

What it records, for each test class: the functions whose bodies it entered (file, qualified name and the lines it spans, by
sys.monitoring's PY_START, which is told to disable itself at each place until the next class begins), the files it
opened and the folders it listed under the checkout (audit hooks), and the repository modules its process loaded. What
it cannot see, it marks opaque, and function_map.py then always runs that class: a child process that may not record
(an isolating -I or -E flag, an environment that dropped the variables, a process the shell started), a fork, and a
child that died before it wrote its record.
"""
import atexit
import json
import os
import sys
import time

VARIABLE = "QUEUEKEEPER_FUNCTION_MAP"          # the folder every process writes its records in
ROOT_VARIABLE = "QUEUEKEEPER_FUNCTION_MAP_ROOT"  # the checkout whose files are recorded
CLASS_VARIABLE = "QUEUEKEEPER_FUNCTION_MAP_CLASS"  # the test class that is running, which a child's records belong to
RECORDER_VARIABLE = "QUEUEKEEPER_FUNCTION_RECORDER"  # this file's path, for a shard process to load
IMPORT = "<import>"   # what ran before any test: loading the test modules, which every class of the process shares
TOOL = 4              # sys.monitoring's tool ids 3 and 4 are free for use
NEWLOCALS = 0x2       # a function's code has it; a module's and a class body's do not

# The environment of a child process that still leads to a record: its interpreter must read PYTHONPATH.
ISOLATING = set("IES")
RECORD_SUFFIX = ".json"

STATE = None


class State:
    def __init__(self, directory, root, owner):
        self.directory, self.root = directory, os.path.realpath(root)
        self.prefix = self.root.rstrip(os.sep) + os.sep
        self.owner = owner            # a child process: the class that started it; a shard: None
        self.buckets = {}
        self.current = self.bucket(owner or IMPORT)
        self.opaque = False           # this process failed to record, or cannot say what it did
        self.names = {}
        self.spans = {}               # code object -> (first line, last line), found once for each
        self.pid = os.getpid()
        self.stamp = f"{self.pid}-{time.time_ns()}"
        self.classes = owner is None

    def bucket(self, name):
        found = self.buckets.get(name)
        if found is None:
            found = self.buckets[name] = {"functions": set(), "files": set(), "dirs": set(), "opaque": False}
        return found

    def relative(self, path):
        """The path under the checkout as the checkout names it, or None for one outside it."""
        if not isinstance(path, str) or not path: return None
        if not path.startswith(os.sep): path = os.path.join(os.getcwd(), path)
        # Path.rglob lists its starting folder with a trailing separator, and a changed path's folder has none.
        path = path.rstrip(os.sep) or os.sep
        if path.startswith(self.prefix): return path[len(self.prefix):]
        if path == self.root: return "."
        return None


def on_start(code, offset):
    state = STATE
    if state is None: return sys.monitoring.DISABLE
    name = code.co_filename
    if code.co_flags & NEWLOCALS and name.startswith(state.prefix) and code.co_name[0] != "<" \
            and code.co_name != "__annotate__":
        span = state.spans.get(code)
        if span is None:
            first = last = code.co_firstlineno
            for _, _, line in code.co_lines():
                if line is not None and line > last: last = line
            span = state.spans[code] = (first, last)
        state.current["functions"].add((name[len(state.prefix):], code.co_qualname, span[0], span[1]))
    return sys.monitoring.DISABLE


def python_like(argv):
    """Whether a child process started with argv may run Python: an interpreter, one of Queuekeeper's launchers, a
    Python file, a script whose first line names Python, or a shell command that does."""
    if not argv: return False
    words = [os.fsdecode(word) if isinstance(word, bytes) else str(word) for word in argv]
    first = os.path.basename(words[0])
    if first.startswith("python") or first in ("qk", "pytest") or first.endswith(".py") \
            or any(word.endswith("/qk") or os.path.basename(word) == "qk" for word in words[:2]):
        return True
    if first in ("sh", "bash", "zsh", "dash") and any("python" in word or "qk" in word for word in words[1:]):
        return True
    try:
        with open(words[0], "rb") as stream: line = stream.readline(200)
    except OSError:
        return False
    return line.startswith(b"#!") and b"python" in line


def reaches(argv, env, state):
    """Whether a Python child started with argv and env, None meaning this process's own, will record under this run:
    its interpreter reads PYTHONPATH and its environment holds the variables."""
    words = [os.fsdecode(word) if isinstance(word, bytes) else str(word) for word in (argv or ())]
    for word in words[1:]:
        if word in ("-c", "-m") or not word.startswith("-") or word.startswith("--"):
            break
        if ISOLATING & set(word[1:]): return False
    if env is None: env = os.environ
    get = {os.fsdecode(key) if isinstance(key, bytes) else key: os.fsdecode(value) if isinstance(value, bytes) else value
           for key, value in dict(env).items()}
    return get.get(VARIABLE) == state.directory and state.directory in get.get("PYTHONPATH", "").split(os.pathsep)


def on_audit(event, arguments):
    state = STATE
    if state is None: return
    try:
        if event == "open":
            relative = state.relative(arguments[0]) if arguments and isinstance(arguments[0], str) else None
            if relative is not None and not relative.endswith(".pyc"): state.current["files"].add(relative)
        elif event in ("os.listdir", "os.scandir"):
            where = arguments[0] if arguments else None
            relative = state.relative(where if isinstance(where, str) else os.getcwd() if where is None else None)
            if relative is not None: state.current["dirs"].add(relative)
        elif event == "subprocess.Popen":
            executable, argv, _, env = arguments
            command = list(argv) if isinstance(argv, (list, tuple)) else [executable]
            if (python_like(command) or python_like([executable])) and not reaches(command, env, state):
                state.current["opaque"] = True
        elif event in ("os.posix_spawn", "os.exec", "os.spawn"):
            # (path, argv, env), and for os.spawn (mode, path, argv, env).
            path, argv, env = arguments[-3:] if event == "os.spawn" else arguments[:3]
            if isinstance(argv, (list, tuple)) and (python_like(list(argv)) or python_like([path])) \
                    and not reaches(list(argv), env, state):
                state.current["opaque"] = True
        elif event in ("os.fork", "os.forkpty"):
            state.current["opaque"] = True
    except BaseException:  # noqa: BLE001 -- a hook that raised would fail the test; what it missed marks the class
        try: state.current["opaque"] = True
        except BaseException: pass


def modules_loaded(state):
    """The repository files whose modules this process holds, as relative paths."""
    found = set()
    for module in list(sys.modules.values()):
        place = getattr(module, "__file__", None)
        relative = state.relative(place) if isinstance(place, str) else None
        if relative is not None and relative.endswith(".py"): found.add(relative)
    return sorted(found)


def finish():
    state = STATE
    if state is None or os.getpid() != state.pid: return
    record = {"owner": state.owner, "parent": os.getppid(), "pid": state.pid, "opaque": state.opaque, "modules": modules_loaded(state),
              "buckets": {name: {"functions": sorted(found["functions"]), "files": sorted(found["files"]),
                                 "dirs": sorted(found["dirs"]), "opaque": found["opaque"]}
                          for name, found in state.buckets.items()}}
    kind = "child" if state.owner is not None else "shard"
    place = os.path.join(state.directory, f"{kind}-{state.stamp}{RECORD_SUFFIX}")
    try:
        with open(place + ".tmp", "w") as stream: json.dump(record, stream)
        os.replace(place + ".tmp", place)
        if state.owner is not None:
            try: os.unlink(os.path.join(state.directory, f"live-{state.stamp}"))
            except OSError: pass
    except OSError:
        pass


def start(owner=None):
    """Start recording in this process from the environment, once: a child process records for owner, the class that
    started it; a test process records by class (begin)."""
    global STATE
    if STATE is not None: return STATE
    # This file runs once as a child's sitecustomize and again as a shard's runner: both share one recording.
    shared = getattr(sys, "_queuekeeper_function_state", None)
    if shared is not None:
        STATE = shared
        return STATE
    directory, root = os.environ.get(VARIABLE), os.environ.get(ROOT_VARIABLE)
    if not directory or not root: return None
    state = State(directory, root, owner)
    try:
        if state.owner is not None:
            # A marker that stays when this process dies before it writes its record, which marks its class opaque.
            with open(os.path.join(directory, f"live-{state.stamp}"), "w") as stream: stream.write(owner)
        monitoring = sys.monitoring
        monitoring.use_tool_id(TOOL, "queuekeeper-function-map")
        monitoring.register_callback(TOOL, monitoring.events.PY_START, on_start)
        monitoring.set_events(TOOL, monitoring.events.PY_START)
    except BaseException:  # noqa: BLE001 -- no sys.monitoring, or the tool is taken: this process cannot record
        state.opaque = True
        state.bucket(owner or IMPORT)["opaque"] = True
    STATE = state
    sys._queuekeeper_function_state = state
    sys.addaudithook(on_audit)
    atexit.register(finish)
    environment()
    return state


def environment():
    """Make every child process this one starts record too: this folder first on its PYTHONPATH, where the
    sitecustomize that starts it is."""
    state = STATE
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    if state.directory not in paths:
        os.environ["PYTHONPATH"] = os.pathsep.join([state.directory] + [path for path in paths if path])


def begin(name):
    """Make name, a test class, the one the process's functions and files are recorded for, and the one its children's;
    returns what to give end."""
    state = STATE
    if state is None or not state.classes: return None
    previous = state.current
    state.current = state.bucket(name)
    os.environ[CLASS_VARIABLE] = name
    if state.current is not previous:
        try: sys.monitoring.restart_events()
        except BaseException: state.opaque = True
    return previous


def end(previous):
    """Nothing: the process keeps recording for the class it last ran until another begins, so that the tests of one class
    restart the monitoring once, not once each. What runs between tests is the runner's own."""


def class_of(test):
    cls = test if isinstance(test, type) else type(test)
    return f"{cls.__module__}.{cls.__qualname__}"


def patch_unittest():
    """Make unittest tell begin and end which class its processes' work is for: a test, and the class and module
    fixtures that run around it."""
    import unittest.case
    import unittest.suite

    def wrapped(original, find):
        def run(*arguments, **keywords):
            try: name = find(*arguments)
            except BaseException: name = None
            previous = begin(name) if name else None
            try: return original(*arguments, **keywords)
            finally: end(previous)
        run.__wrapped__ = original
        return run

    case, suite = unittest.case.TestCase, unittest.suite.TestSuite
    case.run = wrapped(case.run, lambda test, *rest: class_of(test))
    for method in ("_handleClassSetUp", "_handleModuleFixture"):
        setattr(suite, method, wrapped(getattr(suite, method), lambda self, test, result: class_of(test)))
    suite._tearDownPreviousClass = wrapped(
        suite._tearDownPreviousClass, lambda self, test, result: class_of(result._previousTestClass)
        if getattr(result, "_previousTestClass", None) else None)
    suite._handleModuleTearDown = wrapped(
        suite._handleModuleTearDown, lambda self, result: class_of(result._previousTestClass)
        if getattr(result, "_previousTestClass", None) else None)


def start_shard():
    """Start recording in a test process, before the runner loads any test module. A shard inside a test of another run
    is a child of that test's class and records no classes of its own."""
    owner = os.environ.get(CLASS_VARIABLE)
    state = start(owner or None)
    if state is not None and state.classes:
        try: patch_unittest()
        except BaseException: state.opaque = True


def start_child():
    """What a child process's sitecustomize does."""
    owner = os.environ.get(CLASS_VARIABLE) or IMPORT
    try: start(owner)
    except BaseException:  # noqa: BLE001 -- say that this child could not record, for the class that started it
        directory = os.environ.get(VARIABLE)
        if directory:
            try:
                with open(os.path.join(directory, f"opaque-{os.getpid()}-{time.time_ns()}"), "w") as stream:
                    stream.write(owner)
            except OSError: pass


SITECUSTOMIZE = '''\
import os as _os, sys as _sys
_place = _os.environ.get("QUEUEKEEPER_FUNCTION_RECORDER")
try:
    if _place and _os.environ.get("QUEUEKEEPER_FUNCTION_MAP"):
        exec(compile(open(_place).read(), _place, "exec"), {"__name__": "__qk_function_recorder_child__"})
except BaseException:
    try:
        open(_os.path.join(_os.environ["QUEUEKEEPER_FUNCTION_MAP"], "opaque-%d" % _os.getpid()), "w").write(
            _os.environ.get("QUEUEKEEPER_FUNCTION_MAP_CLASS") or "<import>")
    except BaseException:
        pass
# The sitecustomize this one shadows, if the interpreter has one.
_here = _os.path.dirname(_os.path.abspath(__file__))
for _folder in _sys.path:
    _other = _os.path.join(_folder, "sitecustomize.py")
    if _os.path.abspath(_folder) != _here and _os.path.isfile(_other):
        try: exec(compile(open(_other).read(), _other, "exec"), {"__name__": "sitecustomize"})
        except BaseException: pass
        break
'''


def prepare(directory, root):
    """Make directory ready for a run's records, with the sitecustomize that starts a child's, and set the environment
    that makes this process's children and test processes record there."""
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "sitecustomize.py"), "w") as stream: stream.write(SITECUSTOMIZE)
    os.environ[VARIABLE] = os.path.abspath(directory)
    os.environ[ROOT_VARIABLE] = os.path.abspath(root)
    os.environ[RECORDER_VARIABLE] = os.path.abspath(__file__)


if __name__ == "__qk_function_recorder__":
    start_shard()
elif __name__ == "__qk_function_recorder_child__":
    start_child()
