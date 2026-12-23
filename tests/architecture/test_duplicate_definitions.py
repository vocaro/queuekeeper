"""No test class or test method is defined twice (vocaro/queuekeeper#647): Python keeps the last definition, so the
earlier ones never run, and an edit to one changes nothing.

Two definitions count where one block of a module or a class holds both, so each branch of an if or a try may define
its own, and the parts of a property and the signatures of an overload share a name by design. The source is read, not
imported, under tests/ and any tests folder under plugins/.
"""
import ast
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

ROOT = Path(__file__).resolve().parents[2]


def shares_its_name(node):
    """Whether node's decorator says that another definition of its name stands beside it."""
    return any(isinstance(each, ast.Attribute) and each.attr in ("setter", "getter", "deleter")
               and isinstance(each.value, ast.Name) and each.value.id == node.name
               or isinstance(each, ast.Name) and each.id == "overload"
               or isinstance(each, ast.Attribute) and each.attr == "overload"
               for each in node.decorator_list)


def blocks(statements):
    """statements and every block nested in them, but none of a function's or a class's own."""
    yield statements
    for node in statements:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): continue
        for field, value in ast.iter_fields(node):
            if not isinstance(value, list) or not value: continue
            if isinstance(value[0], ast.stmt): yield from blocks(value)
            # The handlers of a try and the cases of a match each hold a block of their own.
            else:
                for each in value:
                    if isinstance(each, (ast.excepthandler, ast.match_case)): yield from blocks(each.body)


def duplicates(path, source):
    """A line for each test class a module defines twice and each test method a class defines twice."""
    tree, found = ast.parse(source, path), []
    for scope in (tree, *(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))):
        for block in blocks(scope.body):
            defined = {}
            for node in block:
                method = isinstance(scope, ast.ClassDef) and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name.startswith("test")
                if (method or isinstance(node, ast.ClassDef)) and not shares_its_name(node):
                    defined.setdefault(node.name, []).append(node.lineno)
            where = f"class {scope.name}" if isinstance(scope, ast.ClassDef) else "the module"
            found.extend(f"{path}: {where} defines {name} on lines {', '.join(map(str, lines))}; only the last runs"
                         for name, lines in defined.items() if len(lines) > 1)
    return found


class Definitions(unittest.TestCase):
    def test_no_test_class_or_method_is_defined_twice(self):
        # Listed here, not as the module loads, so that a function map runs this for a change to any of them.
        paths = [*(ROOT / "tests").rglob("*.py"), *(ROOT / "plugins").glob("*/tests/**/*.py")]
        found = [line for path in sorted(paths)
                 for line in duplicates(path.relative_to(ROOT).as_posix(), path.read_text())]
        self.assertEqual(found, [], "\n" + "\n".join(found))


# Every line here is named in the control's assertion, by number.
TWICE = """\
class Width(unittest.TestCase):
    def test_waits(self): pass
    def test_waits(self): pass
    async def test_waits(self): pass

class Reach(unittest.TestCase): pass
class Reach(unittest.TestCase): pass

if POSIX:
    class Nested:
        def test_one(self): pass
        def test_one(self): pass
"""

# Each name here is defined twice without either definition being lost.
ONCE_EACH = """\
if POSIX:
    class Reach: pass
else:
    class Reach: pass

try:
    class Loaded: pass
except ImportError:
    class Loaded: pass

class Width:
    if POSIX:
        def test_waits(self): pass
    else:
        def test_waits(self): pass

    @property
    def test_root(self): return self._root

    @test_root.setter
    def test_root(self, value): self._root = value

    @typing.overload
    def test_of(self, value: int): ...

    def test_of(self, value): pass

    def helper(self):
        class Fake: pass
        def test_waits(): pass

class Other:
    def test_waits(self): pass
"""


class Controls(unittest.TestCase):
    def test_a_second_definition_is_named_with_the_first_by_line(self):
        self.assertEqual(duplicates("tests/core/test_fixture.py", TWICE), [
            "tests/core/test_fixture.py: the module defines Reach on lines 6, 7; only the last runs",
            "tests/core/test_fixture.py: class Width defines test_waits on lines 2, 3, 4; only the last runs",
            "tests/core/test_fixture.py: class Nested defines test_one on lines 11, 12; only the last runs"])

    def test_definitions_that_lose_nothing_pass(self):
        self.assertEqual(duplicates("tests/core/test_fixture.py", ONCE_EACH), [])


if __name__ == "__main__":
    unittest.main()
