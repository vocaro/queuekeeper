"""Placement's decisions cannot initiate SSH, send a tree, take a slot or run a probe (vocaro/queuekeeper#627):
queuekeeper.placement decides from what it is given, so it imports only the names listed here, none of which does."""
import ast
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

PLACEMENT = "src/python/queuekeeper/placement.py"
ROOT = Path(__file__).resolve().parents[2]
# Constants and functions that only compute, by the module each comes from, relative ones as placement writes them.
ALLOWED = {
    "dataclasses": {"dataclass", "field"},
    ".config": {"lane_width", "needed_labels"},
    ".farm": {"ACTIVE"},
    ".offload_host": {"KINDS", "STRICT_MODE", "environment_doctor_detail", "environment_mode", "screen_line"},
    ".resources": {"BUSY", "judged", "limit_source", "limit_words"},
    ".slot_sources": {"ENVIRONMENT_WIDTH", "LANE_WIDTH", "WHOLE_HOST_LANE", "beside", "words"},
}
# Builtins that would reach a module or a file without an import of it.
REACHING = {"__import__", "__builtins__", "breakpoint", "compile", "eval", "exec", "getattr", "globals", "input",
            "open", "vars"}
INSTEAD = ("have remote collect it and pass the result in as an argument, or add a name that only computes to "
           "ALLOWED")


def violations(source):
    """Each way source, placement's text, could reach SSH, a transfer, a slot or a probe."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [f"{PLACEMENT}:{node.lineno}: import {alias.name} gives the whole module; {INSTEAD}"
                      for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            found += [f"{PLACEMENT}:{node.lineno}: from {module} import {alias.name} is not listed as computing only; "
                      f"{INSTEAD}" for alias in node.names if alias.name not in ALLOWED.get(module, ())]
        elif isinstance(node, ast.Name) and node.id in REACHING:
            found.append(f"{PLACEMENT}:{node.lineno}: {node.id} reaches past the imports; {INSTEAD}")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            found.append(f"{PLACEMENT}:{node.lineno}: .{node.attr} reaches past the imports; {INSTEAD}")
    return found


class PlacementBoundary(unittest.TestCase):
    def test_placement_reaches_nothing(self):
        self.assertEqual(violations((ROOT / PLACEMENT).read_text(encoding="utf-8")), [])

    def test_each_way_out_is_named_with_the_alternative(self):
        for source, named in (("import subprocess", "subprocess"), ("from . import remote", "remote"),
                              ("from .remote import ssh", "ssh"), ("from .resources import Admission", "Admission"),
                              ("from .offload_host import capacity", "capacity"),
                              ("def decide():\n    from .remote import send", "send"),
                              ("__import__('socket')", "__import__"), ("open('/dev/null')", "open"),
                              ("judged.__globals__", "__globals__")):
            with self.subTest(source=source):
                [message] = violations(source)
                self.assertIn(PLACEMENT, message)
                self.assertIn(named, message)
                self.assertIn("pass the result in", message)


if __name__ == "__main__":
    unittest.main()
