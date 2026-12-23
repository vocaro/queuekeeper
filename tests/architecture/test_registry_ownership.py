"""Only the host program writes its environment journal (vocaro/queuekeeper#612)."""
import ast
from pathlib import Path
import unittest

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
HOST = "src/python/queuekeeper/offload_host.py"
# EnvironmentRegistry's writers that are not its public interface.
CONTEXT = "_changing"
# A plugin also gets no writable view of the journal, and none of the core's own reservation and attempt writers.
PROVIDER = frozenset({CONTEXT, "changing", "_reserve", "reserve_admitted", "_finish", "transition_attempt"})


def violations(path, source):
    """Each use in source, the file at path from the repository root, of a journal writer it may not use."""
    if path == HOST: return []
    plugin = path.startswith("plugins/")
    forbidden = PROVIDER if plugin else {CONTEXT}
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute):
            # A class's own method of the same name is not the registry's.
            name = None if isinstance(node.value, ast.Name) and node.value.id == "self" else node.attr
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr" and len(node.args) > 1:
            name = getattr(node.args[1], "value", None)
        else: continue
        if isinstance(name, str) and name in forbidden:
            found.append(f"{path}:{node.lineno}: {name} writes the host's environment journal directly; use an "
                         "operation of offload_host.BaselineJournal or EnvironmentRegistry, or add one there")
    return found


class RegistryOwnership(unittest.TestCase):
    def test_only_the_host_program_writes_its_journal(self):
        paths = [*(ROOT / "src/python").rglob("*.py"), *(ROOT / "plugins").glob("*/src/**/*.py")]
        relative = [path.relative_to(ROOT).as_posix() for path in paths]
        self.assertIn(HOST, relative)
        self.assertIn("plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_baseline.py", relative)
        self.assertEqual([found for path, name in zip(paths, relative)
                          for found in violations(name, path.read_text(encoding="utf-8"))], [])

    def test_a_provider_writing_the_journal_is_named_with_the_alternative(self):
        provider = "plugins/example/src/example/provider.py"
        for source in ("with registry._changing() as data: pass", "with self.registry.changing() as data: pass",
                       "with getattr(registry, '_changing')() as data: pass", "registry._reserve()",
                       "self.registry.transition_attempt(record, state, detail)",
                       "registry.reserve_admitted(item, admitted_width=1)"):
            with self.subTest(source=source):
                [message] = violations(provider, source)
                self.assertIn(provider + ":1", message)
                self.assertIn("offload_host.BaselineJournal", message)
        [message] = violations("src/python/queuekeeper/environment_doctor.py", "registry._changing()")
        self.assertIn("_changing", message)
        self.assertEqual(violations(provider, "self._reserve(name)\njournal.release(name)"), [])
        self.assertEqual(violations("src/python/queuekeeper/resources.py", "self.registry.reserve_admitted(item)"), [])


if __name__ == "__main__":
    unittest.main()
