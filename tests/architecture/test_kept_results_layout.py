"""The core counts a plugin's per-device results through plugins.KEPT_COUNTS, never from the files.

qk run's summary once read qk apple simulator-tests' files itself, by their folder, field names and outcome words
(vocaro/queuekeeper#648). No import check sees that, so the core's sources are read for a path into a folder a plugin
keeps results in."""
import ast
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper_android import emulator_tests
from queuekeeper_apple.simulators import matrix

USES = ("queuekeeper_android", "queuekeeper_apple")

CORE = Path(__file__).resolve().parents[2] / "src/python/queuekeeper"
FOLDERS = (matrix.KEPT, emulator_tests.KEPT)
# The calls whose arguments are a path or parts of one.
PATHS = frozenset({"Path", "PurePath", "joinpath", "join", "open", "glob", "rglob", "with_name"})
ADVICE = "{who} reads a plugin's {folder} folder itself; give the core what it needs through a hook in plugins.py"


def built(source, module="?"):
    """Each place source builds a path into a folder of FOLDERS, in words: a string with a part under one, or one that
    is the folder's name after / or given to a call that takes a path. A docstring may describe the layout."""
    tree = ast.parse(source)
    documentation = {id(node.value) for node in ast.walk(tree)
                     if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    parts = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div): parts |= {id(node.left), id(node.right)}
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in PATHS:
            parts |= {id(argument) for argument in node.args}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in documentation: continue
        found += [ADVICE.format(who=f"{module}:{node.lineno}", folder=folder) for folder in FOLDERS
                  if f"{folder}/" in node.value or node.value == folder and id(node) in parts]
    return sorted(set(found))


class KeptResultsLayout(unittest.TestCase):
    def test_the_core_builds_no_path_into_a_plugins_kept_results(self):
        sources = sorted(CORE.rglob("*.py"))
        self.assertGreater(len(sources), 1)
        self.assertEqual([each for path in sources
                          for each in built(path.read_text(), path.relative_to(CORE.parent).as_posix())], [])

    def test_each_way_of_building_one_is_caught_and_a_commands_name_is_not(self):
        for source in ('found = results.rglob("simulator-tests/*.json")',
                       'found = results / "simulator-tests" / name',
                       'found = results.joinpath("emulator-tests")',
                       'PATTERN = "simulator-tests/{kind}.json"'):
            with self.subTest(source):
                self.assertEqual(len(built(source)), 1)
        self.assertEqual(built('"""Reads simulator-tests/KIND.json."""\nif action == "simulator-tests": pass\n'
                               'TYPES = ("simulator-tests", "simulator-pool")\n'), [])
