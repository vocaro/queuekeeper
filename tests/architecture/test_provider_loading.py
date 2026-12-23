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


def held(*nodes):
    """Every string anywhere in nodes, so that a provider or kind nested in a value still counts."""
    return constants(*(each for node in nodes if node is not None for each in ast.walk(node)))


def pairs(left, right):
    """Whether left names a lane kind and right a provider, or the other way about."""
    return any(held(*left) & one and held(*right) & other for one, other in ((KINDS, PROVIDERS), (PROVIDERS, KINDS)))


def maps(node):
    """Whether node ties a lane kind to a provider, in any of the ways a mapping is written: a literal, pairs or
    dict() and zip() over them, a stored key, or a branch or case on the kind that gives the provider."""
    if isinstance(node, ast.IfExp):
        return constants(node.body, node.orelse) == PROVIDERS
    if isinstance(node, ast.Dict):
        return pairs(node.keys, node.values)
    if isinstance(node, ast.DictComp):
        return pairs([node], [node])
    if isinstance(node, (ast.Tuple, ast.List)):
        return len(node.elts) == 2 and pairs(node.elts[:1], node.elts[1:])
    if isinstance(node, ast.Call):
        return getattr(node.func, "id", None) in ("dict", "zip") and pairs(node.args, node.args)
    if isinstance(node, ast.Assign):
        return pairs([target.slice for target in node.targets if isinstance(target, ast.Subscript)], [node.value])
    if isinstance(node, (ast.If, ast.match_case)):
        chosen = [statement.value for statement in node.body if isinstance(statement, (ast.Assign, ast.Return))]
        return pairs([node.test if isinstance(node, ast.If) else node.pattern], chosen)
    return False


def violations(path, source):
    """Each place in source, the file at path from the repository root, that decides what providers.py decides."""
    if path in (OWNER, STANDALONE): return []
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (path, node.value) not in METADATA and any(name in node.value for name in NAMES):
                found.append(f"{path}:{node.lineno}: names a provider ({node.value!r}); ask queuekeeper.providers for "
                             "the adapter, program or command")
        elif maps(node):
            line = getattr(node, "lineno", None) or node.pattern.lineno
            found.append(f"{path}:{line}: maps a lane kind to its provider again; use providers.BY_KIND")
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
                       'provider = {"clean-user": "users", "clean-vm": "tart"}.get(kind)',
                       'provider = {"clean-vm": {"provider": "tart"}}[kind]', 'kind = {"tart": "clean-vm"}[provider]',
                       'provider = dict([("clean-vm", "tart")])[kind]',
                       'provider = dict(zip(("clean-user", "clean-vm"), ("users", "tart")))[kind]',
                       'found = {kind: "tart" for kind in ("clean-vm",)}', 'chosen["clean-vm"] = "tart"',
                       'if kind == "clean-vm": provider = "tart"'):
            with self.subTest(source=source):
                [message, *_] = violations(module, source)
                self.assertIn(module + ":1", message)
                self.assertIn("providers", message)
        [message] = violations(module, 'def f(kind):\n    match kind:\n        case "clean-vm": return "tart"')
        self.assertIn(module + ":3", message)
        for source in ('provider = item["provider"]\nif provider == "tart": word = "vm"',
                       'if kind == "clean-vm": word = "vm"', 'KINDS = ("clean-user", "clean-vm")',
                       'provider = providers.BY_KIND["clean-vm"]', 'words = {"tart": "virtual machine"}'):
            with self.subTest(source=source): self.assertEqual(violations(module, source), [])
        self.assertEqual(violations(OWNER, 'ADAPTERS = {"users": "clean_users"}'), [])


if __name__ == "__main__":
    unittest.main()
