"""A hosted round reaches the merge queue only through its documented operations: hosted_batches never holds the
worker, moves or settles no entry and counts no bisect, and the queue's adapter offers nothing beyond those
operations (vocaro/queuekeeper#626; the developer guide's "Hosted pull-request batches")."""
import ast
from pathlib import Path
import unittest

import host_isolation  # noqa: F401 -- first, as every test module

SOURCE = Path(__file__).resolve().parents[2] / "src/python/queuekeeper"
# What hosted_batches may take from merge_queue: words, constants and Git, nothing that holds or changes the queue.
FROM_QUEUE = {"Hold", "OWNER", "CLEARS", "MAIN", "WAITING", "LANDED", "git", "text", "fetch_main", "github_repository"}
# The calls of a round, which the worker never goes to. (active, which reads the journal, takes the queue.)
ROUND_CALLS = {"Round", "run_round", "retire"}
INSTEAD = "add an operation to hosted_batches.Operations, or return an outcome that Worker.hosted_round acts on"


def classes(tree):
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def methods(node):
    return {item.name for item in node.body if isinstance(item, ast.FunctionDef)}


def reaches(source):
    """A line for each way source, hosted_batches, reaches the queue other than by its Operations."""
    tree = ast.parse(source)
    offered = methods(classes(tree)["Operations"])
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "merge_queue":
            found += [f"line {node.lineno}: imports merge_queue.{alias.name}: {INSTEAD}"
                      for alias in node.names if alias.name not in FROM_QUEUE]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(alias.name.rsplit(".", 1)[-1] == "merge_queue" for alias in node.names):
                found.append(f"line {node.lineno}: imports all of merge_queue: {INSTEAD}")
        elif isinstance(node, (ast.Name, ast.arg)) and (node.id if isinstance(node, ast.Name) else node.arg) in (
                "worker", "Worker", "queue", "Queue"):
            found.append(f"line {node.lineno}: names the queue's worker or queue: {INSTEAD}")
        elif isinstance(node, ast.Attribute):
            base = node.value.id if isinstance(node.value, ast.Name) else None
            if base == "operations" and node.attr not in offered:
                found.append(f"line {node.lineno}: asks for operations.{node.attr}, which is not documented: {INSTEAD}")
            if isinstance(node.ctx, ast.Store) and base != "self":
                found.append(f"line {node.lineno}: sets .{node.attr} on another's object: {INSTEAD}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "setattr"):
            found.append(f"line {node.lineno}: {node.func.id} hides what is reached: {INSTEAD}")
    return found


def widened(hosted, queue):
    """A line for each way queue, merge_queue, hands hosted_batches more than hosted's Operations: a method or a public
    attribute on the adapter, or the worker itself as an argument."""
    offered = methods(classes(ast.parse(hosted))["Operations"])
    tree = ast.parse(queue)
    adapter = classes(tree)["HostedOperations"]
    public = {name for name in methods(adapter) if not name.startswith("_")}
    found = [f"HostedOperations.{name} is not in hosted_batches.Operations: document it there" for name in public - offered]
    found += [f"HostedOperations lacks Operations.{name}" for name in offered - public]
    found += [f"HostedOperations.{name} would forward anything: {INSTEAD}"
              for name in ("__getattr__", "__getattribute__") if name in methods(adapter)]
    if adapter.bases: found.append(f"HostedOperations inherits, and so may offer more: {INSTEAD}")
    found += [f"line {node.lineno}: HostedOperations.{node.attr} is public: name it _{node.attr}"
              for node in ast.walk(adapter)
              if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
              and isinstance(node.value, ast.Name) and node.value.id == "self" and not node.attr.startswith("_")]
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "hosted_batches"
                and node.func.attr in ROUND_CALLS):
            for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                if isinstance(argument, ast.Name) and argument.id in ("self", "worker"):
                    found.append(f"line {node.lineno}: hands {argument.id} to hosted_batches.{node.func.attr}: {INSTEAD}")
    return found


class Boundary(unittest.TestCase):
    def setUp(self):
        self.hosted = (SOURCE / "hosted_batches.py").read_text()
        self.queue = (SOURCE / "merge_queue.py").read_text()

    def test_the_hosted_module_asks_only_for_its_operations(self):
        self.assertEqual(reaches(self.hosted), [])

    def test_the_queue_offers_exactly_those_operations(self):
        self.assertEqual(widened(self.hosted, self.queue), [])

    def test_each_reach_is_refused(self):
        for added, said in (("from .merge_queue import Worker", "merge_queue.Worker"),
                            ("from . import merge_queue", "all of merge_queue"),
                            ("def f(worker): pass", "worker or queue"),
                            ("def f(operations): operations.passed(1)", "operations.passed"),
                            ("def f(round): round.limit = None", ".limit"),
                            ("def f(x): getattr(x, 'queue')", "getattr")):
            with self.subTest(added):
                found = reaches(f"{self.hosted}\n{added}\n")
                self.assertTrue(found and said in found[0], found)
                self.assertIn("return an outcome", found[0])

    def test_each_widening_is_refused(self):
        header, init = "class HostedOperations:\n", "    def __init__(self, worker, config, base):\n"
        self.assertEqual((self.queue.count(header), self.queue.count(init)), (1, 1))
        for queue, said in (
                (self.queue.replace(init, "    def settle(self): pass\n" + init), "HostedOperations.settle"),
                (self.queue.replace(init, "    def __getattr__(self, name): pass\n" + init), "forward anything"),
                (self.queue.replace(init, init + "        self.worker = worker\n"), "is public"),
                (self.queue + "\ndef f(self): hosted_batches.run_round(self, None)\n", "hands self")):
            with self.subTest(said):
                [found] = widened(self.hosted, queue)
                self.assertIn(said, found)


if __name__ == "__main__":
    unittest.main()
