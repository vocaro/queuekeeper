"""Discover a unittest suite and share its tests out among the processes of a `qk unittest` run.

qk unittest calls discover in its own process, or, with --python, runs this file in the interpreter its tests run on,
since discovery imports the test modules, and so what they import (vocaro/queuekeeper#721). That interpreter has no
Queuekeeper, so this file imports only the standard library, is loaded by its path (PROGRAM in parallel.py) and keeps to
what interpreters.OLDEST can run.
"""
from collections import namedtuple
import fnmatch
import io
import json
import os
import signal
import sys
from types import SimpleNamespace
import unittest

# unittest's own exit status for a run that found no tests (Python 3.12 and later).
NO_TESTS = 5
# The options of qk unittest that discover reads.
OPTIONS = ("pattern", "selectors", "names", "require_imports", "split", "batch_size")
# A discovered test: its id, the names of its module and class, and, for a placeholder that unittest gives a module that
# it could not import, what running the placeholder prints, else None.
Test = namedtuple("Test", "id module owner failure")


def recorded(test):
    """The Test of a discovered test."""
    cls, failure = type(test), None
    if cls.__module__ == "unittest.loader":
        stream = io.StringIO()
        unittest.TextTestRunner(stream).run(unittest.TestSuite([test]))
        failure = stream.getvalue()
    return Test(test.id(), cls.__module__, cls.__qualname__, failure)


def flattened(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite): yield from flattened(test)
        else: yield test


class OriginLoader(unittest.TestLoader):
    """A TestLoader that records, by each test's id(), the module discovery loaded it from: the
    test's own module, or the one whose load_tests loaded the test's module itself."""
    def __init__(self):
        super().__init__()
        self.origins, self.depth = {}, 0

    def loadTestsFromModule(self, module, *args, **kwargs):
        self.depth += 1
        try: suite = super().loadTestsFromModule(module, *args, **kwargs)
        finally: self.depth -= 1
        if not self.depth:
            for test in flattened(suite): self.origins.setdefault(id(test), module.__name__)
        return suite


def addressable(test):
    """Whether a fresh process can import the test's module by its name, as `python3 -m unittest`
    does with the test's id. A module that a load_tests loaded from its file is not in sys.modules."""
    return sys.modules.get(type(test).__module__) is not None


# What one process runs, from coarsest to finest, as --split and a module's shard_by name it.
SPLITS = ("module", "class", "test")


def unloaded(test):
    """The full import path of the module or package that test, a placeholder of unittest's loader, stands for; None for
    any other test."""
    cls = type(test)
    return test.id().removeprefix(f"{cls.__module__}.{cls.__qualname__}.") if cls.__module__ == "unittest.loader" else None


def failed_import(test):
    """unloaded, for a module that could not be imported and not for one that skipped itself, which has a placeholder
    too."""
    return unloaded(test) if type(test).__name__ == "_FailedTest" else None


def shards(suite, split, origins=None, members=None, *, batch_size=None):
    """{shard name: [test ids]}, in discovery order. A shard is a module, class or test, as split
    says, or finer where a module sets shard_by to "class" or "test": a module that alone bounds a
    run splits itself without every module splitting. Tests whose class or module sets serial_group
    share one shard, so they run one after another in one process. A module that failed to import is a shard of its own, which reports
    the import error when it runs. A module whose load_tests loads a module that a fresh process
    cannot import by name cannot be split: it runs whole in one shard, addressed by its own name,
    which stands in for each of its tests. With batch_size, bound the number of tests in each class shard.
    A members dict gets each shard's test ids."""
    tests, origins = list(flattened(suite)), origins or {}
    found = {}
    class_counts = {}

    def add(shard, entry, test):
        found.setdefault(shard, []).append(entry)
        if members is not None: members.setdefault(shard, []).append(test.id())

    whole = {origins[id(test)] for test in tests if id(test) in origins and not addressable(test)}
    for test in tests:
        cls = type(test)
        module = sys.modules.get(cls.__module__)
        if (name := unloaded(test)) is not None:
            add(name, name, test)
            continue
        origin = origins.get(id(test))
        if origin in whole:
            group = getattr(sys.modules.get(origin), "serial_group", None)
            add(f"group:{group}" if group else origin, origin, test)
            continue
        finest = max(split, getattr(module, "shard_by", "module"), key=SPLITS.index)
        group = getattr(module, "serial_group", None) if finest == "module" else \
            getattr(cls, "serial_group", getattr(module, "serial_group", None))
        unit = {"module": cls.__module__, "class": f"{cls.__module__}.{cls.__qualname__}", "test": test.id()}[finest]
        if batch_size is not None and finest == "class" and not group:
            count = class_counts.get(unit, 0)
            class_counts[unit] = count + 1
            unit = f"{unit}[{count // batch_size + 1}]"
        add(f"group:{group}" if group else unit, test.id(), test)
    return found


def selection(patterns):
    """unittest's -k patterns as fnmatch patterns: one without a * matches as a substring."""
    return [pattern if "*" in pattern else f"*{pattern}*" for pattern in patterns]


def under(identity, name):
    """Whether identity, a dotted name, is name or in it."""
    return identity == name or identity.startswith(f"{name}.")


def related(module, name):
    """Whether name is module, in it, or a package it is in, so that selecting name needs module's import."""
    return under(module, name) or under(name, module)


def selected(test, patterns, names, placed):
    """Whether a discovered test is selected: its id matches one of patterns, fnmatch patterns, when
    there are any, and is one of names, or under one, when there are any. A module that failed to
    import is selected, so that its error reports as it would without a selection, unless placed says that
    each name's own place is known and the module is not in it: then it holds none of the tests asked for
    (vocaro/queuekeeper#730)."""
    module = unloaded(test)
    if module is not None: return not placed or any(related(module, name) for name in names)
    identity = test.id()
    return (not patterns or any(fnmatch.fnmatchcase(identity, pattern) for pattern in patterns)) and \
        (not names or any(under(identity, name) for name in names))


def passed_over(tests):
    """Say which modules of tests, those a run by name leaves out, could not be imported, and why, on a line each."""
    for test in tests:
        module = failed_import(test)
        if module is None: continue
        # The placeholder's exception, whose message holds the traceback; its last line names the error.
        said = str(getattr(test, "_exception", "")).strip().splitlines()
        print(f"queuekeeper unittest: {module} could not be imported, which does not count against this run, as no NAME "
              f"given is in it{': ' + said[-1].strip() if said else ''}", file=sys.stderr)


def discover(args, start, top):
    """([Test], {shard: tests}, {shard: test ids}, the same for a run that selects tests or None) for what args, qk
    unittest's options, selects under start, or the status of a run that finds nothing to run."""
    for directory in (os.getcwd(), str(top)):
        if directory not in sys.path: sys.path.insert(0, directory)
    loader, patterns = OriginLoader(), args.pattern or ["test*.py"]
    # A test two patterns both match runs once: the first pattern's copy of it is kept.
    tests, seen = [], set()
    for pattern in patterns:
        for test in flattened(loader.discover(str(start), pattern, str(top))):
            if test.id() not in seen:
                seen.add(test.id())
                tests.append(test)
    matching, selectors, chosen = " or ".join(patterns), selection(args.selectors), None
    if selectors or args.names:
        ids = {test.id() for test in tests}
        broken = {module for test in tests if (module := failed_import(test)) is not None}
        # A name that needs a module that failed to import is not unmatched: the run fails with the import's own error.
        unmatched = [name for name in args.names if not any(under(identity, name) for identity in ids)
                     and not any(related(module, name) for module in broken)]
        if unmatched:
            print(f"queuekeeper unittest: no test discovered in {start} matching {matching} is or is under "
                  f"{', '.join(unmatched)}", file=sys.stderr)
            # No test id holds whitespace. On 2026-11-19 a session's 23 class names reached the runner as one, from
            # `qk unittest $args` in zsh, which does not split an unquoted variable, and the message read as 23
            # names that each matched nothing.
            joined = [name for name in unmatched if len(name.split()) > 1]
            if joined:
                print(f"queuekeeper unittest: {len(joined)} NAME{'s' if len(joined) > 1 else ''} held several words "
                      f"in one argument, such as {joined[0].split()[0]!r} and {joined[0].split()[1]!r}: pass each "
                      "name as its own argument (zsh does not split an unquoted $var: write ${=var} or an array)",
                      file=sys.stderr)
            return NO_TESTS
        # A name's place is known when it is a discovered module, in one, or a package of one. Another name, such as that of
        # a module a load_tests loads from its file, can be found only by importing them all, as a pattern's matches are,
        # and a module that failed to import may have held some.
        modules = broken | set(loader.origins.values())
        placed = bool(args.names) and not args.require_imports and \
            all(any(related(module, name) for module in modules) for name in args.names)
        kept = [test for test in tests if selected(test, selectors, args.names, placed)]
        if placed: passed_over(test for test in tests if not selected(test, (), args.names, placed))
        tests = kept
        needed = any(related(module, name) for module in broken for name in args.names)
        if not needed and all(unloaded(test) is not None for test in tests):
            print(f"queuekeeper unittest: no test discovered in {start} matching {matching} is selected by "
                  + " and ".join(([f"-k {' or '.join(args.selectors)}"] if args.selectors else [])
                                 + ([" or ".join(args.names)] if args.names else [])), file=sys.stderr)
            return NO_TESTS
    # Each shard's test ids, by which unreached_lines names what a run left unfinished. With a selection, a module
    # a shard names whole passes its own to its process.
    members = {}
    found = shards(unittest.TestSuite(tests), args.split, loader.origins, members, batch_size=args.batch_size)
    chosen = members if selectors or args.names else None
    if not found:
        print(f"queuekeeper unittest: no tests found in {start} matching {' or '.join(patterns)}", file=sys.stderr)
        return NO_TESTS
    return [recorded(test) for test in tests], found, members, chosen


def main():
    """What PROGRAM runs: discover what the first argument asks for, as JSON, and write what discover returned to the file
    that the second names, as JSON too. The test modules see the arguments and signals that a test process gives them."""
    asked, place = json.loads(sys.argv[1]), sys.argv[2]
    sys.argv[:] = ["python -m unittest"]
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
    found = discover(SimpleNamespace(**asked["options"]), asked["start"], asked["top"])
    with open(place, "w") as written: json.dump(found, written)


if __name__ == "__qk_unittest_discovery__":
    main()
