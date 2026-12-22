"""What one look at a failed gate found is returned to the decision that uses it (failure_evidence.Evidence), never
left in the worker's attributes for a later call to read, and the decisions on it run nothing
(vocaro/queuekeeper#625; the developer guide's "Flakes, blame and bisecting")."""
import ast
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

SOURCE = Path(__file__).resolve().parents[2] / "src/python/queuekeeper"
# The attributes that once handed one rerun's findings to the decision after it.
HANDOFFS = {"confirmed", "refused", "added", "dropped", "voided", "regate", "repeated", "passed_alone",
            "rerun_withdrawn", "unblamed"}
# All that the decisions may import: anything else could run a command, read the queue or keep state.
PURE_IMPORTS = {"dataclasses"}


def handoffs(source):
    """A line for each place source sets one of those names as an attribute, of whatever object and through whatever
    chain, or by setattr with the name written out. It does not tell classes apart, so it reads merge_queue.py alone,
    where no class has a field of these names; an Evidence gets them from its constructor."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store): name = node.attr
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr"
              and len(node.args) == 3 and isinstance(node.args[1], ast.Constant)): name = node.args[1].value
        else: continue
        if name in HANDOFFS:
            found.append(f"line {node.lineno}: {name} keeps one attempt's finding on an object: return it in a "
                         "failure_evidence.Evidence and pass that to the decision that reads it")
    return found


def impure(source):
    """A line for each module source imports that a decision on supplied facts has no use for."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import): names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom): names = ["." * node.level + (node.module or "")]
        else: continue
        found += [f"line {node.lineno}: failure_evidence imports {name}: collect the fact in merge_queue.Worker and "
                  "pass it in" for name in names if name not in PURE_IMPORTS]
    return found


class Boundary(unittest.TestCase):
    def test_no_worker_attribute_carries_evidence_between_calls(self):
        self.assertEqual(handoffs((SOURCE / "merge_queue.py").read_text()), [])

    def test_the_decisions_import_nothing_that_could_act(self):
        self.assertEqual(impure((SOURCE / "failure_evidence.py").read_text()), [])

    def test_each_check_fails_when_violated(self):
        for source, name in (("self.confirmed = 1", "confirmed"), ("runner.voided, x = 2, 3", "voided"),
                             ("self.worker.refused = None", "refused"), ('setattr(runner, "regate", True)', "regate")):
            with self.subTest(source=source):
                [said] = handoffs(source)
                self.assertIn(name, said)
                self.assertIn("failure_evidence.Evidence", said)
        self.assertEqual(handoffs('self.found = Evidence(); setattr(runner, name, 1); x = runner.voided'), [])
        said = impure("from . import processes\nimport subprocess\n")
        self.assertEqual(len(said), 2)
        self.assertIn("pass it in", said[0])


if __name__ == "__main__":
    unittest.main()
