"""No module name a project may import goes unnoticed: the change that moves or removes one takes it out of the
inventory (vocaro/queuekeeper#103; the developer guide's "Moving a module")."""
import json
from pathlib import Path
import sys
import unittest

import host_isolation  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import module_inventory  # noqa: E402 -- the normalization tools/release.py shares
from module_inventory import GUIDE, differences  # noqa: E402

WORKSPACE = json.loads((ROOT / module_inventory.WORKSPACE).read_text())
PACKAGES = {name: ROOT / source for name, source in module_inventory.sources(WORKSPACE).items()}
NAMES = ROOT / module_inventory.NAMES


def modules():
    """Each module of the core and the plugins, as the files are on disk."""
    return module_inventory.modules((path.relative_to(ROOT).as_posix() for base in set(PACKAGES.values())
                                     for path in base.rglob("*.py")), WORKSPACE)


class ModuleNames(unittest.TestCase):
    def setUp(self):
        self.names = json.loads(NAMES.read_text())

    def test_every_listed_module_name_is_still_there(self):
        self.assertEqual(differences(modules(), self.names["modules"]), [])

    def test_the_list_is_sorted(self):
        self.assertEqual(self.names["modules"], sorted(self.names["modules"]))


class Controls(unittest.TestCase):
    def test_a_listed_module_that_is_gone_is_reported_and_one_not_yet_listed_is_not(self):
        found = differences({"queuekeeper.cli", "queuekeeper.new"}, ["queuekeeper.cli", "queuekeeper.old"])
        self.assertEqual(len(found), 1)
        self.assertIn("queuekeeper.old is gone", found[0])
        self.assertIn(GUIDE, found[0])


if __name__ == "__main__":
    unittest.main()
