"""Every module name a project may import stays importable: a module that moves leaves a forwarder at its old name
(vocaro/queuekeeper#103; the developer guide's "Moving a module")."""
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import module_inventory  # noqa: E402 -- the normalization tools/release.py shares
from module_inventory import GUIDE, differences  # noqa: E402

WORKSPACE = json.loads((ROOT / module_inventory.WORKSPACE).read_text())
PACKAGES = {name: ROOT / source for name, source in module_inventory.sources(WORKSPACE).items()}
NAMES = ROOT / module_inventory.NAMES
# Run from a script, so that the warning can be checked to name the importer. argv[1] is the forwarded map.
PROBE = '''import importlib, json, sys, warnings
from unittest import mock
for old, entry in json.loads(sys.argv[1]).items():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        module = __import__(old, fromlist=["_"])  # As an import statement does, so the warning names this file.
    assert module is importlib.import_module(entry["to"]), old
    parent, _, leaf = old.rpartition(".")
    assert getattr(importlib.import_module(parent), leaf) is module, old
    assert any(w.category is DeprecationWarning and entry["to"] in str(w.message) and w.filename == __file__
               for w in caught), (old, [str(w.message) for w in caught])
    name = next(n for n in vars(module) if not n.startswith("_"))
    with mock.patch(old + "." + name, "patched"):
        assert getattr(module, name) == "patched", old
'''


def modules():
    """Each module of the core and the plugins, as the files are on disk."""
    return module_inventory.modules((path.relative_to(ROOT).as_posix() for base in set(PACKAGES.values())
                                     for path in base.rglob("*.py")), WORKSPACE)


def probe(forwarded, packages, directory):
    """Run PROBE on the forwarders forwarded names, importing from packages."""
    script = Path(directory) / "probe.py"
    script.write_text(PROBE)
    return subprocess.run([sys.executable, "-S", str(script), json.dumps(forwarded)], cwd=directory,
                          capture_output=True, text=True, timeout=host_isolation.stretched(60),
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, packages))})


def kept_three_months(entry):
    """Whether a forwarder stays for the three months the migration policy gives its consumers."""
    moved, until = date.fromisoformat(entry["moved"]), date.fromisoformat(entry["until"])
    years, month = divmod(moved.month + 2, 12)
    return (until.year, until.month, until.day) >= (moved.year + years, month + 1, moved.day)


class ModuleNames(unittest.TestCase):
    def setUp(self):
        self.names = json.loads(NAMES.read_text())

    def test_every_listed_module_name_is_still_there(self):
        self.assertEqual(differences(modules(), self.names["modules"], self.names["forwarded"]), [])

    def test_the_list_is_sorted(self):
        self.assertEqual(self.names["modules"], sorted(self.names["modules"]))

    def test_each_forwarder_names_its_module_and_its_dates(self):
        for old, entry in self.names["forwarded"].items():
            with self.subTest(old=old):
                self.assertIn(entry["to"], self.names["modules"])
                self.assertTrue(kept_three_months(entry), f"{old} must forward for three months ({GUIDE})")
                source = (PACKAGES[old.split(".")[0]] / Path(*old.split("."))).with_suffix(".py").read_text()
                self.assertIn(f'forwarding.forward(__name__, "{entry["to"]}", moved="{entry["moved"]}", '
                              f'until="{entry["until"]}")', source)

    def test_each_forwarder_is_its_new_module_and_warns(self):
        with tempfile.TemporaryDirectory() as directory:
            done = probe(self.names["forwarded"], set(PACKAGES.values()), directory)
        self.assertEqual(done.returncode, 0, done.stderr)


class Controls(unittest.TestCase):
    def test_a_module_gone_without_a_forwarder_is_reported_and_one_not_yet_listed_is_not(self):
        found = differences({"queuekeeper.cli", "queuekeeper.new"}, ["queuekeeper.cli", "queuekeeper.old"], {})
        self.assertEqual(len(found), 1)
        self.assertIn("queuekeeper.old is gone with no forwarder", found[0])
        self.assertIn(GUIDE, found[0])

    def test_a_forwarder_that_is_there_is_not_reported(self):
        self.assertEqual(differences({"queuekeeper.new", "queuekeeper.old"}, ["queuekeeper.new"],
                                     {"queuekeeper.old": {"to": "queuekeeper.new"}}), [])

    def test_a_forwarder_for_less_than_three_months_is_refused(self):
        self.assertTrue(kept_three_months({"moved": "2026-11-18", "until": "2027-02-18"}))
        self.assertFalse(kept_three_months({"moved": "2026-11-18", "until": "2027-02-17"}))


class ForwarderFixture(unittest.TestCase):
    """A package of its own with a moved module, so that each thing a forwarder promises is shown to be checked."""
    ENTRY = {"fixture_pkg.old": {"to": "fixture_pkg.new"}}

    def setUp(self):
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        package = self.base / "fixture_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "new.py").write_text('import sys\nWORD = "new"\n'
                                        'if __name__ == "__main__": print("ran", WORD, *sys.argv[1:])\n')
        self.old = package / "old.py"
        self.old.write_text('from queuekeeper import forwarding\n'
                            'forwarding.forward(__name__, "fixture_pkg.new", moved="2026-11-18", until="2027-02-18")\n')
        self.packages = [self.base, PACKAGES["queuekeeper"]]

    def test_the_forwarder_is_its_new_module_warns_and_takes_patches(self):
        done = probe(self.ENTRY, self.packages, self.base)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_copy_of_the_new_modules_names_is_not_a_forwarder(self):
        self.old.write_text("from fixture_pkg.new import *\n")
        done = probe(self.ENTRY, self.packages, self.base)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("AssertionError: fixture_pkg.old", done.stderr)

    def test_the_old_name_runs_the_new_module_as_a_command_and_warns(self):
        done = subprocess.run([sys.executable, "-S", "-W", "default::DeprecationWarning", "-m", "fixture_pkg.old",
                               "check"], cwd=self.base, capture_output=True, text=True,
                              timeout=host_isolation.stretched(60),
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, self.packages))})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "ran new check\n")
        self.assertIn("DeprecationWarning: fixture_pkg.old moved to fixture_pkg.new", done.stderr)


if __name__ == "__main__":
    unittest.main()
