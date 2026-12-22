"""Executable component boundaries for source, fixtures, and distribution ownership."""
import ast
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from architecture import boundary_exceptions
import host_isolation
from test_support import boundaries
from test_support.boundaries import CLI, LOADER, PRIVATE, imports

ROOT = Path(__file__).resolve().parents[2]
# The platform tools the core never runs (vocaro/queuekeeper#156): a plugin does, and the core's host program runs
# the commands a plugin names.
PLATFORM_TOOLS = frozenset({"xcrun", "simctl", "xcodebuild", "xcode-select", "devicectl", "adb"})
# The calls that start a program, by the name each is called by.
STARTING_CALLS = frozenset({"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput",
                            "system", "popen", "output", "ssh", "execv", "execve", "execvp", "execvpe", "execl",
                            "execle", "execlp", "execlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl",
                            "spawnle", "spawnlp", "spawnlpe", "create_subprocess_exec", "create_subprocess_shell"})
COMPONENTS = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
PACKAGES = {"queuekeeper": ROOT / "src/python", **{name: ROOT / item["source"] for name, item in COMPONENTS.items()}}


# The UIs, which read the core through queuekeeper.views alone (src/python/queuekeeper/views.py; the developer guide's
# "Python decides, the page draws"): a UI that judges the core's data itself can disagree with `qk`.
UIS = ("queuekeeper_dashboard", "queuekeeper_mcp", "queuekeeper_notify", "queuekeeper_watch")
# What a UI may use of the core that is no judgment: the views, the version, and its own feature's settings.
OPEN = frozenset({"queuekeeper", "queuekeeper.views", "queuekeeper.__version__", "queuekeeper.visibility"})
# How a UI's own long-running process, the dashboard's server, restarts itself when the checkout it runs from moves:
# running the process, which reads nothing of the queue; what the UI shows of it comes from a view (views.about).
RUNNING = frozenset({"queuekeeper.restartable"})
# The plugin hooks a UI may register its commands and hooks in; any other is a read of the core's.
REGISTERING = frozenset({"COMMANDS", "AFTER_EVENT", "HOST_COMMAND"})


def core_reads(source, module, package=False):
    """The core modules, and plugin hooks other than REGISTERING, that a UI module reads other than through a view."""
    found = set()
    for _line, name in imports(source, module, package):
        if not isinstance(name, str) or name.split(".")[0] != "queuekeeper": continue
        parts = name.split(".")
        top = ".".join(parts[:2])
        if top == "queuekeeper.plugins":
            if len(parts) > 2 and parts[2] not in REGISTERING: found.add(".".join(parts[:3]))
        elif top not in OPEN | RUNNING:
            found.add(top)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "plugins" \
                and node.attr.isupper() and node.attr not in REGISTERING:
            found.add(f"queuekeeper.plugins.{node.attr}")
    return found


def ui_reads():
    """{UI module: sorted core_reads} of every UI module that reads the core other than through a view."""
    found = {}
    for owner in UIS:
        base = PACKAGES[owner]
        for path in sorted((base / owner).rglob("*.py")):
            parts = path.relative_to(base).with_suffix("").parts
            package = parts[-1] == "__init__"
            module = ".".join(parts[:-1] if package else parts)
            reads = core_reads(path.read_text(), module, package)
            if reads: found[module] = sorted(reads)
    return found


def program_name(word):
    """The program a command word names, without the folder it is given in: `/usr/bin/xcrun` is xcrun."""
    return word.rsplit("/", 1)[-1]


def tool_runs(source):
    """Each line where source names a platform tool as a program to run, with the tool: an argument list that holds one
    (["xcrun", "simctl", ...]), or a command line given to a call that starts a program whose first word is one. A
    comment, a docstring, a pattern that matches a tool's name and a comparison with it run nothing."""
    found = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            for part in node.elts:
                if isinstance(part, ast.Constant) and isinstance(part.value, str) \
                        and program_name(part.value) in PLATFORM_TOOLS:
                    found.append((part.lineno, part.value))
        elif isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            if called not in STARTING_CALLS: continue
            for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                words = None
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    words = argument.value.split()
                elif isinstance(argument, ast.JoinedStr) and argument.values \
                        and isinstance(argument.values[0], ast.Constant):
                    words = str(argument.values[0].value).split()
                if words and program_name(words[0]) in PLATFORM_TOOLS: found.append((argument.lineno, words[0]))
    return found


def violations(source, module, package=False):
    owner = module.split(".")[0]
    allowed = {owner, "queuekeeper", *COMPONENTS.get(owner, {}).get("requires", [])}
    found = []
    for line, name in imports(source, module, package):
        if not isinstance(name, str): continue
        target = name.split(".")[0]
        if any(name == "queuekeeper." + old or name.startswith("queuekeeper." + old + ".")
               for old in ("apple", "mac_desktop", "mac_hardware", "unity")):
            found.append(f"{module}:{line} uses obsolete plugin namespace {name}")
        if target in PACKAGES and target not in allowed or target == "vocaro_engineering":
            found.append(f"{module}:{line} imports {name}")
        if name.startswith("queuekeeper.visibility."):
            feature = ".".join(name.split(".")[:3])
            if not (module == feature or module.startswith(feature + ".")):
                found.append(f"{module}:{line} imports {name}")
    return found


# What to do instead, by rule, as a failure says it.
ALTERNATIVES = {
    PRIVATE: "use the owner's public API, or give the owner a public operation for what you need",
    CLI: "call the module that owns the work, moving the helper below cli.py if it is there; only a process entry "
         "point calls cli.main",
    LOADER: "register through a plugins.py hook, or use an approved loader; a new trusted loader needs an ALLOWED "
            "entry with its reason",
}
LISTED = (*boundary_exceptions.ALLOWED, *boundary_exceptions.TEMPORARY)
EXCEPTIONS = "tests/architecture/boundary_exceptions.py"


def forbidden(edges, listed):
    """A line for each edge no entry names: where it is, what it depends on and what to do instead."""
    found, _stale = boundaries.compare(edges, listed)
    lines = []
    for edge in found:
        path = edge.path.relative_to(ROOT) if isinstance(edge.path, Path) else edge.path
        lines.append(f"{path}:{edge.line}: {edge.source} depends on {edge.dependency} ({edge.rule}): "
                     f"{ALTERNATIVES[edge.rule]} (doc/developer_guide.md, \"Dependency directions\")")
    return lines


def stale(edges, listed):
    """A line for each entry whose edge is gone."""
    return [f"stale entry ({entry.rule}, {entry.source}, {entry.dependency}): no such dependency is left, so delete "
            f"it from {EXCEPTIONS}" for entry in boundaries.compare(edges, listed)[1]]


class Boundaries(unittest.TestCase):
    """Which edges between components stand: private names, the CLI from below it, and loaders."""
    @classmethod
    def setUpClass(cls):
        # Read here, not as the module loads: a function map selects a class by the files it opens (function_map).
        cls.edges = boundaries.Tree(PACKAGES).edges()

    def check(self, rule):
        found = forbidden([edge for edge in self.edges if edge.rule == rule], LISTED)
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_no_component_uses_anothers_private_names(self):
        self.check(PRIVATE)

    def test_the_cli_is_reached_only_by_listed_entry_points(self):
        self.check(CLI)

    def test_code_is_loaded_by_name_or_file_only_at_approved_sites(self):
        self.check(LOADER)

    def test_no_listed_edge_is_stale(self):
        found = stale(self.edges, LISTED)
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_each_edge_is_listed_once_and_each_temporary_one_names_what_removes_it(self):
        identities = [entry.identity for entry in LISTED]
        self.assertEqual(sorted({each for each in identities if identities.count(each) > 1}), [])
        self.assertEqual([entry for entry in LISTED if not entry.reason], [])
        self.assertEqual([entry for entry in boundary_exceptions.ALLOWED if entry.until], [])
        self.assertEqual([entry for entry in boundary_exceptions.TEMPORARY if not entry.until], [])


class Packages(unittest.TestCase):
    def test_a_ui_reads_the_core_through_its_views_alone(self):
        self.assertEqual(ui_reads(), {},
                         "A UI reads the core other than through queuekeeper.views. Add the view it needs to views.py "
                         "(and `qk view` prints it), or, for a plugin hook, register through one of REGISTERING")

    def test_the_view_rule_finds_each_way_to_read_the_core(self):
        source = ("from queuekeeper import views, plugins, health\nfrom queuekeeper.merge_queue import slug\n"
                  "import queuekeeper.farm\nplugins.COMMANDS.append(1)\nplugins.DEVICES.observations()\n"
                  "from queuekeeper import __version__, visibility, restartable\n")
        self.assertEqual(core_reads(source, "queuekeeper_dashboard.panels.example"),
                         {"queuekeeper.health", "queuekeeper.merge_queue", "queuekeeper.farm", "queuekeeper.plugins.DEVICES"})

    def test_test_modules_have_a_component_or_integration_owner(self):
        self.assertEqual(sorted(path.name for path in (ROOT / "tests").glob("test_*.py")), [])

    def test_no_module_imports_what_its_component_does_not_require(self):
        found = []
        for owner, base in PACKAGES.items():
            for path in (base / owner).rglob("*.py"):
                parts = path.relative_to(base).with_suffix("").parts
                package = parts[-1] == "__init__"
                module = ".".join(parts[:-1] if package else parts)
                found.extend(violations(path.read_text(), module, package))
        self.assertEqual(found, [])

    def test_every_plugin_has_its_own_distribution_and_declares_its_dependencies(self):
        for name, item in COMPONENTS.items():
            folder = ROOT / item["source"]
            metadata = tomllib.loads((folder.parent / "pyproject.toml").read_text())
            self.assertEqual(metadata["project"]["name"], item.get("distribution", name.replace("_", "-")))
            deps = {re.match(r"[A-Za-z0-9_.-]+", dep).group() for dep in metadata["project"]["dependencies"]}
            self.assertEqual(deps, {"queuekeeper", *(dep.replace("_", "-") for dep in item["requires"])})
            packages = {p.name for p in folder.iterdir()
                        if p.is_dir() and p.name != "__pycache__" and not p.name.endswith(".egg-info")}
            self.assertEqual(packages, {name})
            self.assertTrue((ROOT / item["tests"] / "__init__.py").is_file())
        self.assertFalse(any((ROOT / "src/python/queuekeeper" / name / "__init__.py").exists()
                             for name in ("apple", "unity", "mac_desktop", "mac_hardware")))

    def test_core_runs_without_any_plugin_on_its_import_path(self):
        probe = '''import importlib.util, json
from unittest.mock import patch
from queuekeeper import cli, config, offload_host, plugins, remote
assert config.PLUGINS == ()
assert plugins.HOST_INVENTORY_CHECKS == []
# The default Xcode and the simulator runtimes are the Apple plugin's to read (HOST_INVENTORY_READS), not the core's.
assert plugins.HOST_INVENTORY_READS == []
assert not hasattr(offload_host, "apple_toolchain_inventory")
# Without a platform plugin, no Xcode is selected or matched, no command keeps its DEVELOPER_DIR here, and nothing
# is reaped: the core runs no platform tool, and the hooks for them are empty.
assert plugins.SELECTED_LOCATION == [] and plugins.DISPATCH_MATCH == [] and plugins.LOCAL_ENVIRONMENT == []
assert plugins.HOST_EXTENSIONS == [] and offload_host.REAPERS == []
assert remote.developer_directory() is None
assert remote.dispatch_match(None) == ([], {})
assert remote.local_environment({"DEVELOPER_DIR": "/Xcode"}) is None
assert remote.host_program(extended=True) == remote.host_program()
assert not any(hasattr(offload_host, name) for name in ("xcode", "observe", "release_dead", "release_hold",
                                                        "absent_hold", "stop_simulator", "start_shutdown",
                                                        "SIMULATORS", "MEMBER", "TEMPLATE", "device_folder"))
reaped = offload_host.reap("root", ["ExampleProject"])
assert reaped["problem"] is None and not any(reaped[key] for key in ("stopped", "failed", "released", "recoverable"))
assert offload_host.match_reads([]) == {} and offload_host.match_refusal([], {}) is None
# Without the Apple plugin, a simulator's identifier keeps no admitted command on this Mac.
assert plugins.COMMAND_KEPT_HERE == []
assert not hasattr(remote, "simulators")
assert plugins.kept_here(["xcrun", "simctl", "boot", "5B0E6C51-2D3A-4F7B-9C1E-0A4B8D2F6E13"]) is None
# Without the Apple plugin, `qk remote setup --runtimes` is refused before it reaches another Mac.
assert plugins.REMOTE_SETUP_RUNTIMES == []
assert not any(hasattr(remote, name) for name in ("match_runtimes", "runtime_plan", "download_command", "download_runtime"))
# The runtime images' reads and changes are the Apple plugin's (queuekeeper_apple/simulators/runtime_host.py); the core
# keeps only the transport that sends a plugin's host program and a file (ask, send_file, fetch_file).
from queuekeeper import offload_host
assert not any(hasattr(remote, name) for name in ("runtime_images", "send_runtime", "fetch_runtime"))
assert not any(hasattr(offload_host, name) for name in ("images", "delete_runtime", "receive", "stage", "image_file"))
assert all(callable(getattr(remote, name)) for name in ("send_file", "fetch_file"))
try:
    remote.setup("fixture", [], [], True, runtimes=True)
except ValueError as refusal:
    assert "no plugin loaded here provides it" in str(refusal), refusal
else:
    raise AssertionError("--runtimes was not refused")
with (
    patch.object(remote, "connection", return_value={}),
    patch.object(remote, "slow_connection", return_value=None),
    patch.object(remote, "developer_directory", return_value="/Xcode"),
    patch.object(remote, "reachable"),
    patch.object(remote, "survey", return_value={"xcode": "other"}),
    patch.object(remote, "leftover_census", return_value=({"leftovers": []}, None)),
    patch.object(remote, "compare_device_records"),
    patch.object(remote.offload_host, "toolchain", return_value={"xcode": "selected"}),
    patch.object(remote.offload_host, "python_crash_reports", return_value={}),
):
    report = remote.compare_hosts("fixture")
assert report["remote"]["xcode"] == "other"
assert report["errors"] == []
assert config.parse(json.dumps({"schemaVersion": 1, "name": "core", "plugins": [], "lanes": {}}))
for name in %r:
    assert importlib.util.find_spec(name) is None, name
assert cli.main(["--version"]) == 0
''' % list(COMPONENTS)
        with tempfile.TemporaryDirectory() as directory:
            done = subprocess.run([sys.executable, "-S", "-c", probe], cwd=directory, capture_output=True, text=True,
                                  env={**os.environ, "PYTHONPATH": str(ROOT / "src/python")},
                                  timeout=host_isolation.stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_remote_host_bootstrap_imports_only_the_standard_library(self):
        # The sender transmits this program before the receiver has a toolkit checkout or plugins.
        source = (PACKAGES["queuekeeper"] / "queuekeeper/offload_host.py").read_text()
        found = [(line, name) for line, name in imports(source, "queuekeeper.offload_host")
                 if name.split(".", 1)[0] not in sys.stdlib_module_names]
        self.assertEqual(found, [])

    def test_core_runs_none_of_the_platform_tools(self):
        # xcrun, simctl, xcodebuild, xcode-select, devicectl and adb are a plugin's to run. The core asks a plugin
        # through a hook (plugins.SELECTED_LOCATION, DISPATCH_MATCH, HOST_EXTENSIONS and the rest), and its host program,
        # which another Mac runs, runs the commands a plugin names in a plan or adds to the program itself.
        found = []
        for path in sorted((PACKAGES["queuekeeper"] / "queuekeeper").rglob("*.py")):
            found.extend(f"{path.relative_to(ROOT)}:{line} runs {tool}" for line, tool in tool_runs(path.read_text()))
        self.assertEqual(found, [], "the core runs no platform tool; move it behind a plugin hook "
                                    "(doc/developer_guide.md, `queuekeeper.plugins`)")

    def test_the_apple_plugins_reaper_runs_in_the_host_program_with_only_the_standard_library(self):
        # It is added to the program another Mac runs (plugins.HOST_EXTENSIONS), before that Mac has a toolkit.
        path = ROOT / COMPONENTS["queuekeeper_apple"]["source"] / "queuekeeper_apple/simulators/reap_host.py"
        outside = [(line, name) for line, name in imports(path.read_text(), "queuekeeper_apple.simulators.reap_host")
                   if name.split(".", 1)[0] not in sys.stdlib_module_names and name != "queuekeeper.offload_host"
                   and name != "queuekeeper"]
        self.assertEqual(outside, [])

    def test_remote_host_bootstrap_changes_no_simulator_runtime(self):
        # `simctl runtime` lists, adds and deletes runtime images, which the Apple plugin's own host program does
        # (queuekeeper_apple/simulators/runtime_host.py); the core's receiver runs none of it.
        tree = ast.parse((PACKAGES["queuekeeper"] / "queuekeeper/offload_host.py").read_text())
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                words = [part.value for part in node.elts if isinstance(part, ast.Constant)]
                if any(word == "simctl" and following == "runtime" for word, following in zip(words, words[1:])):
                    found.append(node.lineno)
        self.assertEqual(found, [])

    def test_each_plugin_loads_with_only_its_declared_dependencies(self):
        for name, item in COMPONENTS.items():
            names = [name, *item["requires"]]
            paths = [ROOT / "src/python", *(ROOT / COMPONENTS[dependency]["source"] for dependency in names)]
            probe = ("from queuekeeper import plugins; plugins.load([" + repr(name) + "]); "
                     "assert set(plugins.LOADED) == " + repr(set(names)))
            with self.subTest(component=name), tempfile.TemporaryDirectory() as directory:
                done = subprocess.run([sys.executable, "-S", "-c", probe], cwd=directory, text=True, capture_output=True,
                                      env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, paths))},
                                      timeout=host_isolation.stretched(60))
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_component_tests_import_only_declared_components(self):
        found = []
        for owner, item in COMPONENTS.items():
            # Visibility's integration suite exercises the composition; plugin suites are independent.
            if item["tests"] == "tests/visibility": continue
            allowed = {owner, "queuekeeper", *item["requires"]}
            for path in (ROOT / item["tests"]).rglob("test*.py"):
                module = ".".join(path.relative_to(ROOT / "tests").with_suffix("").parts)
                for line, target in imports(path.read_text(), module):
                    if target.split(".")[0] in PACKAGES and target.split(".")[0] not in allowed:
                        found.append(f"{path}:{line} imports {target}")
        self.assertEqual(found, [])

    def test_test_modules_do_not_import_each_other(self):
        found = []
        for path in (ROOT / "tests").rglob("test_*.py"):
            module = ".".join(path.relative_to(ROOT / "tests").with_suffix("").parts)
            for line, target in imports(path.read_text(), module):
                if any(part.startswith("test_") and part != "test_support" for part in target.split(".")):
                    found.append(f"{path}:{line} imports {target}")
        self.assertEqual(found, [])

    def test_native_resources_are_owned_and_included_by_their_distribution(self):
        native = ROOT / COMPONENTS["queuekeeper_apple"]["source"] / "queuekeeper_apple/_native"
        self.assertEqual({path.name for path in native.iterdir()}, {"duo-pose-helper.c", "sim-key-helper.m", "simulator-voices.swift"})
        self.assertFalse((ROOT / "src/objc/Simulator").exists())
        self.assertFalse((ROOT / "src/swift/Simulator").exists())
        metadata = tomllib.loads((native.parents[2] / "pyproject.toml").read_text())
        self.assertIn("_native/*", metadata["tool"]["setuptools"]["package-data"]["queuekeeper_apple"])


class Controls(unittest.TestCase):
    def test_core_cannot_import_plugins_and_siblings_cannot_import_each_other(self):
        for source, module in [("import queuekeeper_apple", "queuekeeper.cli"),
                               ("from queuekeeper_unity import editor", "queuekeeper_apple.lane"),
                               ("import importlib; importlib.import_module('queuekeeper_apple.devices')", "queuekeeper.remote"),
                               ("import queuekeeper_notify as notify", "queuekeeper.cli")]:
            with self.subTest(source=source): self.assertTrue(violations(source, module))

    def test_the_platform_tool_check_finds_each_way_to_run_a_tool_and_nothing_that_only_names_one(self):
        for source in ('subprocess.run(["xcrun", "simctl", "list"])', 'output(["/usr/bin/xcode-select", "-p"])',
                       'subprocess.run("adb devices", shell=True)', 'COMMAND = ("xcodebuild", "-version")',
                       'os.system(f"devicectl list devices {x}")', 'subprocess.Popen(["env", "x=1", "xcrun"])'):
            with self.subTest(source=source): self.assertTrue(tool_runs(source))
        for source in ('if tool == "xcodebuild": pass', 'PATTERN = re.compile(r"(?:swift|xcodebuild)\\\\b")',
                       '"""Runs xcrun simctl."""', '# ["xcrun", "simctl"]', 'subprocess.run(["git", "adb-like"])',
                       'print("xcrun is missing")'):
            with self.subTest(source=source): self.assertEqual(tool_runs(source), [])

    def test_declared_dependencies_and_internal_relative_imports_are_allowed(self):
        for source, module in [("from queuekeeper import plugins", "queuekeeper_apple.lane"),
                               ("from queuekeeper_mac_desktop import reservations", "queuekeeper_apple.devices"),
                               ("from . import devices", "queuekeeper_apple.lane"),
                               ("from .. import pool", "queuekeeper_apple.simulators.child")]:
            with self.subTest(source=source): self.assertEqual(violations(source, module), [])


# A small tree for the boundary rules' controls: a core module, the CLI, and two plugins.
OWNERS = {
    "queuekeeper.__init__": "",
    "queuekeeper.cli": "def main(): pass\n",
    "queuekeeper.records": "class Record:\n    def _lock(self): pass\n    def read(self): pass\n\n\n"
                         "def _write(): pass\n\n\ndef read(): pass\n",
    "queuekeeper.remote": "from queuekeeper import records\n",
    "queuekeeper_other.__init__": "",
}


def edges(source, module="queuekeeper_one.client"):
    """The edges of source, as module's, in the small tree."""
    tree = boundaries.Tree.of({**OWNERS, "queuekeeper_one.__init__": "", module: source})
    return [edge for edge in tree.edges() if edge.source == module]


class BoundaryControls(unittest.TestCase):
    def assert_finds(self, rule, dependency, *sources, module="queuekeeper_one.client"):
        for source in sources:
            with self.subTest(source=source):
                self.assertIn((rule, dependency), [(edge.rule, edge.dependency) for edge in edges(source, module)])

    def test_each_way_to_reach_a_private_name_is_found(self):
        self.assert_finds(PRIVATE, "queuekeeper.records._write",
                          "from queuekeeper.records import _write",
                          "from queuekeeper.records import _write as write",
                          "import queuekeeper.records\nqueuekeeper.records._write()",
                          "import queuekeeper.records as store\nstore._write()",
                          "def f():\n    from queuekeeper import records\n    records._write()",
                          "from queuekeeper import records\nalias = records\nalias._write()",
                          "from queuekeeper import remote\nremote.records._write()",
                          "from queuekeeper import records\ngetattr(records, '_write')()",
                          "import importlib\nimportlib.import_module('queuekeeper.records')._write()",
                          "import importlib\nstore = importlib.import_module('queuekeeper.records')\nstore._write()")
        self.assert_finds(PRIVATE, "queuekeeper.records.Record._lock",
                          "from queuekeeper.records import Record\nRecord._lock(None)",
                          "from queuekeeper.records import Record\nRecord()._lock()",
                          "from queuekeeper import records\nheld = records.Record()\nheld._lock()",
                          "from queuekeeper import records\nclass Mine(records.Record):\n    def _lock(self): pass",
                          "from queuekeeper.records import Record\nclass Mine(Record):\n"
                          "    def take(self):\n        self._lock()",
                          "from queuekeeper.records import Record\nclass Mine(Record):\n"
                          "    def take(self):\n        super()._lock()",
                          "from queuekeeper.records import Record\nclass Middle(Record): pass\n"
                          "class Mine(Middle):\n    def take(self):\n        self._lock()")
        self.assert_finds(PRIVATE, "?._lock", "def take(record):\n    record._lock()")
        self.assert_finds(PRIVATE, "queuekeeper._native", "from queuekeeper import _native")

    def test_public_names_and_a_components_own_private_ones_pass(self):
        for source, module in [
                ("from queuekeeper import records\nrecords.read()\nrecords.Record().read()", "queuekeeper_one.client"),
                ("from queuekeeper import records\nrecords._write()", "queuekeeper.farm"),
                ("from queuekeeper.records import Record\nclass Mine(Record):\n    def read(self):\n"
                 "        self._own = 1\n        return self.__class__", "queuekeeper_one.client"),
                ("def _lock(): pass\ndef take(record):\n    record._lock()", "queuekeeper_one.client"),
                ("def take(row):\n    return row._replace(x=1)._asdict()", "queuekeeper_one.client"),
                ("import os\nos._exit(0)", "queuekeeper_one.client"),
                ("from . import _local\n_local._write()", "queuekeeper_one.client")]:
            with self.subTest(source=source): self.assertEqual(edges(source, module), [])

    def test_the_cli_is_found_at_any_depth(self):
        self.assert_finds(CLI, "queuekeeper.cli", "from . import cli", "from .cli import main",
                          "def f():\n    from queuekeeper import cli\n    cli.main()",
                          "import queuekeeper.cli", "import queuekeeper\nqueuekeeper.cli.main()",
                          "import importlib\nimportlib.import_module('queuekeeper.cli')", module="queuekeeper.farm")
        self.assert_finds(CLI, "queuekeeper.cli", "from queuekeeper import cli")

    def test_each_kind_of_loader_is_found_and_named_by_its_function(self):
        for kind, source in [
                ("import_module", "import importlib\ndef f(name):\n    importlib.import_module(name)"),
                ("import_module", "from importlib import import_module as load\ndef f(name):\n    load(name)"),
                ("__import__", "def f(name):\n    __import__(name)"),
                ("module spec", "import importlib.util\ndef f(path):\n"
                                "    importlib.util.spec_from_file_location('x', path)"),
                ("module spec", "from importlib.machinery import SourceFileLoader\ndef f(path):\n"
                                "    SourceFileLoader('x', path).load_module()"),
                ("runpy", "import runpy\ndef f(path):\n    runpy.run_path(path)"),
                ("runpy", "from runpy import run_module as go\ndef f(name):\n    go(name)"),
                ("exec", "def f(path):\n    exec(open(path).read())"),
                ("entry_points", "from importlib.metadata import entry_points\ndef f():\n    entry_points(group='x')")]:
            with self.subTest(source=source):
                self.assertEqual([edge.dependency for edge in edges(source)], [f"{kind} in f"])
        self.assertEqual(edges("import importlib\nimportlib.import_module('json')"), [])

    def test_a_new_edge_fails_a_listed_one_passes_and_replacing_one_with_another_fails_both_ways(self):
        entry = boundaries.Listed(PRIVATE, "queuekeeper_one.client", "queuekeeper.records._write", "why", "#1")
        listed = edges("\n\nfrom queuekeeper.records import _write")   # moved lines do not matter
        self.assertEqual((forbidden(listed, [entry]), stale(listed, [entry])), ([], []))
        replaced = edges("from queuekeeper.records import Record\nRecord._lock")
        self.assertEqual(len(forbidden(replaced, [entry])), 1)
        self.assertIn("delete it", stale(replaced, [entry])[0])
        [line] = forbidden(listed, [])
        for said in ("queuekeeper_one/client.py:3", "queuekeeper.records._write", "public API"):
            self.assertIn(said, line)
        # A second loader in an approved module is a new edge.
        source = "import runpy\ndef f(p):\n    runpy.run_path(p)\ndef g(p):\n    runpy.run_path(p)"
        approved = boundaries.Listed(LOADER, "queuekeeper_one.client", "runpy in f", "why")
        self.assertEqual(len(forbidden(edges(source), [approved])), 1)
