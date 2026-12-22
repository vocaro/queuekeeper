"""Only tart_probe says what a strict Tart guest's probe must answer (vocaro/queuekeeper#613).

Qualification (tart_baseline) and execution (tart_attempt) each probe the guest and ask it for the standard.
"""
import host_isolation  # noqa: F401 -- first, as every test module

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "plugins/mac-desktop/src/queuekeeper_mac_desktop"
OWNER = PACKAGE + "/tart_probe.py"
PHASES = (PACKAGE + "/tart_baseline.py", PACKAGE + "/tart_attempt.py")
# Fields only the expected answer sets. Each phase's copy of the contract had all of them.
FIELDS = {"hostShares", "personalAccounts", "reusableSigningKeys"}


def copies(path, source):
    """Each place in source, the file at path, that states an expected probe field itself."""
    if path == OWNER: return []
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict): names = [key.value for key in node.keys if isinstance(key, ast.Constant)]
        elif isinstance(node, ast.keyword): names = [node.arg]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            names = [getattr(node.slice, "value", None)]
        else: continue
        found += [f"{path}:{node.lineno}: states the expected probe field {name} again; take the whole answer from "
                  "tart_probe.expected_fields and compare it with tart_probe.meets"
                  for name in names if isinstance(name, str) and name in FIELDS]
    return found


def unused(path, source):
    """The parts of the contract that source, a phase at path, does not call."""
    called = {node.func.attr for node in ast.walk(ast.parse(source))
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and getattr(node.func.value, "id", None) == "tart_probe"}
    return [f"{path}: does not call tart_probe.{name}; both phases hold a guest to the same answer"
            for name in ("expected_fields", "meets") if name not in called]


class TartProbeContract(unittest.TestCase):
    def test_no_module_states_the_expected_answer_again(self):
        paths = sorted((ROOT / PACKAGE).rglob("*.py"))
        relative = [path.relative_to(ROOT).as_posix() for path in paths]
        self.assertIn(OWNER, relative)
        self.assertEqual([found for path, name in zip(paths, relative)
                          for found in copies(name, path.read_text(encoding="utf-8"))], [])

    def test_both_phases_take_the_answer_from_the_contract(self):
        self.assertEqual([found for name in PHASES
                          for found in unused(name, (ROOT / name).read_text(encoding="utf-8"))], [])

    def test_the_contract_reads_nothing_and_runs_nothing(self):
        # tart_host's digest of canonical JSON is the one thing it takes.
        imports = [ast.unparse(node) for node in ast.walk(ast.parse((ROOT / OWNER).read_text(encoding="utf-8")))
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(imports, ["from . import tart_host as tart"],
                         "tart_probe only compares what a phase hands it; observe in the phase and pass the value in")

    def test_a_phase_with_its_own_copy_is_named_with_the_alternative(self):
        phase = PHASES[1]
        for source in ('expected = {"runnerVersion": v, "hostShares": False}',
                       "expected.update(recipe, personalAccounts=False)",
                       'expected["reusableSigningKeys"] = False'):
            with self.subTest(source=source):
                [message] = copies(phase, source)
                self.assertIn(phase + ":1", message)
                self.assertIn("tart_probe.expected_fields", message)
        self.assertEqual(copies(phase, 'observed["personalAccounts"]\nfields = {"testIdentity"}'), [])
        self.assertEqual(copies(OWNER, 'expected = {"hostShares": False}'), [])
        [message] = unused(phase, "tart_probe.expected_fields(recipe, network=network)")
        self.assertIn("tart_probe.meets", message)


if __name__ == "__main__":
    unittest.main()
