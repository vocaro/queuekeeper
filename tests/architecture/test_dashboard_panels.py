"""Queue and Farm know nothing of each other, and the readings' cache has one owner (vocaro/queuekeeper#618)."""
import ast
from pathlib import Path
import unittest

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
# The dashboard's own modules, then those every dashboard shares, which come first where both have a name.
PACKAGES = ("plugins/visibility-dashboard/src/queuekeeper_dashboard", "plugins/sections/src/queuekeeper_sections")
# Each module and the panels it may not import: Queue and Farm not each other, and what both draw from, none.
BARRED = {"panels/queue.py": {"farm"}, "panels/farm.py": {"queue"}, "queue.py": {"farm"}, "farm.py": {"queue"}, "flow.py": {"farm", "queue"},
          "sources.py": {"farm", "queue"}}
OWNER = "sources.py"
SOURCE = frozenset({"fleet", "findings", "unasked"})


def violations(path, source):
    """Each way source, the module at path within its package, reaches what is not its own."""
    found = []
    barred = BARRED.get(path, set())
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.ImportFrom):
            names = [*(node.module or "").split("."), *(alias.name for alias in node.names)]
        elif isinstance(node, ast.Import):
            names = [part for alias in node.names for part in alias.name.split(".")]
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in ("load", "import_module"):
            names = [part for argument in node.args if isinstance(argument, ast.Constant) for part in str(argument.value).split(".")]
        elif isinstance(node, ast.Attribute) and path != OWNER and node.attr not in SOURCE:
            holder = getattr(node.value, "attr", getattr(node.value, "id", None))
            if holder in ("LIVE", "source"):
                found.append(f"{path}:{node.lineno}: {holder}.{node.attr} is the readings' own; ask the source for "
                             "fleet() or findings(repository), or add an operation to sources")
        for name in sorted(barred.intersection(names)):
            found.append(f"{path}:{node.lineno}: reaches the {name} panel; draw from flow (the shared projection) "
                         "or sources (the readings) instead")
    return found


class DashboardPanels(unittest.TestCase):
    def test_no_module_reaches_across_the_boundary(self):
        modules = {path.relative_to(ROOT / folder).as_posix(): path for folder in PACKAGES
                   for path in (ROOT / folder).rglob("*.py")}
        self.assertLessEqual(set(BARRED), set(modules))
        self.assertEqual([found for name, path in sorted(modules.items())
                          for found in violations(name, path.read_text(encoding="utf-8"))], [])

    def test_a_crossing_is_named_with_the_alternative(self):
        for path, source in (("panels/queue.py", 'farm = load("farm")'), ("panels/queue.py", "from . import farm"),
                             ("panels/farm.py", "from .queue import view"), ("panels/farm.py", 'queue = load("queue")'),
                             ("panels/farm.py", "import queuekeeper_dashboard.panels.queue"),
                             ("flow.py", "from .panels import queue")):
            with self.subTest(source=source):
                [message] = violations(path, source)
                self.assertIn(path + ":1", message)
                self.assertIn("flow (the shared projection)", message)
        for source in ("sources.LIVE._state.clear()", "with source._lock: pass"):
            with self.subTest(source=source):
                [message] = violations("panels/farm.py", source)
                self.assertIn("fleet() or findings(repository)", message)
        self.assertEqual(violations("panels/queue.py", 'home = load("home"); sources.LIVE.fleet(); source.unasked'), [])
        self.assertEqual(violations("sources.py", "LIVE._state"), [])


if __name__ == "__main__":
    unittest.main()
