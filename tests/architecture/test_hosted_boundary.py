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
ROUND_CALLS = {"Round", "run_round", "retire", "discard"}
INSTEAD = "add an operation to hosted_batches.Operations, or return an outcome that Worker.hosted_round acts on"


def classes(tree):
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def methods(node):
    return {item.name for item in node.body if isinstance(item, ast.FunctionDef)}


def assigned(node):
    """The names a class body gives a value outright, as `settle = Worker.settle` does."""
    return {target.id for item in node.body if isinstance(item, (ast.Assign, ast.AnnAssign))
            for target in (item.targets if isinstance(item, ast.Assign) else [item.target])
            if isinstance(target, ast.Name)}


def last(dotted):
    return (dotted or "").rsplit(".", 1)[-1]


def reaches(source):
    """A line for each way source, hosted_batches, reaches the queue other than by its Operations."""
    tree = ast.parse(source)
    offered = methods(classes(tree)["Operations"])
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr == "_worker"
                or isinstance(node, ast.Constant) and node.value == "_worker"):
            found.append(f"line {node.lineno}: reaches the adapter's _worker: {INSTEAD}")
        if isinstance(node, ast.ImportFrom) and last(node.module) == "merge_queue":
            found += [f"line {node.lineno}: imports merge_queue.{alias.name}: {INSTEAD}"
                      for alias in node.names if alias.name not in FROM_QUEUE]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(last(alias.name) == "merge_queue" for alias in node.names):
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


def round_calls(tree):
    """(call, name) of each call of ROUND_CALLS in tree, under whatever name hosted_batches or the function was
    imported."""
    modules, functions = {"hosted_batches"}, {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)): continue
        for alias in node.names:
            if last(alias.name) == "hosted_batches": modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and last(node.module) == "hosted_batches" and alias.name in ROUND_CALLS:
                functions[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call): continue
        called = node.func
        if isinstance(called, ast.Name) and called.id in functions: yield node, functions[called.id]
        elif (isinstance(called, ast.Attribute) and called.attr in ROUND_CALLS
              and ast.unparse(called.value) in modules):
            yield node, called.attr


def widened(hosted, queue):
    """A line for each way queue, merge_queue, hands hosted_batches more than hosted's Operations: a method or a public
    attribute on the adapter, or the worker or the queue itself as an argument."""
    offered = methods(classes(ast.parse(hosted))["Operations"])
    tree = ast.parse(queue)
    adapter = classes(tree)["HostedOperations"]
    public = {name for name in methods(adapter) if not name.startswith("_")}
    found = [f"HostedOperations.{name} is not in hosted_batches.Operations: document it there" for name in public - offered]
    found += [f"HostedOperations lacks Operations.{name}" for name in offered - public]
    found += [f"HostedOperations.{name} would forward anything: {INSTEAD}"
              for name in ("__getattr__", "__getattribute__") if name in methods(adapter) | assigned(adapter)]
    found += [f"HostedOperations.{name} is a public class attribute: {INSTEAD}"
              for name in sorted(assigned(adapter)) if not name.startswith("_")]
    if adapter.bases: found.append(f"HostedOperations inherits, and so may offer more: {INSTEAD}")
    found += [f"line {node.lineno}: HostedOperations.{node.attr} is public: name it _{node.attr}"
              for node in ast.walk(adapter)
              if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
              and isinstance(node.value, ast.Name) and node.value.id == "self" and not node.attr.startswith("_")]
    for node, called in round_calls(tree):
        for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
            name = (argument.id if isinstance(argument, ast.Name)
                    else argument.attr if isinstance(argument, ast.Attribute) else None)
            if name in ("self", "worker", "_worker", "queue"):
                found.append(f"line {node.lineno}: hands {ast.unparse(argument)} to hosted_batches.{called}: {INSTEAD}")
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
                            ("from queuekeeper.merge_queue import Worker", "merge_queue.Worker"),
                            ("import queuekeeper.merge_queue", "all of merge_queue"),
                            ("def f(operations):\n    held = operations\n    held._worker", "adapter's _worker"),
                            ("def f(operations): vars(operations)['_worker']", "adapter's _worker"),
                            ("def f(worker): pass", "worker or queue"),
                            ("def f(operations): operations.passed(1)", "operations.passed"),
                            ("def f(round): round.limit = None", ".limit"),
                            ("def f(x): getattr(x, 'queue')", "getattr")):
            with self.subTest(added):
                found = reaches(f"{self.hosted}\n{added}\n")
                self.assertTrue(any(said in line for line in found), found)
                self.assertIn("return an outcome", found[0])

    def test_each_widening_is_refused(self):
        header, init = "class HostedOperations:\n", "    def __init__(self, worker, config, base):\n"
        self.assertEqual((self.queue.count(header), self.queue.count(init)), (1, 1))
        for queue, said in (
                (self.queue.replace(init, "    def settle(self): pass\n" + init), "HostedOperations.settle"),
                (self.queue.replace(init, "    def __getattr__(self, name): pass\n" + init), "forward anything"),
                (self.queue.replace(init, init + "        self.worker = worker\n"), "is public"),
                (self.queue.replace(init, "    settle = Queue.settle\n" + init), "HostedOperations.settle"),
                (self.queue + "\ndef f(self): hosted_batches.run_round(self, None)\n", "hands self"),
                (self.queue + "\ndef f(queue): hosted_batches.run_round(queue, None)\n", "hands queue"),
                (self.queue + "\nfrom .hosted_batches import run_round as go\ndef f(s): go(None, s._worker)\n",
                 "hands s._worker"),
                (self.queue + "\nfrom . import hosted_batches as hb\ndef f(s): hb.run_round(s.queue, None)\n",
                 "hands s.queue")):
            with self.subTest(said):
                [found] = widened(self.hosted, queue)
                self.assertIn(said, found)


if __name__ == "__main__":
    unittest.main()
