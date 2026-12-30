"""Admission does not depend on the reporting module, and reporting cannot take locks, start processes or reach
another Mac (vocaro/queuekeeper#628).

resources holds both admission and the commands that read the logs and print, so admission's side is what
Admission and heavy_slot reach through resources' own names: none of those may load admission_reporting."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest

import host_isolation  # private host state

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "src/python/queuekeeper"
REPORTING = "admission_reporting"
ROOTS = ("Admission", "heavy_slot")
# The standard modules a calculation needs, and the core modules it reads, which need no other.
ALLOWED = {"collections", "datetime", "re", ".backfill", ".slot_sources"}
ALLOWED_BEHIND = {"backfill": {"collections"}, "slot_sources": set()}
# Built-ins that would get around the list of imports.
REACHES = {"__import__", "eval", "exec", "compile", "open", "globals", "vars"}
# What no import of the reporting module may bring with it.
ABSENT = ("fcntl", "subprocess", "socket", "multiprocessing", "queuekeeper.resources", "queuekeeper.remote",
          "queuekeeper.offload_host", "queuekeeper.processes")


def imports(tree):
    """The modules an import statement anywhere in tree names; a relative one begins with its dots."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import): found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (node.module or "")
            if node.module: found.add(prefix)
            else: found.update(prefix + alias.name for alias in node.names)
            # `from queuekeeper import x` and `from . import x` name x itself.
            if prefix in ("queuekeeper", "."):
                found.update(f"{prefix.rstrip('.')}.{alias.name}" for alias in node.names)
    return found


def names_reporting(node):
    """Whether node names the reporting module, in an import or a string given to an importer."""
    if any(REPORTING in name for name in imports(node)): return True
    return any(isinstance(each, ast.Constant) and each.value in (REPORTING, f"queuekeeper.{REPORTING}")
               for each in ast.walk(node))


def admission_reaches(source):
    """Each way what Admission and heavy_slot reach in resources' source depends on the reporting module."""
    tree = ast.parse(source)
    defined, forwarded, found = {}, set(), []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)): defined[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name): defined[target.id] = node
            if any(isinstance(target, ast.Name) and target.id == "_REPORTED" for target in node.targets):
                forwarded = {each.value for each in ast.walk(node.value) if isinstance(each, ast.Constant)}
        if not isinstance(node, (ast.FunctionDef, ast.ClassDef)) and names_reporting(node) \
                and not isinstance(node, (ast.Expr, ast.Assign)):
            found.append(f"resources imports {REPORTING} as it loads (line {node.lineno}): import it in "
                         "resources._reporting, which only a report calls")
    seen, waiting = set(), [(root, root) for root in ROOTS if root in defined]
    while waiting:
        name, path = waiting.pop()
        if name in seen: continue
        seen.add(name)
        node = defined[name]
        if names_reporting(node) or name == "_reporting":
            found.append(f"admission reaches {REPORTING} by {path}: keep what admission needs in resources, or in "
                         "a module of its own that reporting also reads")
        for each in ast.walk(node):
            if not isinstance(each, ast.Name): continue
            if each.id in defined: waiting.append((each.id, f"{path} -> {each.id}"))
            elif each.id in forwarded:
                found.append(f"admission reaches {REPORTING} by {path} -> {each.id}, a name resources forwards there")
    return sorted(found)


def other_importers(sources):
    """Each core module but resources that names the reporting module, sources being {module: source}."""
    return [f"{name} names {REPORTING}: call resources' functions, which read the logs and print, or move the "
            "module's one caller there" for name, source in sorted(sources.items())
            if name not in ("resources", REPORTING) and names_reporting(ast.parse(source))]


def reporting_reaches(source, allowed=ALLOWED):
    """Each import or built-in in a reporting module's source that could let it lock, start a process or reach
    another Mac."""
    tree = ast.parse(source)
    found = [f"it imports {name}: take what it gives as an argument, as CapacityRules does, and leave the caller "
             "to read and observe" for name in sorted(imports(tree) - allowed)]
    found.extend(f"it uses {name}: a calculation is given its input" for name in
                 sorted({each.id for each in ast.walk(tree) if isinstance(each, ast.Name)} & REACHES))
    return found


class AdmissionReporting(unittest.TestCase):
    def test_admission_does_not_reach_the_reporting_module(self):
        self.assertEqual(admission_reaches((CORE / "resources.py").read_text()), [])
        sources = {path.relative_to(CORE).with_suffix("").as_posix(): path.read_text() for path in CORE.rglob("*.py")}
        self.assertEqual(other_importers(sources), [])

    def test_admitting_work_loads_no_reporting_module(self):
        # What the modules admission calls import, which resources' own source cannot show.
        program = ("import sys\n"
                   "from queuekeeper import resources\n"
                   "with resources.heavy_slot('an architecture check', timeout=60): pass\n"
                   f"sys.exit('queuekeeper.{REPORTING}' in sys.modules)\n")
        run = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True,
                             timeout=host_isolation.stretched(120), env=host_environment())
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_reporting_cannot_lock_start_processes_or_reach_another_mac(self):
        self.assertEqual(reporting_reaches((CORE / f"{REPORTING}.py").read_text()), [])
        for name, allowed in ALLOWED_BEHIND.items():
            self.assertEqual(reporting_reaches((CORE / f"{name}.py").read_text(), allowed), [], name)

    def test_importing_reporting_brings_no_lock_process_or_network_module(self):
        self.assertEqual(brought(f"queuekeeper.{REPORTING}"), [])
        # The same reading of a module that does lock and start processes.
        self.assertLessEqual({"fcntl", "subprocess"}, set(brought("queuekeeper.resources")))

    def test_a_dependency_of_admission_on_reporting_is_found(self):
        for source, said in [
                ("from . import admission_reporting\n", "imports admission_reporting as it loads"),
                ("class Admission:\n def run(self):\n  from queuekeeper import admission_reporting\n",
                 "by Admission"),
                ("def said():\n return _reporting().duration(1)\ndef _reporting(): pass\n"
                 "class Admission:\n def run(self):\n  said()\n", "Admission -> said -> _reporting"),
                ("_REPORTED = frozenset({'placed'})\ndef heavy_slot():\n placed({})\n", "heavy_slot -> placed")]:
            with self.subTest(source=source):
                self.assertIn(said, "\n".join(admission_reaches(source)))
        self.assertIn("cli names", other_importers({"cli": "from queuekeeper import admission_reporting\n"})[0])

    def test_reporting_that_could_lock_start_or_reach_is_found(self):
        for source, said in [("import fcntl\n", "imports fcntl"), ("import subprocess\n", "imports subprocess"),
                             ("def f():\n from . import remote\n", "imports .remote"),
                             ("from queuekeeper import resources\n", "imports queuekeeper.resources"),
                             ("open('lock')\n", "uses open"), ("__import__('socket')\n", "uses __import__")]:
            with self.subTest(source=source):
                self.assertIn(said, "\n".join(reporting_reaches(source)))


def brought(module):
    """Which of ABSENT importing module loads, over what the queuekeeper package alone loads: its version reads a
    file with pathlib, which imports fcntl."""
    program = ("import sys\n"
               "import queuekeeper\n"
               f"for name in {ABSENT!r}: sys.modules.pop(name, None)\n"
               f"import {module}\n"
               f"print(*[name for name in {ABSENT!r} if name in sys.modules])\n")
    run = subprocess.run([sys.executable, "-S", "-c", program], capture_output=True, text=True,
                         timeout=host_isolation.stretched(60), env=host_environment())
    if run.returncode: raise AssertionError(run.stderr)
    return run.stdout.split()


def host_environment():
    """This process's environment, whose admission namespace is private, with the checkout's core on the path."""
    paths = [str(ROOT / "src/python"), os.environ.get("PYTHONPATH")]
    return {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, paths))}


if __name__ == "__main__":
    unittest.main()
