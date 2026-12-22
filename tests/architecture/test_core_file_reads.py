"""A UI reads the queue's records through queuekeeper.views alone, never from the files they are kept in.

The import check (test_queuekeeper_imports.py) cannot see this: a UI that opens <queue>/hold imports nothing it may
not. So the files are watched at run time, naming who opens each, and the UIs' sources are read for a path built to
one, which covers the code no test here runs. A UI's own state beside the queue's records stays its own."""
import ast
import contextlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import events, visibility
from queuekeeper_dashboard.panels import queue
from queuekeeper_notify import deliver

USES = ("queuekeeper_dashboard", "queuekeeper_notify")

ROOT = Path(__file__).resolve().parents[2]
UIS = ("queuekeeper_dashboard", "queuekeeper_mcp", "queuekeeper_notify", "queuekeeper_watch")
# The core's records in a queue's folder, each with the view a UI reads it through. entries is a folder of them.
OWNED = {"entries": "views.entry", "hold": "views.hold", "events.jsonl": "views.journal", "events.1.jsonl": "views.journal",
         "round.json": "views.snapshot", "closed.json": "views.snapshot", "shared-checkout.json": "views.snapshot",
         "state.lock": "views.snapshot", "worker.lock": "views.snapshot"}
ADVICE = "{who} reads the queue's {name} itself; read it through queuekeeper.{view}"
# The calls whose arguments are a path or parts of one.
PATHS = frozenset({"Path", "PurePath", "joinpath", "join", "open", "glob", "rglob", "with_name"})


def built(source, module="?"):
    """Each place source builds a path to one of the core's records (OWNED), in words: a part of a path after /, an
    argument of a call that takes a path, or an f-string that names one after a /."""
    tree = ast.parse(source)
    constants = {target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
                 and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                 for target in node.targets if isinstance(target, ast.Name)}
    parts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div): parts += [node.left, node.right]
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in PATHS:
            parts += node.args
        elif isinstance(node, ast.JoinedStr):
            parts += [part for part in node.values if isinstance(part, ast.Constant) and str(part.value).startswith("/")]
    found = []
    for part in parts:
        text = constants.get(part.id) if isinstance(part, ast.Name) else getattr(part, "value", None)
        if not isinstance(text, str): continue
        found += [ADVICE.format(who=f"{module}:{part.lineno}", name=name, view=OWNED[name])
                  for name in text.split("/") if name in OWNED]
    return sorted(set(found))


WATCHED = []  # the (queue folder, findings) of each watch in force
HOOKED = []


def audit(event, arguments):
    """Record an open of one of a watched queue's records by a UI: the reader is the nearest caller that is
    Queuekeeper's, the core's or a UI's, past the standard library's."""
    if event not in ("open", "os.scandir", "os.listdir") or not WATCHED: return
    if not isinstance(arguments[0], (str, Path)): return
    path = Path(arguments[0])
    for directory, found in WATCHED:
        if not path.is_relative_to(directory) or path == directory: continue
        name = path.relative_to(directory).parts[0]
        if name not in OWNED: continue
        frame = sys._getframe(1)
        while frame:
            module = frame.f_globals.get("__name__", "")
            if module.split(".")[0] in ("queuekeeper", *UIS):
                if module.split(".")[0] in UIS: found.append(ADVICE.format(who=module, name=name, view=OWNED[name]))
                break
            frame = frame.f_back


@contextlib.contextmanager
def watching(directory):
    if not HOOKED:
        sys.addaudithook(audit)  # a hook cannot be removed, so it is added once and idles with nothing watched
        HOOKED.append(True)
    watch = (Path(directory), [])
    WATCHED.append(watch)
    try: yield watch[1]
    finally: WATCHED.remove(watch)


class CoreFileReads(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        (self.directory / "entries").mkdir()

    def test_no_ui_builds_a_path_to_one_of_the_cores_records(self):
        components = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
        found, read = [], 0
        for owner in UIS:
            base = ROOT / components[owner]["source"]
            for path in sorted((base / owner).rglob("*.py")):
                found += built(path.read_text(), path.relative_to(base).as_posix())
                read += 1
        self.assertGreater(read, len(UIS))
        self.assertEqual(found, [])

    def test_the_dashboards_older_entry_and_notifys_hold_retry_are_read_by_the_core(self):
        why = "for the owner: inspect"
        (self.directory / "entries" / "old.json").write_text(json.dumps({"id": "old", "state": "landed"}))
        (self.directory / "hold").write_text(why + "\n")
        held = events.emit(self.directory, "queue.held", why=why, **{"for": "owner"})
        deliver.write_cursor(self.directory, held, {"event": held, "channels": ["fixture"]})
        repository = type("Repository", (), {"name": "project", "root": self.directory, "directory": self.directory})()
        with patch.object(visibility, "settings", return_value={}), \
                patch.object(deliver, "send", return_value=(1, {}, {})) as send, watching(self.directory) as found:
            self.assertEqual(queue.lookup(repository, "old", {})["state"], "landed")
            deliver.retry_owner_hold(self.directory, time.time())
        send.assert_called_once()
        self.assertEqual(found, [])

    def test_a_ui_that_opens_a_record_itself_is_caught_though_its_imports_are_allowed(self):
        (self.directory / "hold").write_text("why\n")
        source = ("from queuekeeper import views\n"
                  "from pathlib import Path\n"
                  "ENTRIES = 'entries'\n"
                  "def read(directory):\n"
                  "    list(Path(directory).joinpath(ENTRIES).glob('*.json'))\n"
                  "    return (directory / 'ho' 'ld').read_text()\n")
        fixture = {"__name__": "queuekeeper_notify.fixture"}
        exec(compile(source, "fixture.py", "exec"), fixture)
        with watching(self.directory) as found: fixture["read"](self.directory)
        self.assertIn(ADVICE.format(who="queuekeeper_notify.fixture", name="hold", view="views.hold"), found)
        self.assertEqual(built(source, "fixture.py"), [
            ADVICE.format(who="fixture.py:5", name="entries", view="views.entry"),
            ADVICE.format(who="fixture.py:6", name="hold", view="views.hold")])
        # A path put together out of sight of the source is still caught when it is opened.
        hidden = {"__name__": "queuekeeper_dashboard.fixture"}
        exec("def read(directory): return (directory / ''.join(['h', 'old'])).read_text()", hidden)
        with watching(self.directory) as found: hidden["read"](self.directory)
        self.assertEqual(found, [ADVICE.format(who="queuekeeper_dashboard.fixture", name="hold", view="views.hold")])
        # The UI's own state beside the records is its own.
        self.assertEqual(built("CURSOR = 'visibility-notify.json'\ndef path(d): return d / CURSOR\n"), [])
