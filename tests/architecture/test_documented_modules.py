"""Every `python3 -m` command the documentation gives for a Queuekeeper module runs a module that is there, and the
module inventory holds its name, so that a move leaves a forwarder (vocaro/queuekeeper#606)."""
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
sys.path.insert(0, str(ROOT / "tools"))
import host_isolation  # noqa: F401,E402 -- first, as every test module
import module_inventory  # noqa: E402
from queuekeeper import config  # noqa: E402

# The documents a reader copies commands from. CHANGELOG.md records what past releases did, so it is not one.
DOCUMENTS = ("README.md", "CONTRIBUTING.md", "AGENTS.md", "doc/*.md", "plugins/*/src/*/README.md")
LANE = "documented-modules"
# `python3 -m NAME`, with interpreter options and line breaks between, and the `"-m", "NAME"` of a JSON argument list.
INVOCATION = re.compile(r'(?:\bpython[0-9.]*(?:[\s\\]+-[A-Za-z]+)*[\s\\]+-m[\s\\]+|"-m",\s*")([\w.<>{}*…-]+)')
# A name of Queuekeeper's own. A placeholder (NAME, <module>, queuekeeper_apple.…) and another package's do not match.
OWN = re.compile(r"queuekeeper(_[a-z0-9_]+)?(\.[a-z_][a-z0-9_]*)*")


def invocations(text):
    """Each Queuekeeper module a document's commands run, with the line that names it."""
    found = []
    for match in INVOCATION.finditer(text):
        name = match.group(1).removesuffix(".")  # The period that ends a sentence; an ellipsis leaves two.
        if OWN.fullmatch(name): found.append((text.count("\n", 0, match.start(1)) + 1, name))
    return found


def documents(root):
    return sorted(path.relative_to(root).as_posix() for pattern in DOCUMENTS for path in root.glob(pattern))


def runs(folder):
    """Whether `python3 -m` can run the module whose path, without .py, is folder."""
    if folder.is_dir(): return (folder / "__main__.py").is_file()
    path = folder.with_suffix(".py")
    if not path.is_file(): return False
    source = path.read_text()
    return folder.name == "__main__" or bool(
        re.search(r"^(if __name__ == .__main__.:|forwarding\.forward\(__name__,)", source, re.M))


def problems(root):
    """Each documented command that does not run or whose module the inventory does not hold, as a line that says
    what to do."""
    packages = module_inventory.sources(json.loads((root / module_inventory.WORKSPACE).read_text()))
    names = json.loads((root / module_inventory.NAMES).read_text())
    held = set(names["modules"]) | set(names["forwarded"])
    found = []
    for document in documents(root):
        for line, name in invocations((root / document).read_text()):
            where = f"{document}:{line}: `python3 -m {name}`"
            owner = name.partition(".")[0]
            if owner not in packages or not runs(root / packages[owner] / Path(*name.split("."))):
                found.append(f"{where} runs no module: give the command's current name, or leave a forwarder at this "
                             f"one ({module_inventory.GUIDE})")
            elif name not in held:
                found.append(f"{where} is not in {module_inventory.NAMES}: add it under modules, so that a move "
                             f"leaves a forwarder ({module_inventory.GUIDE})")
    return found


class DocumentedModules(unittest.TestCase):
    def test_every_documented_module_command_runs_a_listed_module(self):
        found = {name for document in documents(ROOT) for _, name in invocations((ROOT / document).read_text())}
        # The two commands vocaro/queuekeeper#606 names: the extraction must see them.
        self.assertLessEqual({"queuekeeper_mac_desktop.tart_desktop_service", "queuekeeper_mac_desktop.tart_picker"},
                             found)
        self.assertEqual(problems(ROOT), [])

    def test_placeholders_and_other_packages_are_ignored(self):
        text = ("Run `python3 -m unittest`, `python -m http.server`, `python3 -m NAME`, `python3 -m OLD`,\n"
                "`python3 -m queuekeeper_apple.<name>`, `python3 -m queuekeeper_apple.…`, `python3 -m queuekeeper...`, `python3 -m queuekeeper_NAME`,\n"
                "`git commit -m queuekeeper` and `python3 -m other.queuekeeper`.\n")
        self.assertEqual(invocations(text), [])

    def test_each_way_of_writing_a_command_is_read(self):
        text = ('python3 -m queuekeeper_a.one \\\n  "$x"\nPYTHONPATH=x python3 -S -m queuekeeper.two, and `python -m\n'
                'queuekeeper_a.three`.\n["python3", "-m", "queuekeeper_a"]\npython3 -m \\\n  queuekeeper.four\n')
        self.assertEqual(invocations(text), [(1, "queuekeeper_a.one"), (3, "queuekeeper.two"),
                                             (4, "queuekeeper_a.three"), (5, "queuekeeper_a"), (7, "queuekeeper.four")])

    def test_a_command_that_runs_nothing_or_is_unlisted_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "src/python/queuekeeper"
            (package / "tool").mkdir(parents=True)
            (root / "doc").mkdir()
            (root / "tests/architecture").mkdir(parents=True)
            (root / module_inventory.WORKSPACE).write_text("{}")
            (package / "runs.py").write_text('if __name__ == "__main__":\n    pass\n')
            (package / "quiet.py").write_text("WORD = 1\n")
            (package / "tool/__init__.py").write_text("")
            (root / module_inventory.NAMES).write_text(json.dumps({"modules": ["queuekeeper.quiet"], "forwarded": {}}))
            (root / "doc/guide.md").write_text("".join(f"python3 -m {name}\n" for name in (
                "queuekeeper.runs", "queuekeeper.quiet", "queuekeeper.gone", "queuekeeper.tool", "queuekeeper_gone")))
            found = problems(root)
            self.assertEqual([line.split(" ", 4)[3].rstrip("`") for line in found],
                             ["queuekeeper.runs", "queuekeeper.quiet", "queuekeeper.gone", "queuekeeper.tool",
                              "queuekeeper_gone"])
            self.assertIn("is not in tests/architecture/module_names.json: add it", found[0])
            for line in found[1:]: self.assertIn("runs no module", line)
            (package / "tool/__main__.py").write_text("")
            (root / module_inventory.NAMES).write_text(json.dumps(
                {"modules": ["queuekeeper.runs", "queuekeeper.tool"], "forwarded": {}}))
            (root / "doc/guide.md").write_text("python3 -m queuekeeper.runs\npython3 -m queuekeeper.tool\n")
            self.assertEqual(problems(root), [])

    def test_a_docs_only_change_to_a_document_runs_this_module(self):
        # A docs-only landing skips the gate; a changed command must still be checked (vocaro/queuekeeper#147).
        # One with no command yet is named too: the change that adds its first must be checked. A new document is
        # held to this once it gives one. A document queue.unread does not take runs the gate, which runs this module.
        project = config.load(ROOT)
        given = [name for name in documents(ROOT)
                 if config.unread(project, name) and invocations((ROOT / name).read_text())]
        self.assertIn("doc/isolation_operator_guide.md", given)
        named = {"README.md", "AGENTS.md", "CONTRIBUTING.md", "doc/user_guide.md", "doc/developer_guide.md",
                 "doc/isolation_qualification.md", "doc/related_tools.md"}
        for name in named | set(given):
            with self.subTest(name=name):
                self.assertIn(LANE, config.unread_named(project, [name]))
        self.assertIn(__name__.rpartition(".")[2], " ".join(project["lanes"][LANE]["command"]))


if __name__ == "__main__":
    unittest.main()
