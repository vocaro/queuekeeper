"""The desktop VM's own check, scripts/desktop-vm-smoke, without a VM: nothing here types anywhere."""
import host_isolation  # noqa: F401 -- first, as every test module

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def smoke():
    loader = SourceFileLoader("desktop_vm_smoke", str(ROOT / "scripts/desktop-vm-smoke"))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    with patch("sys.dont_write_bytecode", True):
        loader.exec_module(module)
    return module


class Smoke(unittest.TestCase):
    def test_it_presses_no_key_outside_a_vm(self):
        module = smoke()
        result = unittest.TestResult()
        with patch.object(module, "in_a_vm", return_value=False), patch.object(module, "post") as post:
            # A loader of its own: the runner's default one keeps only the tests the run names.
            unittest.TestLoader().loadTestsFromTestCase(module.Typing).run(result)
        self.assertEqual(result.testsRun, 2)
        self.assertEqual(len(result.failures), 2, result.errors)
        self.assertIn("qk run desktop-vm-smoke", result.failures[0][1])
        post.assert_not_called()

    def test_text_survives_the_trip_through_the_system_s_strings(self):
        module = smoke()
        for text in ("", module.TEXT, "caf\u00e9 \U0001f319"):
            with self.subTest(text=text):
                self.assertEqual(module.string(module.text_new(None, text.encode(), module.UTF8)), text)

    def test_the_lane_is_opt_in_and_never_in_the_gate(self):
        config = json.loads((ROOT / "queuekeeper.json").read_text())
        lane = config["lanes"]["desktop-vm-smoke"]
        self.assertEqual(lane["command"][:2], ["python3", "scripts/desktop-vm-smoke"])
        self.assertEqual(lane["isolation"]["kind"], "clean-vm")
        self.assertNotIn("desktop-vm-smoke", config.get("queue", {}).get("lanes", ["gate"]))
        self.assertEqual(config["testLanes"]["selects"]["desktop-vm-smoke"], [])


if __name__ == "__main__":
    unittest.main()
