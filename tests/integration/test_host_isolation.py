import ast
from functools import cache
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import offload_host, parallel, plugins, resources, shims, waiting
from queuekeeper.parallel import unisolated
import host_isolation
from test_support import apple_host  # noqa: F401 -- registers Apple, Mobile and Mac desktop, whose variables are checked
from host_isolation import stretched

TESTS = Path(__file__).resolve().parents[1]
# A test marking a file executable itself, not through host_isolation.executable.
MARKS_EXECUTABLE = re.compile(r"\.chmod\(\s*0o7|\.chmod\(.*S_IEXEC|os\.chmod\(")


def starts_qk_unisolated(module):
    """Where module starts qk, `qk` or a path ending in /qk, with an `env=` built neither from os.environ nor by
    host_isolation.reduced and with no --unadmitted, as "test_x.py:LINE" (vocaro/queuekeeper#45).

    Such an environment drops what host_isolation set, so the qk it starts admits into this Mac's real namespace. A
    name is followed to what it is assigned in the function or the module, and self.NAME to what it is assigned in
    the class. An environment counts as built from os.environ when it is os.environ, a copy of it, a dict that spreads
    it or comprehends over it, or a name every assignment of which is one of these; reading one variable of it is not."""
    tree = ast.parse(module.read_text(), str(module))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def key(node):
        if isinstance(node, ast.Name): return node.id
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            return f"self.{node.attr}"

    def assignments(scope):
        found = []
        for node in ast.walk(scope):
            targets = node.targets if isinstance(node, ast.Assign) else \
                [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None else []
            found += [(key(target), node.value) for each in targets for target in ast.walk(each) if key(target)]
        return found

    def enclosing(node, kinds):
        while node in parents:
            node = parents[node]
            if isinstance(node, kinds): return node

    def environ(node):
        return isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name) \
            and node.value.id == "os"

    def carries(node, names):
        """Whether node is an environment built from os.environ or by reduced, given the names that are."""
        if environ(node) or key(node) in names: return True
        if isinstance(node, ast.Dict):
            return any(name is None and carries(value, names) for name, value in zip(node.keys, node.values))
        if isinstance(node, ast.DictComp):
            return any(carries(each.iter.func.value if isinstance(each.iter, ast.Call)
                               and isinstance(each.iter.func, ast.Attribute) else each.iter, names)
                       for each in node.generators)
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Attribute) and function.attr == "reduced": return True
            if isinstance(function, ast.Attribute) and function.attr == "copy": return carries(function.value, names)
            if isinstance(function, ast.Name) and function.id == "dict" and node.args:
                return carries(node.args[0], names)
        return False

    def mentions(node, names, constant):
        return any(constant(each) or key(each) in names for each in ast.walk(node))

    is_qk = lambda node: isinstance(node, ast.Constant) and isinstance(node.value, str) \
        and (node.value == "qk" or node.value.endswith("/qk"))
    is_unadmitted = lambda node: isinstance(node, ast.Constant) and node.value == "--unadmitted"
    module_level = [pair for statement in tree.body if isinstance(statement, ast.Assign) for pair in assignments(statement)]
    found = set()
    for call in ast.walk(tree):
        environment = next((each.value for each in getattr(call, "keywords", ()) if each.arg == "env"), None)
        if not isinstance(call, ast.Call) or environment is None or not call.args: continue
        function, cls = enclosing(call, (ast.FunctionDef, ast.AsyncFunctionDef)), enclosing(call, ast.ClassDef)
        pairs = module_level + [pair for pair in (assignments(cls) if cls else []) if pair[0].startswith("self.")] \
            + (assignments(function) if function else [])
        # Names whose any assignment mentions qk or --unadmitted, followed through names that mention those.
        reach = lambda constant: _closure(pairs, lambda value, names: mentions(value, names, constant))
        if not mentions(call.args[0], reach(is_qk), is_qk) or mentions(call.args[0], reach(is_unadmitted), is_unadmitted):
            continue
        # Names every assignment of which carries the isolation.
        carrying = {name for name, _ in pairs}
        while True:
            fewer = {name for name, value in pairs if name in carrying and not carries(value, carrying)}
            if not fewer: break
            carrying -= fewer
        if not carries(environment, carrying): found.add(f"{module.name}:{call.lineno}")
    return sorted(found, key=lambda place: int(place.rpartition(":")[2]))


def _closure(pairs, holds):
    names = set()
    while more := {name for name, value in pairs if name not in names and holds(value, names)}: names |= more
    return names


# Admits a heavy job with whatever namespace the environment names, after importing host_isolation
# when the first argument says so, and prints the guard and slot directory the admission used.
PROBE = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
if sys.argv[2] == "isolated": import host_isolation
from queuekeeper import resources
with resources.Admission("forgot to redirect", timeout=0) as admission:
    print(json.dumps({"guard": str(admission.guard), "slots": str(admission.directory),
                      "held": admission.guard.exists()}))
"""


# Tests that bound a hang with stretched bounds, at a load of at least four per core, as on a loaded Mac: one
# command that never ends, one wait for what never happens, and a positive control that ends at once.
HANGS = textwrap.dedent("""
    import os, subprocess, sys, time, unittest
    from unittest.mock import patch
    import host_isolation
    from host_isolation import stretched

    class Hangs(unittest.TestCase):
        def setUp(self):
            load = max(4 * (os.cpu_count() or 1), os.getloadavg()[0])
            loaded = patch.object(host_isolation.os, "getloadavg", return_value=(load,) * 3)
            loaded.start()
            self.addCleanup(loaded.stop)

        def test_a_command_that_hangs(self):
            print(f"bound {stretched(0.25)}", file=sys.stderr, flush=True)
            subprocess.run(["sleep", "3600"], timeout=stretched(0.25))

        def test_a_wait_that_never_ends(self):
            deadline = time.monotonic() + stretched(0.25)
            while time.monotonic() < deadline: time.sleep(0.01)
            self.fail("what it waited for never happened")

        def test_a_command_that_ends(self):
            subprocess.run(["true"], timeout=stretched(30), check=True)
""")


class HostIsolationTests(unittest.TestCase):
    def test_every_test_module_imports_host_isolation(self):
        modules = sorted(TESTS.rglob("test*.py"))
        self.assertGreater(len(modules), 20)
        self.assertEqual(unisolated(modules), [])

    def test_the_check_finds_a_module_that_does_not_import_host_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            forgot, isolated, nested = (Path(directory) / name for name in ("test_forgot.py", "test_isolated.py",
                                                                            "test_nested.py"))
            forgot.write_text("import unittest\nfrom queuekeeper import cli\n")
            isolated.write_text("import unittest\nimport host_isolation\n")
            nested.write_text("def setUpModule():\n    import host_isolation\n")
            self.assertEqual(unisolated([forgot, isolated, nested]), ["test_forgot.py", "test_nested.py"])

    def test_no_test_module_marks_a_file_executable_itself(self):
        # A stand-in on PATH goes through host_isolation.executable, which checks that it runs (#214). This
        # module's own negative control below makes one that cannot run, so it is not scanned.
        found = [f"{module.name}:{number}" for module in sorted(TESTS.rglob("test*.py")) if module.name != Path(__file__).name
                 for number, line in enumerate(module.read_text().splitlines(), 1) if MARKS_EXECUTABLE.search(line)]
        self.assertEqual(found, [])
        for line in ("tool.chmod(0o755)", "path.chmod(path.stat().st_mode | stat.S_IEXEC)", "os.chmod(tool, 0o755)"):
            self.assertTrue(MARKS_EXECUTABLE.search(line), line)
        # A read-only directory is not a stand-in.
        self.assertIsNone(MARKS_EXECUTABLE.search("self.root.chmod(0o500)"))

    def test_no_test_module_starts_qk_with_an_environment_that_drops_the_isolation(self):
        # On 2026-11-12 three tests started `qk unittest` with only PATH and a limit, and each stand-in suite waited for
        # a slot in this Mac's real admission (vocaro/queuekeeper#45).
        found = [place for module in sorted(TESTS.rglob("test*.py")) for place in starts_qk_unisolated(module)]
        self.assertEqual(found, [])

    def test_the_check_finds_a_test_that_starts_qk_with_an_environment_that_drops_the_isolation(self):
        planted = textwrap.dedent('''
            import os, subprocess, sys
            from pathlib import Path
            import host_isolation
            QK = Path(__file__).resolve().parents[1] / "scripts/qk"

            class T:
                def setUp(self):
                    self.environment = {**os.environ, "A": "1"}
                    self.bare = {"PATH": "/usr/bin:/bin"}

                def test_bare(self):
                    subprocess.run([sys.executable, str(QK), "unittest", "-s", "x"], env={"PATH": "/usr/bin:/bin"})  # dropped

                def test_one_variable_read(self):
                    subprocess.run(["bin/qk", "--version"], env={"HEAVY_SLOT_DIR": os.environ["HEAVY_SLOT_DIR"]})  # dropped

                def test_named(self):
                    command = [sys.executable, str(QK), "admit", "--", "true"]
                    environment = {"PATH": "/usr/bin:/bin"}
                    subprocess.run(command, env=environment)  # dropped

                def test_named_twice(self):
                    environment = dict(os.environ)
                    environment = {"PATH": "/usr/bin:/bin"}
                    subprocess.run([str(Path("local") / "qk")], env=environment)  # dropped

                def test_the_class(self):
                    subprocess.Popen([sys.executable, str(QK), "run", "gate"], env=self.bare)  # dropped

                def test_inherited(self):
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env=os.environ)
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env={**os.environ, "A": "1"})
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env=dict(os.environ, A="1"))
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env=os.environ.copy())
                    subprocess.run([sys.executable, str(QK), "run", "gate"],
                                   env={k: v for k, v in os.environ.items() if k != "B"})
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env={**self.environment, "C": "1"})
                    subprocess.run([sys.executable, str(QK), "run", "gate"], env=host_isolation.reduced(PATH="/bin"))

                def test_unadmitted(self):
                    command = [sys.executable, str(QK), "unittest", "--unadmitted", "-s", "x"]
                    subprocess.run(command, env={"PATH": "/usr/bin:/bin"})

                def test_not_qk(self):
                    subprocess.run([sys.executable, "-c", "pass"], env={"PATH": "/usr/bin:/bin"})
        ''')
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "test_planted.py"
            module.write_text(planted)
            expected = [f"test_planted.py:{number}" for number, line in enumerate(planted.splitlines(), 1)
                        if line.endswith("# dropped")]
            self.assertEqual(starts_qk_unisolated(module), expected)

    def test_a_reduced_environment_carries_the_isolation_and_what_the_test_gives_it(self):
        environment = host_isolation.reduced({"PATH": "/bin"}, HOME="/h", HEAVY_SLOT_DIR="/mine")
        self.assertEqual({name: environment[name] for name in ("PATH", "HOME", "HEAVY_SLOT_DIR")},
                         {"PATH": "/bin", "HOME": "/h", "HEAVY_SLOT_DIR": "/mine"})
        self.assertEqual(environment["QUEUEKEEPER_GATE_LOCK_FILE"], host_isolation.GATE)
        self.assertEqual(host_isolation.reduced()["HEAVY_SLOT_DIR"], os.environ["HEAVY_SLOT_DIR"])
        # Each variable it carries is the one this process runs with.
        self.assertEqual({name: os.environ.get(name) for name in host_isolation.ISOLATION}, host_isolation.ISOLATION)

    def test_a_stand_in_that_would_not_run_is_refused_before_the_real_tool_runs_in_its_place(self):
        with tempfile.TemporaryDirectory() as directory:
            tools = Path(directory)
            # The negative control first: execvp runs the next match on PATH when a stand-in cannot run.
            indented = tools / "true"
            indented.write_text("    #!/bin/sh\nexit 3\n")
            indented.chmod(0o755)
            ran = subprocess.run(["true"], env={"PATH": f"{tools}:/usr/bin:/bin"})
            self.assertEqual(ran.returncode, 0, "the real true ran in the unrunnable stand-in's place")
            refused = {
                "indented": "    #!/bin/sh\nexit 0\n",
                "no-interpreter": "#!/no/such/interpreter\n",
                "missing-on-path": "#!/usr/bin/env no-such-interpreter-214\n",
                "python": f"#!{sys.executable}\nprint('a\n')\n",
                "env-python": "#!/usr/bin/env python3\nif True:\nprint(1)\n",
                "shell": "#!/bin/sh\nif then\n",
            }
            for name, text in refused.items():
                with self.subTest(name=name), self.assertRaises(AssertionError):
                    host_isolation.executable(tools / name, text)
                self.assertFalse(os.access(tools / name, os.X_OK), name)
            for name, text in {"sh": "#!/bin/sh\nexit 4\n", "python": f"#!{sys.executable}\nraise SystemExit(5)\n"}.items():
                with self.subTest(name=name):
                    made = host_isolation.executable(tools / f"good-{name}", text)
                    self.assertEqual(subprocess.run([str(made)]).returncode, {"sh": 4, "python": 5}[name])
            # Written beforehand, it is checked the same way.
            (tools / "late").write_text("#!/bin/sh\nexit 6\n")
            self.assertEqual(subprocess.run([str(host_isolation.executable(tools / "late"))]).returncode, 6)

    def test_this_process_resolves_admission_to_its_own_namespace(self):
        root = host_isolation.ROOT
        self.assertTrue(resources.guard_path(os.environ).is_relative_to(root))
        self.assertTrue(resources.slot_directory().is_relative_to(root))
        self.assertTrue(resources.log_path().is_relative_to(root))
        # A test that clears the environment still reaches no host guard.
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(resources.guard_path(os.environ).is_relative_to(root))
            self.assertTrue(Path(offload_host.GATE_LOCK).is_relative_to(root))

    def test_this_process_and_what_it_starts_have_a_home_of_their_own(self):
        home, real = host_isolation.HOME, host_isolation.GETPWUID(os.getuid()).pw_dir
        self.assertTrue(home.is_relative_to(host_isolation.ROOT))
        self.assertNotEqual(str(home), real)
        self.assertEqual({str(Path.home()), os.path.expanduser("~"), pwd.getpwuid(os.getuid()).pw_dir}, {str(home)})
        self.assertEqual(pwd.getpwuid(os.getuid()).pw_name, host_isolation.GETPWUID(os.getuid()).pw_name)
        self.assertEqual(pwd.getpwuid(0), host_isolation.GETPWUID(0))
        # Without HOME, Python asks the account database.
        with patch.dict(os.environ, {}, clear=True): self.assertEqual(Path.home(), home)
        for environment in (None, host_isolation.reduced(PATH="/usr/bin:/bin")):
            for command in (["/bin/sh", "-c", "echo ~"],
                            [sys.executable, "-c", "from pathlib import Path; print(Path.home())"]):
                with self.subTest(command=command[0], reduced=environment is not None):
                    self.assertEqual(subprocess.run(command, env=environment, capture_output=True, text=True,
                                                    check=True).stdout.strip(), str(home))
        # Git commits as the suite, not as the owner.
        self.assertEqual(subprocess.run(["git", "config", "--global", "user.email"], capture_output=True, text=True,
                                        check=True).stdout.strip(), "tests@example.invalid")
        # Nor does it give a test the owner's GitHub token, from the owner's settings or the keychain.
        filled = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(f"password={host_isolation.GITHUB_TOKEN}\n", filled)
        helpers = subprocess.run(["git", "config", "--get-all", "credential.helper"], capture_output=True, text=True)
        self.assertEqual(helpers.stdout.split("\n")[-2:], ["", ""], "a helper named before this home's is still asked")

    def test_a_suite_run_inside_an_admission_takes_its_tests_out_of_it_and_off_the_farm_mac(self):
        # The toolkit's gate is admitted (#200), so its suite inherits the gate's token; a test must not reuse it, nor
        # send a lane it runs to the real Mac of the farm, nor report that lane's waits into the gate's own record (#335).
        token = '{"schemaVersion": 1, "locks": []}'
        source = str(Path(resources.__file__).resolve().parents[1])
        record = host_isolation.remote.lane_wait.VARIABLE
        environment = {**os.environ, resources.TOKEN: token, "HEAVY_SLOT_DIR": "/the/host's", record: "gate.json"}
        seen = {}
        for mode, imports in (("isolated", "import host_isolation; "), ("control", "")):
            code = (f"import os, sys; sys.path.insert(0, sys.argv[1]); {imports}"
                    "print(os.environ.get(sys.argv[2]), os.environ.get('HEAVY_SLOT_DIR') == \"/the/host's\", os.environ.get(sys.argv[3]))")
            result = subprocess.run([sys.executable, "-c", code, source, resources.TOKEN, record], env=environment, cwd=TESTS,
                                    capture_output=True, text=True, timeout=stretched(60))
            self.assertEqual(result.returncode, 0, result.stderr)
            seen[mode] = result.stdout.strip()
        self.assertEqual(seen, {"isolated": "None False None", "control": f"{token} True gate.json"})

    def test_a_run_outside_any_admission_and_outside_qk_unittest_is_told_so_once_and_runs_on(self):
        # On 2026-11-13 a bare `python3 -m unittest` took no slot while the host's were all held (#36). The warning
        # never fails the run, and is said once: neither a second import nor a process a test starts says it again.
        source = str(Path(resources.__file__).resolve().parents[1])
        marks = (resources.TOKEN, parallel.SHARD_VARIABLE, host_isolation.TOLD)
        bare = {name: value for name, value in os.environ.items() if name not in marks}
        code = ("import os, subprocess, sys; sys.path.insert(0, sys.argv[1]); import host_isolation; import host_isolation; "
                "subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import host_isolation', "
                "sys.argv[1]], check=True, cwd=os.getcwd()); print('ran on')")
        for name, value in (("bare", None), *((mark, '{"schemaVersion": 1, "locks": []}') for mark in marks)):
            with self.subTest(name=name):
                environment = bare if value is None else {**bare, name: value}
                result = subprocess.run([sys.executable, "-c", code, source], env=environment, cwd=TESTS,
                                        capture_output=True, text=True, timeout=stretched(60))
                self.assertEqual((result.returncode, result.stdout.strip()), (0, "ran on"), result.stderr)
                self.assertEqual(result.stderr.count(host_isolation.UNADMITTED), 1 if value is None else 0, result.stderr)
        # End to end: a module qk unittest's own test process runs is not told, and the same module under a bare
        # `python3 -m unittest` is.
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "test_probe.py").write_text(
                "import unittest\nimport host_isolation\n\nclass T(unittest.TestCase):\n    def test_t(self): pass\n")
            environment = {**bare, "PYTHONPATH": str(TESTS)}
            for how, command in (("qk unittest", [sys.executable, "-c", parallel.SHARD, directory, "null", "test_probe"]),
                                 ("bare", [sys.executable, "-m", "unittest", "test_probe"])):
                with self.subTest(how=how):
                    result = subprocess.run(command, env=environment, cwd=directory, capture_output=True, text=True,
                                            timeout=stretched(60))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("Ran 1 test", result.stderr)
                    self.assertEqual(result.stderr.count(host_isolation.UNADMITTED), 0 if how == "qk unittest" else 1,
                                     result.stderr)

    def test_a_suite_run_inside_a_lane_drops_what_that_lane_set_for_its_own_command(self):
        # On 2026-11-09 fixtures wrote into the real gate's results/, and its summary named a fixture's test as failed (#289).
        cli = host_isolation.cli
        names = (cli.parallel.RESULTS_VARIABLE, cli.parallel.LANE_VARIABLE, "QUEUEKEEPER_STALE_MODULES_ROOT",
                 cli.SELF_LANE, host_isolation.app_registrations.RUN, host_isolation.devices.WINDOW,
                 host_isolation.devices.OWNER, "QUEUEKEEPER_ROOT", "QUEUEKEEPER_LANE_PROGRESS_RUN",
                 host_isolation.remote.lane_wait.LANE, resources.UNMOVED_VARIABLE)
        source = str(Path(resources.__file__).resolve().parents[1])
        for name in names:
            for mode, imports, expected in (("isolated", "import host_isolation; ", "None"), ("control", "", "outer")):
                with self.subTest(name=name, mode=mode):
                    code = f"import os, sys; sys.path.insert(0, sys.argv[1]); {imports}print(os.environ.get(sys.argv[2]))"
                    result = subprocess.run([sys.executable, "-c", code, source, name], env={**os.environ, name: "outer"},
                                            cwd=TESTS, capture_output=True, text=True, timeout=stretched(60))
                    self.assertEqual((result.returncode, result.stdout.strip()), (0, expected), result.stderr)

    def test_an_admission_that_forgets_to_redirect_stays_out_of_the_namespace_it_inherited(self):
        # The inherited namespace stands in for the host's: a test must never admit into the real one.
        with tempfile.TemporaryDirectory() as directory:
            host = Path(directory).resolve()
            environment = {**os.environ, "HEAVY_SLOT_DIR": str(host / "slots"), "QUEUEKEEPER_GATE_LOCK_FILE": str(host / "gate"),
                           "HEAVY_SLOTS": "1", "HEAVY_POLL_SECONDS": "0.01"}
            environment.pop(resources.TOKEN, None)
            source = str(Path(resources.__file__).resolve().parents[1])
            outcomes = {}
            for mode in ("isolated", "control"):
                result = subprocess.run([sys.executable, "-c", PROBE, source, mode], env=environment, cwd=TESTS,
                                        capture_output=True, text=True, timeout=stretched(60))
                self.assertEqual(result.returncode, 0, result.stderr)
                outcomes[mode] = json.loads(result.stdout.splitlines()[-1])
                self.assertTrue(outcomes[mode]["held"])
                if mode == "isolated":
                    # It wrote nothing at all to the namespace it inherited.
                    self.assertEqual(list(host.iterdir()), [])
            # The control, without host_isolation, admits into the inherited namespace: the probe sees a leak.
            self.assertEqual(outcomes["control"]["guard"], str(host / "gate.warm-push-guard"))
            self.assertEqual(outcomes["control"]["slots"], str(host / "slots"))
            # With it, the admission went elsewhere, and its namespace went with the process.
            for key in ("guard", "slots"):
                self.assertFalse(Path(outcomes["isolated"][key]).is_relative_to(host))
                self.assertIn("queuekeeper-test-host-", outcomes["isolated"][key])
                self.assertFalse(Path(outcomes["isolated"][key]).exists())


TOOLKIT = TESTS.parent


class GitHubReachTests(unittest.TestCase):
    """No test reaches GitHub as the owner (vocaro/queuekeeper#405): an unstubbed gh fails and names the test."""

    def test_an_unstubbed_gh_fails_and_names_the_test_that_ran_it(self):
        ran = subprocess.run(["gh", "pr", "view", "7"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=stretched(30))
        self.assertEqual(ran.returncode, 1)
        self.assertIn(self.id(), ran.stderr)
        self.assertIn("(pr view 7)", ran.stderr)
        self.assertEqual(shutil.which("gh"), str(host_isolation.STAND_INS / "gh"))

    def test_no_token_reaches_a_gh_a_test_starts(self):
        for variable in ("GH_TOKEN", "GITHUB_TOKEN"): self.assertNotIn(variable, os.environ)


class FarmReachTests(unittest.TestCase):
    """No test reaches a real Mac by a name it gives its farm, on any Mac (vocaro/queuekeeper#231): every connection
    fails as one to a name that does not resolve, as on worker, here and in any process a test starts."""

    def test_ssh_and_git_over_ssh_fail_as_for_a_name_that_does_not_resolve(self):
        for command in (["ssh", "-T", "-o", "BatchMode=yes", "worker", "true"],
                        [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)",
                         "ssh", "me@worker", "true"]):
            with self.subTest(command=command[0]):
                ran = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=stretched(30))
                self.assertEqual(ran.returncode, 255)
                self.assertEqual(host_isolation.remote.last_line(ran.stderr),
                                 "ssh: Could not resolve hostname worker: nodename nor servname provided, or not known")
        with tempfile.TemporaryDirectory() as directory:
            listed = subprocess.run(["git", "ls-remote", "worker:repository.git"], cwd=directory, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=stretched(30))
            self.assertNotEqual(listed.returncode, 0)
            self.assertIn("Could not resolve hostname worker", listed.stderr)

    def test_a_farm_mac_by_name_is_unresolved_and_unreachable_and_never_searched_for(self):
        remote = host_isolation.remote
        self.assertEqual(remote.ssh_settings("me@worker")["hostname"], "worker")
        found = remote.connection("worker", 1)
        self.assertEqual(found["unresolved"], "[Errno 8] nodename nor servname provided, or not known")
        with self.assertRaises(remote.Unreachable) as raised:
            remote.reachable("worker")
        self.assertIn("Could not resolve hostname worker", raised.exception.problem)
        # A .local name is searched for over Bonjour, which lists no Mac: a search that finds none adds nothing.
        with self.assertRaises(remote.Unreachable) as raised:
            remote.reachable("worker.local")
        self.assertIn("Could not resolve hostname worker.local", raised.exception.problem)
        self.assertNotIn("Bonjour", raised.exception.problem)

    def test_this_macs_own_names_and_addresses_still_resolve(self):
        for name in ("localhost", "127.0.0.1", "::1", None):
            with self.subTest(name=name):
                self.assertTrue(socket.getaddrinfo(name, 80 if name else "http", type=socket.SOCK_STREAM))


# A variable of the toolkit's, as its code names it.
VARIABLE = re.compile(rf"\b(?:{'|'.join(host_isolation.PREFIXES)})[A-Z0-9_]*[A-Z0-9]\b")
# Prints the variables, with their values, that a process importing host_isolation is left with: the toolkit's, and
# those named in the JSON list that is its third argument. Its first two arguments are the package's folder and tests/,
# where host_isolation is: it runs in a folder of its own, so that what it writes by a variable planted as a relative
# path lands there and not in the checkout (vocaro/queuekeeper#510).
LEFT = ("import json, os, sys; sys.path[:0] = sys.argv[1:3]; named = set(json.loads(sys.argv[3])); "
        "import host_isolation; print(json.dumps({name: value for name, value in os.environ.items() "
        "if name.startswith(host_isolation.PREFIXES) or name in named}))")


@cache
def parsed(text, name):
    """The syntax tree of text, the module name's. The checks below each read the whole toolkit, so they share it."""
    return ast.parse(text, name)


@cache
def toolkit_code():
    """The toolkit's code outside its tests: the package, the plugins, the launchers and the tools, Python modules and
    the Python scripts without a suffix among them (a shim, scripts/duo-pose)."""
    found = []
    for folder in ("bin", "scripts", "src", "plugins", "tools"):
        for path in sorted((TOOLKIT / folder).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts: continue
            first = path.read_bytes()[:128].split(b"\n")[0] if not path.suffix else b""
            if path.suffix == ".py" or first.startswith(b"#!") and b"python" in first: found.append(path)
    return found


@cache
def toolkit_variables(paths=None, root=TOOLKIT):
    """Every variable of the toolkit's prefixes that the code in paths (the toolkit's) names, as {name: ["file:line", ...]}
    in the order of the names.

    A variable's name is text the code holds, so a name counts where it is written in a string, in any string: one
    read or written in os.environ or given in env=, one a constant holds and the code reads it by (UNLOCKED =
    "QUEUEKEEPER_KEYCHAIN_UNLOCKED"), one in a shell command or an f-string, or one a docstring names. It counts as a
    keyword argument's name too, as in dict(os.environ, QUEUEKEEPER_X="1"). An identifier is not one: a constant, a
    function or an attribute named QUEUEKEEPER_* (vocaro/queuekeeper#346), and nor is a comment."""
    found = {}
    for path in toolkit_code() if paths is None else paths:
        for node in ast.walk(parsed(path.read_text(), str(path))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str): names = VARIABLE.findall(node.value)
            elif isinstance(node, ast.keyword) and node.arg and VARIABLE.fullmatch(node.arg): names = [node.arg]
            else: continue
            for name in names: found.setdefault(name, []).append(f"{path.relative_to(root)}:{node.lineno}")
    return dict(sorted(found.items()))


def unlisted(found, names):
    """Why the variables in names, which code names where found says, fail: what to do about each kind of name."""
    where = "; ".join(f"{name} at {', '.join(found.get(name, ['?']))}" for name in names)
    return (f"{where}: the code names these as environment variables, and tests/host_isolation.py neither sets, clears "
            "nor lists them. Clear each one a run sets there, or list it in INHERITED with why a suite may inherit it. "
            "Only a name written in a string or as a keyword argument's name counts, never a Python constant's own "
            "name; if the string names a constant rather than a variable, reword the string.")


# A name an environment holds, as the code writes it.
ENVIRONMENT_NAME = re.compile(r"[A-Z][A-Z0-9_]*[A-Z0-9]")
# What the code calls an environment it gives a child: os.environ, environ, env, environment, variables, or an
# attribute or a call of that name (sdk.environment(), self.environment).
ENVIRONMENT = re.compile(r"(?:[\w.]+\.)?(?:environ|env|environment|variables)(?:\(\))?", re.I)


def child_variables(paths, root=TOOLKIT):
    """Every name the code in paths writes into an environment it gives a child, as {name: ["file:line", ...]}.

    It finds a name given as a string, an f-string whose literal head names a family (GIT_CONFIG_KEY_{n} is
    GIT_CONFIG_KEY_*), or a constant of the code's, by its own module's name or, imported or as module.NAME, by the one
    value every module gives that name; written by `ENV[NAME] = ...`, `ENV.setdefault(NAME, ...)`,
    `ENV.update(NAME=..., {NAME: ...})`, `os.putenv(NAME, ...)`, `dict(ENV, NAME=...)`, `ENV | {NAME: ...}`, a dict that
    spreads ENV (and the module's dicts it spreads with it), or a dict given as env=, where ENV is ENVIRONMENT.

    It cannot see a name it is not given whole: a key that is a loop's or a parameter's variable (resources' HOST_READING,
    cli's environment(**values)), a name built at run time, an environment the code names otherwise, or a
    variable set in the text of a shell command (remote's `DEVELOPER_DIR=... qk` over ssh). The toolkit's own prefixes
    are planted by name, wherever the code names them, so this matters only for a variable of another name."""
    trees = {path: parsed(path.read_text(), str(path)) for path in paths}

    def constants(tree, kind):
        return {target.id: node.value for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, kind)
                for target in node.targets if isinstance(target, ast.Name)}

    every = {}
    for tree in trees.values():
        for name, value in constants(tree, ast.Constant).items():
            if isinstance(value.value, str): every.setdefault(name, set()).add(value.value)
    found = {}
    for path, tree in trees.items():
        own = {name: value.value for name, value in constants(tree, ast.Constant).items() if isinstance(value.value, str)}
        dicts = constants(tree, ast.Dict)

        def named(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str): text = node.value
            elif isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
                head = node.values[0].value
                return head + "*" if re.fullmatch(r"[A-Z][A-Z0-9_]*_", head) else None
            elif isinstance(node, (ast.Name, ast.Attribute)):
                name = node.id if isinstance(node, ast.Name) else node.attr
                values = {own[name]} if isinstance(node, ast.Name) and name in own else every.get(name, set())
                if len(values) != 1: return None
                text, = values
            else: return None
            return text if ENVIRONMENT_NAME.fullmatch(text) else None

        def keys(mapping):
            for key, value in zip(mapping.keys, mapping.values):
                if key is not None: yield key
                elif isinstance(value, ast.Name) and value.id in dicts: yield from keys(dicts[value.id])

        def environment(node):
            return ENVIRONMENT.fullmatch(ast.unparse(node)) is not None

        for node in ast.walk(tree):
            written = []
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                written += [target.slice for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
                            if isinstance(target, ast.Subscript) and environment(target.value)]
            elif isinstance(node, ast.Dict) and any(key is None and environment(value)
                                                    for key, value in zip(node.keys, node.values)):
                written += keys(node)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and environment(node.left) \
                    and isinstance(node.right, ast.Dict):
                written += keys(node.right)
            elif isinstance(node, ast.Call):
                function = node.func
                if isinstance(function, ast.Attribute) and (environment(function.value) or ast.unparse(function) == "os.putenv"):
                    if function.attr in ("setdefault", "putenv") and node.args: written.append(node.args[0])
                    if function.attr == "update":
                        written += [ast.Constant(keyword.arg) for keyword in node.keywords if keyword.arg]
                        written += [key for argument in node.args if isinstance(argument, ast.Dict) for key in keys(argument)]
                if isinstance(function, ast.Name) and function.id == "dict" and node.args and environment(node.args[0]):
                    written += [ast.Constant(keyword.arg) for keyword in node.keywords if keyword.arg]
                written += [key for keyword in node.keywords if keyword.arg == "env" and isinstance(keyword.value, ast.Dict)
                            for key in keys(keyword.value)]
            for key in written:
                name = named(key)
                if name: found.setdefault(name, []).append(f"{path.relative_to(root)}:{node.lineno}")
    return found


def untracked():
    """The paths under tests/ that git sees as untracked or changed, or none where tests/ is not in a checkout."""
    result = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--", "."], cwd=TESTS,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=stretched(60))
    return set(result.stdout.splitlines()) if result.returncode == 0 else set()


class InheritedVariableTests(unittest.TestCase):
    """What host_isolation leaves of the variables a run sets for the commands it starts, which a suite run as one of
    them inherits (vocaro/queuekeeper#46). Each is set by host_isolation, cleared, or listed in INHERITED with why it is
    safe."""

    PLANTED = "planted by test_host_isolation"
    CONTROL = "QUEUEKEEPER_PLANTED_BY_TEST_HOST_ISOLATION"
    # A variable of no prefix of the toolkit's, which no code sets.
    OTHER_CONTROL = "PLANTED_BY_TEST_HOST_ISOLATION"

    def left(self, planted):
        """The toolkit's variables and those planted that a process importing host_isolation is left with, given the
        environment this process started with and planted."""
        # A planted value read as a path (the bytecode cache's prefix, QUEUEKEEPER_FUNCTION_MAP) is relative to where
        # the child runs: in tests/ it left "planted by test_host_isolation/" in every checkout the suite ran in, and a
        # farm checkout with changes a run left is refused (vocaro/queuekeeper#510). The child writes bytecode, as work
        # dispatched to a farm Mac does (offload_host.bytecode_aside), so that the check below sees such a write on any Mac.
        received = {name: value for name, value in host_isolation.RECEIVED.items() if name != "PYTHONDONTWRITEBYTECODE"}
        before = untracked()
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-c", LEFT, str(TOOLKIT / "src/python"), str(TESTS),
                                     json.dumps(sorted(planted))], cwd=directory, env={**received, **planted},
                                    capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((TESTS / self.PLANTED).exists())
        self.assertEqual(untracked() - before, set())
        return json.loads(result.stdout.splitlines()[-1])

    def unexplained(self, left):
        """The variables in left that host_isolation neither set over what was planted nor lists."""
        return sorted(name for name, value in left.items() if name not in host_isolation.INHERITED
                      and (name not in host_isolation.ISOLATION or value == self.PLANTED))

    @staticmethod
    def planted(names):
        """Each name, a family's (NAME_*) as its member NAME_0."""
        return [name.replace("*", "0") for name in names]

    def test_what_this_suite_inherited_leaves_no_variable_that_is_neither_set_nor_listed(self):
        # On another Mac, run for a dispatch, the suite inherits what the dispatch set; here, what this Mac's run did.
        self.assertEqual(self.unexplained(self.left({})), [])

    def test_every_variable_the_toolkit_names_is_set_cleared_or_listed(self):
        names = toolkit_variables()
        self.assertGreater(len(names), 40)
        # The keychain's, which reached another Mac's suite before it was cleared, is among those found.
        self.assertIn(host_isolation.keychain.UNLOCKED, names)
        left = self.left(dict.fromkeys([*names, self.CONTROL], self.PLANTED))
        # The control, a variable neither set nor listed, is the only one found.
        unexplained = self.unexplained(left)
        self.assertEqual(unexplained, [self.CONTROL], unlisted(names, [name for name in unexplained if name != self.CONTROL]))
        self.assertNotIn(host_isolation.keychain.UNLOCKED, left)
        for name in host_isolation.ISOLATION: self.assertNotEqual(left.get(name), self.PLANTED, name)

    def test_a_constant_of_the_prefix_is_no_variable_and_a_variable_the_code_reads_fails_until_it_is_listed(self):
        # Both directions (vocaro/queuekeeper#346): identifiers of the prefix are not read as variables, and each way the
        # code reads or writes a variable still finds it.
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "planted.py"
            module.write_text(textwrap.dedent('''\
                import os, subprocess
                QUEUEKEEPER_PLANTED_CONSTANT = "qk"
                HEAVY_PLANTED_CONSTANT = 3
                def QUEUEKEEPER_PLANTED_FUNCTION(QUEUEKEEPER_PLANTED_PARAMETER): return os.QUEUEKEEPER_PLANTED_ATTRIBUTE
                # QUEUEKEEPER_PLANTED_COMMENT
                NAME = "QUEUEKEEPER_PLANTED_BY_NAME"
                os.environ.get(NAME, QUEUEKEEPER_PLANTED_CONSTANT)
                os.environ["QUEUEKEEPER_PLANTED_SUBSCRIPT"]
                os.environ.get("QUEUEKEEPER_PLANTED_GET")
                os.getenv("HEAVY_PLANTED_GETENV")
                subprocess.run(["true"], env={**os.environ, "QUEUEKEEPER_PLANTED_ENV": "1"})
                subprocess.run(["true"], env=dict(os.environ, QUEUEKEEPER_PLANTED_KEYWORD="1"))
                subprocess.run(["sh", "-c", f"QUEUEKEEPER_PLANTED_SHELL=1 {NAME}"])
                '''))
            found = toolkit_variables((module,), Path(directory))
        self.assertEqual(list(found), ["HEAVY_PLANTED_GETENV", "QUEUEKEEPER_PLANTED_BY_NAME", "QUEUEKEEPER_PLANTED_ENV",
                                       "QUEUEKEEPER_PLANTED_GET", "QUEUEKEEPER_PLANTED_KEYWORD", "QUEUEKEEPER_PLANTED_SHELL",
                                       "QUEUEKEEPER_PLANTED_SUBSCRIPT"])
        self.assertEqual(found["QUEUEKEEPER_PLANTED_GET"], ["planted.py:9"])
        left = self.left(dict.fromkeys(found, self.PLANTED))
        self.assertEqual(self.unexplained(left), list(found))
        # The failure says where the code names each one and what to do in host_isolation.
        why = unlisted(found, self.unexplained(left))
        for words in ("QUEUEKEEPER_PLANTED_GET at planted.py:9", "tests/host_isolation.py", "INHERITED", "constant"):
            self.assertIn(words, why)
        with patch.dict(host_isolation.INHERITED, dict.fromkeys(found, "listed for the control")):
            self.assertEqual(self.unexplained(left), [])

    def test_every_variable_of_another_name_the_toolkit_sets_for_a_child_is_cleared_or_listed(self):
        found = child_variables(toolkit_code())
        # The dispatch's toolchain and credential file, which reached the suite on another Mac before they were cleared,
        # are among those found, and so are the toolkit's own prefixes, which the code writes the same way.
        for name in ("DEVELOPER_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_*", "GIT_CONFIG_VALUE_*",
                     host_isolation.keychain.UNLOCKED, "QUEUEKEEPER_DISPATCHED_FROM", "QUEUEKEEPER_ADMISSION_ORIGIN"):
            self.assertIn(name, found)
        self.assertLessEqual({name for name in found if name.startswith(host_isolation.PREFIXES)}, set(toolkit_variables()))
        others = [name for name in self.planted(found) if not name.startswith(host_isolation.PREFIXES)]
        self.assertGreater(len(others), 10)
        # PATH is listed, and planted over it no process runs.
        left = self.left(dict.fromkeys([*(name for name in others if name != "PATH"), self.OTHER_CONTROL], self.PLANTED))
        self.assertEqual(self.unexplained(left), [self.OTHER_CONTROL],
                         {name: found.get(name, found.get(name[:-1] + "*")) for name in self.unexplained(left)})
        for name in ("DEVELOPER_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
                     "GIT_ALLOW_PROTOCOL", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            self.assertNotIn(name, left)

    def test_a_new_variable_the_code_sets_for_a_child_fails_until_it_is_cleared_or_listed(self):
        # The negative control: code that sets a variable host_isolation has never heard of, each way the code does.
        with tempfile.TemporaryDirectory() as directory:
            names = Path(directory) / "names.py"
            names.write_text('IMPORTED = "PLANTED_IMPORTED"\nAMBIGUOUS = "PLANTED_AMBIGUOUS_ONE"\n')
            (Path(directory) / "other.py").write_text('AMBIGUOUS = "PLANTED_AMBIGUOUS_TWO"\n')
            module = Path(directory) / "planted.py"
            module.write_text(textwrap.dedent('''\
                import os, subprocess
                from names import IMPORTED, AMBIGUOUS
                import names
                OWN = "PLANTED_OWN"
                EXTRA = {"PLANTED_SPREAD": "1"}
                environment = {**os.environ, "PLANTED_DICT": "1", OWN: "1", **EXTRA}
                environment["PLANTED_SUBSCRIPT"] = "1"
                environment[IMPORTED] = "1"
                environment[names.IMPORTED] = "1"
                environment[AMBIGUOUS] = "1"
                os.environ.setdefault("PLANTED_SETDEFAULT", "1")
                os.environ.update(PLANTED_UPDATE="1")
                os.environ.update({"PLANTED_UPDATE_DICT": "1"})
                os.putenv("PLANTED_PUTENV", "1")
                variables = dict(os.environ, PLANTED_CALL="1")
                variables = os.environ | {"PLANTED_UNION": "1"}
                for count in range(2): environment[f"PLANTED_FAMILY_{count}"] = "1"
                subprocess.run(["true"], env={"PATH": "/usr/bin", "PLANTED_ENV": "1"})
                # Not an environment: a record, and a name in lower case.
                record = {**EXTRA, "NOT_AN_ENVIRONMENT": 1}
                os.environ["lower_case"] = "1"
                for name in ("PLANTED_LOOP",): environment[name] = "1"
                '''))
            found = child_variables([names, Path(directory) / "other.py", module], Path(directory))
        expected = {"PLANTED_DICT", "PLANTED_OWN", "PLANTED_SPREAD", "PLANTED_SUBSCRIPT", "PLANTED_IMPORTED",
                    "PLANTED_SETDEFAULT", "PLANTED_UPDATE", "PLANTED_UPDATE_DICT", "PLANTED_PUTENV", "PLANTED_CALL",
                    "PLANTED_UNION", "PLANTED_FAMILY_*", "PATH", "PLANTED_ENV"}
        # A constant two modules give different values, and a loop's variable, are what it cannot see.
        self.assertEqual(set(found), expected)
        self.assertEqual(len(found["PLANTED_IMPORTED"]), 2)
        planted = [name for name in self.planted(found) if name != "PATH"]
        left = self.left(dict.fromkeys(planted, self.PLANTED))
        self.assertEqual(self.unexplained(left), sorted(planted))
        # Listed, with its reason, a variable passes.
        with patch.dict(host_isolation.INHERITED, dict.fromkeys(planted, "listed for the control")):
            self.assertEqual(self.unexplained(left), [])

    def test_each_inherited_variable_is_one_the_toolkit_names_and_says_why_it_is_safe(self):
        names = {*toolkit_variables(), *child_variables(toolkit_code())}
        for name, reason in host_isolation.INHERITED.items():
            with self.subTest(name=name):
                self.assertIn(name, names)
                self.assertNotIn(name, host_isolation.ISOLATION)
                self.assertGreater(len(reason.split()), 5)


class SignalDispositionTests(unittest.TestCase):
    """default_signals, from a runner that ignores every stop signal, as a background job's shell or nohup can.

    Each stop signal but SIGQUIT is sent, and stops the child only with default_signals. SIGQUIT is not sent: its
    default ends a process with a core, so macOS writes a crash report and raises a "Python quit unexpectedly" alert
    over the screen each time, six times over foreground runs on another Mac by 2026-11-12
    (vocaro/queuekeeper#42). Its disposition is read instead, which is what default_signals changes: the default
    with it, ignored without it."""

    # The stop signals sent: each one's default ends a process without a core or a crash report.
    SENT = tuple(number for number in host_isolation.STOP_SIGNALS if number != signal.SIGQUIT)
    # Prints SIGQUIT's disposition.
    QUIT = "import signal; print('default' if signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL else 'ignored')"

    # Says it is ready, then waits for the test's go, which only an ignored stop reaches.
    CHILD = ("import os, sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\n(here / 'ready').touch()\n"
             "began = time.monotonic()\n"
             "while not (here / 'go').exists() and time.monotonic() - began < 120: time.sleep(0.01)")

    def stopped(self, number, **options):
        """The child's status after it is sent number and then told to go."""
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            child = subprocess.Popen([sys.executable, "-I", "-c", self.CHILD, directory], **options)
            self.addCleanup(lambda: child.poll() is None and child.kill())
            deadline = time.monotonic() + stretched(30)
            while not (here / "ready").exists():
                self.assertIsNone(child.poll(), "the child ended before it was ready")
                self.assertLess(time.monotonic(), deadline, "the child was never ready")
                time.sleep(0.01)
            # An ignored signal is discarded when sent, so the go comes after it either way.
            child.send_signal(number)
            (here / "go").touch()
            return child.wait(stretched(30))

    def test_a_child_started_with_default_signals_is_stopped_though_its_runner_ignores_them(self):
        for number in host_isolation.STOP_SIGNALS:
            self.addCleanup(signal.signal, number, signal.signal(number, signal.SIG_IGN))
        self.assertEqual(set(self.SENT) | {signal.SIGQUIT}, set(host_isolation.STOP_SIGNALS))
        for number in self.SENT:
            with self.subTest(signal=number.name):
                self.assertEqual(self.stopped(number, preexec_fn=host_isolation.default_signals), -number)
                # The negative control: without it the child inherits the ignore and ends at the go.
                self.assertEqual(self.stopped(number), 0)
        with self.subTest(signal="SIGQUIT"):
            disposition = lambda **options: subprocess.run([sys.executable, "-I", "-c", self.QUIT], capture_output=True,
                                                           text=True, timeout=stretched(30), **options).stdout.strip()
            self.assertEqual(disposition(preexec_fn=host_isolation.default_signals), "default")
            self.assertEqual(disposition(), "ignored")


class StretchedTests(unittest.TestCase):
    def test_a_bound_stretches_by_the_load_per_core_and_never_shrinks(self):
        cores = os.cpu_count() or 1
        # With no busy share to doubt a low load by (waiting.stretch_reading, vocaro/queuekeeper#43).
        for load, expected in ((0.0, 2), (cores / 2, 2), (cores, 2), (3 * cores, 6)):
            waiting.forget_loads()
            with self.subTest(load=load), patch.object(host_isolation.os, "getloadavg", return_value=(load,) * 3), \
                    patch.object(waiting, "busy_now", return_value=None):
                self.assertAlmostEqual(stretched(2), expected)

    def test_a_stretched_bound_still_fails_a_test_that_really_hangs(self):
        """The negative control: the stretch is finite, so a test that really hangs fails at its bound instead of
        holding the suite, and a test that ends passes under the same load."""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "test_hangs.py").write_text(HANGS)
            environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(TESTS), str(TESTS.parent / "src/python")])}
            result = subprocess.run([sys.executable, "-m", "unittest", "-v", "test_hangs"], cwd=directory,
                                    env=environment, capture_output=True, text=True, timeout=stretched(120))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Ran 3 tests", result.stderr)
        self.assertIn("FAILED (failures=1, errors=1)", result.stderr)
        self.assertRegex(result.stderr, r"test_a_command_that_hangs \(test_hangs\.Hangs\.test_a_command_that_hangs\) "
                                         r"\.\.\. (bound \S+\n)?ERROR")
        self.assertIn("TimeoutExpired: Command '['sleep', '3600']' timed out after", result.stderr)
        self.assertRegex(result.stderr, r"test_a_wait_that_never_ends .* FAIL")
        self.assertIn("what it waited for never happened", result.stderr)
        self.assertRegex(result.stderr, r"test_a_command_that_ends .* ok")
        # The bound it failed at was stretched: four times 0.25 s at least.
        self.assertGreaterEqual(float(re.search(r"bound (\S+)\n", result.stderr).group(1)), 1)


# Imports each step named, in a process of its own, and prints which plugins that loaded and which hooks they hold.
# A step "-NAME" makes the package NAME fail to import, as where an optional plugin is not installed.
COMPOSED = """
import importlib, json, sys
sys.path[:0] = sys.argv[1:3]
steps, then = json.loads(sys.argv[3]), sys.argv[4]

class Missing:
    def __init__(self, package): self.package = package
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == self.package: raise ModuleNotFoundError(f"No module named {name!r}", name=name)

for step in steps:
    if step.startswith("-"): sys.meta_path.insert(0, Missing(step[1:]))
    else: importlib.import_module(step)
from queuekeeper import plugins

def held(value):
    if isinstance(value, dict): return [name for pair in value.items() for item in pair for name in held(item)]
    if isinstance(value, (list, tuple, set, frozenset)): return [name for item in value for name in held(item)]
    value = getattr(value, "func", value)
    named = value if callable(value) else type(value)
    module = getattr(named, "__module__", None) or ""
    return [f"{module}.{named.__qualname__}"] if module.startswith("queuekeeper_") else []

hooks = {name: sorted(held(value)) for name, value in vars(plugins).items() if name.isupper() and held(value)}
platforms = sys.modules.get("queuekeeper_mobile.platforms")
result = {"loaded": sorted({name.partition(".")[0] for name in sys.modules if name.startswith("queuekeeper_")}),
          "hooks": hooks, "platforms": sorted(each.name for each in platforms.PLATFORMS) if platforms else [],
          "declared": {step: list(sys.modules[step].REGISTERS) for step in steps
                       if step in sys.modules and hasattr(sys.modules[step], "REGISTERS")}}
exec(then)
print(json.dumps(result))
"""


def owners(composed):
    return {name.partition(".")[0] for names in composed["hooks"].values() for name in names}


class PluginFixtureTests(unittest.TestCase):
    """What each fixture registers, and that nothing else does (vocaro/queuekeeper#629)."""

    def composed(self, *steps, then=""):
        done = subprocess.run([sys.executable, "-c", COMPOSED, str(TESTS), str(TESTS.parent / "src/python"),
                               json.dumps(steps), then], capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def test_the_integration_bootstrap_registers_no_plugin(self):
        for steps in (["integration"], ["integration", "integration.test_pins"]):
            with self.subTest(steps):
                composed = self.composed(*steps)
                self.assertEqual((composed["loaded"], composed["hooks"]), ([], {}),
                                 "the integration bootstrap must register no plugin: import the fixture from "
                                 "test_support in the module that needs one")

    def test_each_fixture_registers_exactly_what_it_declares(self):
        fixtures = sorted(path.stem for path in (TESTS / "test_support").glob("*_host.py")) + ["plugins"]
        self.assertGreaterEqual(set(fixtures), {"android_host", "apple_host", "desktop_host", "mobile_host"})
        for fixture in fixtures:
            with self.subTest(fixture):
                composed = self.composed("integration", f"test_support.{fixture}")
                declared = set(composed["declared"][f"test_support.{fixture}"])
                self.assertEqual((set(composed["loaded"]), owners(composed)), (declared, declared))
                for slot, names in composed["hooks"].items():
                    # A mapping may hold one function as both a key and its value.
                    if isinstance(getattr(plugins, slot), list):
                        self.assertEqual(sorted(set(names)), names, f"{slot} holds a hook twice")

    def test_the_order_of_imports_does_not_change_what_is_registered(self):
        for first, second in (("test_support.apple_host", "test_support.desktop_host"),
                              ("test_support.apple_host", "test_support.android_host"),
                              ("integration.test_pins", "integration.test_lane_wait")):
            with self.subTest((first, second)):
                forward = self.composed("integration", first, second)
                backward = self.composed("integration", second, first)
                self.assertEqual({**forward, "declared": None}, {**backward, "declared": None})
        # A combined run holds what its modules asked for and no more.
        focused = self.composed("integration", "integration.test_lane_wait")
        combined = self.composed("integration", "integration.test_pins", "integration.test_lane_wait")
        self.assertEqual(focused, combined)
        self.assertEqual(owners(focused), {"queuekeeper_mac_desktop"})

    def test_a_plugin_no_fixture_asked_for_is_absent_and_a_composed_one_is_there(self):
        parse = ("from queuekeeper import config\n"
                 "try: config.parse(json.dumps({'schemaVersion': 1, 'name': 'P', 'plugins': %s, "
                 "'simulatorPool': 'P'})); result['refused'] = None\n"
                 "except ValueError as error: result['refused'] = str(error)")
        alone = self.composed("integration", "test_support.desktop_host", then=parse % [])
        self.assertIn("list queuekeeper_apple in plugins", alone["refused"])
        self.assertNotIn("queuekeeper_apple", alone["loaded"])
        together = self.composed("integration", "test_support.plugins", then=parse % ["queuekeeper_apple"])
        self.assertIsNone(together["refused"])
        self.assertEqual(owners(together), {"queuekeeper_mac_desktop", "queuekeeper_mobile", "queuekeeper_apple"})
        # Where the plugin is not installed, its fixture fails loudly and the others still compose.
        refused = ("try: import test_support.apple_host\n"
                   "except ModuleNotFoundError as error: result['missing'] = error.name")
        without = self.composed("integration", "-queuekeeper_apple", "test_support.desktop_host", then=refused)
        self.assertEqual((without["missing"], owners(without)), ("queuekeeper_apple", {"queuekeeper_mac_desktop"}))


# Prints, for each host_isolation.GUARDS module, which module defined each function that reaches the host.
REACHES = """
import importlib, json, sys
sys.path[:0] = sys.argv[1:3]
order, modules = sys.argv[3], json.loads(sys.argv[4])
if order in ("isolation first", "reloaded"): import host_isolation
from queuekeeper.checkout import activate
activate()
imported = [importlib.import_module(name) for name in modules]
if order == "plugin first": import host_isolation
if order == "reloaded": imported = [importlib.reload(module) for module in imported]
from queuekeeper import plugins
print(json.dumps({"reaches": {module.__name__: {name: getattr(module, name).__module__
                                                for name in ("run", "change", "alive") if hasattr(module, name)}
                              for module in imported},
                  "registered": [name for name, value in vars(plugins).items()
                                 if name in ("BEFORE_LANE", "AROUND_RUN", "DOCTOR", "LANE_KEYS") and value]}))
"""


class GuardTests(unittest.TestCase):
    """A plugin's reach to the host is replaced when its module is imported, whatever fixtures a suite chose."""
    # What each guarded module has that reaches the host; a new one belongs in host_isolation.GUARDS.
    REACHES = {"queuekeeper_mac_desktop.crash_alerts": {"run", "change"},
               "queuekeeper_mac_desktop.notification_center": {"run"},
               "queuekeeper_mac_desktop.opened_apps": {"run", "alive"},
               "queuekeeper_apple.device_notifications": {"run"}}

    def reaches(self, order):
        done = subprocess.run([sys.executable, "-c", REACHES, str(TESTS), str(TESTS.parent / "src/python"), order,
                               json.dumps(sorted(self.REACHES))], capture_output=True, text=True,
                              timeout=stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def test_every_guarded_function_is_a_stand_in_however_its_module_is_imported(self):
        self.assertEqual(set(host_isolation.GUARDS), set(self.REACHES))
        expected = {module: dict.fromkeys(names, "host_isolation") for module, names in self.REACHES.items()}
        for order in ("isolation first", "plugin first", "reloaded"):
            with self.subTest(order):
                seen = self.reaches(order)
                self.assertEqual(seen["reaches"], expected,
                                 "a plugin module's reach to the host has no stand-in: add it to "
                                 "host_isolation.GUARDS")
                self.assertEqual(seen["registered"], [])

    def test_without_host_isolation_the_functions_are_the_real_ones(self):
        # The control: each module has every function named, and none is a stand-in until host_isolation makes it one,
        # so the check above would see a missing guard.
        reaches = self.reaches("never")["reaches"]
        self.assertEqual({module: set(found) for module, found in reaches.items()}, self.REACHES)
        self.assertNotIn("host_isolation", [made for found in reaches.values() for made in found.values()])


if __name__ == "__main__":
    unittest.main()
