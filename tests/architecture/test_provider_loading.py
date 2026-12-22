"""Only queuekeeper.providers names the toolkit's providers or maps a lane kind to one (vocaro/queuekeeper#611).

Loading by module spec or import_module is test_queuekeeper_imports.py's to restrict. This finds the other ways to run
a provider, by its name in a command or path, and a second copy of the mapping.
"""
import ast
from pathlib import Path
import unittest

import host_isolation

ROOT = Path(__file__).resolve().parents[2]
CORE = "src/python/queuekeeper"
OWNER = CORE + "/providers.py"
# offload_host.py stands alone on a Mac with no checkout, so it cannot import the owner.
STANDALONE = CORE + "/offload_host.py"
NAMES = ("queuekeeper_mac_desktop", "clean_users", "tart_attempt", "tart_host", "tart_baseline", "readiness.py")
# Metadata that tells a project which plugin to list for a lane key. It loads nothing.
METADATA = {(CORE + "/config.py", "queuekeeper_mac_desktop")}
PROVIDERS = {"users", "tart"}
KINDS = {"clean-user", "clean-vm"}


def constants(*nodes):
    return {node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def violations(path, source):
    """Each place in source, the file at path from the repository root, that decides what providers.py decides."""
    if path in (OWNER, STANDALONE): return []
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (path, node.value) not in METADATA and any(name in node.value for name in NAMES):
                found.append(f"{path}:{node.lineno}: names a provider ({node.value!r}); ask queuekeeper.providers for "
                             "the adapter, program or command")
        elif (isinstance(node, ast.IfExp) and constants(node.body, node.orelse) == PROVIDERS
              or isinstance(node, ast.Dict) and constants(*node.keys) & KINDS and constants(*node.values) & PROVIDERS):
            found.append(f"{path}:{node.lineno}: maps a lane kind to its provider again; use providers.BY_KIND")
    return found


class ProviderLoading(unittest.TestCase):
    def test_only_the_owner_names_a_provider_or_maps_a_kind(self):
        paths = list((ROOT / CORE).rglob("*.py"))
        relative = [path.relative_to(ROOT).as_posix() for path in paths]
        self.assertIn(OWNER, relative)
        self.assertEqual([found for path, name in zip(paths, relative)
                          for found in violations(name, path.read_text(encoding="utf-8"))], [])

    def test_a_second_loader_or_mapping_is_named_with_the_alternative(self):
        module = CORE + "/farm_vm.py"
        for source in ('program = root / "tart_host.py"', 'run([python, "-m", "queuekeeper_mac_desktop.tart_baseline"])',
                       'code = f"from queuekeeper_mac_desktop.keychain import {name}"', 'path = folder / "clean_users.py"',
                       'provider = "tart" if kind == "clean-vm" else "users"',
                       'provider = {"clean-user": "users", "clean-vm": "tart"}.get(kind)'):
            with self.subTest(source=source):
                [message, *_] = violations(module, source)
                self.assertIn(module + ":1", message)
                self.assertIn("providers", message)
        self.assertEqual(violations(module, 'provider = item["provider"]\nif provider == "tart": word = "vm"'), [])
        self.assertEqual(violations(OWNER, 'ADAPTERS = {"users": "clean_users"}'), [])


if __name__ == "__main__":
    unittest.main()
