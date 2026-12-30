"""The function map that narrows a `qk unittest` gate to the test classes a change reaches (vocaro/queuekeeper#378)."""
import json
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import config, function_recorder, function_map, plugins
import host_isolation

GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

FILES = {
    "tests/host_isolation.py": "",
    "tests/test_a.py": """
        import host_isolation
        import json, unittest
        from pathlib import Path
        from pkg import mod
        ROOT = Path(__file__).resolve().parents[1]


        class A(unittest.TestCase):
            def test_f(self):
                self.assertEqual(mod.f(), 1)


        class B(unittest.TestCase):
            def test_g(self):
                self.assertEqual(mod.g(), 2)
                self.assertEqual(json.loads((ROOT / "data/b.json").read_text()), {"b": 1})
        """,
    "tests/test_c.py": """
        import host_isolation
        import subprocess, sys, unittest
        from pkg import other


        class Child(unittest.TestCase):
            def test_child(self):
                subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); from pkg import child; child.run()"], check=True,
                               cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]))


        class Isolated(unittest.TestCase):
            def test_isolated(self):
                subprocess.run([sys.executable, "-I", "-c", "print(1)"], check=True)


        class Plain(unittest.TestCase):
            def test_plain(self):
                self.assertEqual(other.h(), 3)
        """,
    "src/pkg/__init__.py": "",
    "src/pkg/mod.py": """
        LIMIT = 5


        def f():
            return 1


        def g():
            return 2


        def unused():
            return 4
        """,
    "src/pkg/other.py": """
        def h():
            return 3
        """,
    "src/pkg/child.py": """
        def run():
            return 7
        """,
    ".gitignore": ".build/\n__pycache__/\n",
    "data/b.json": '{"b": 1}',
    "data/unread.txt": "x",
}
# The tests import the package the way the checkout's own do: its source folder on sys.path.
FILES["tests/host_isolation.py"] = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"


def body(name):
    """The text of one of the repository's files as it is written."""
    return textwrap.dedent(FILES[name]).lstrip("\n")


def git(root, *arguments):
    done = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True,
                          env={**os.environ, **GIT}, stdin=subprocess.DEVNULL)
    if done.returncode: raise AssertionError(done.stderr)
    return done.stdout.strip()


class Repository(unittest.TestCase):
    """A small repository whose whole run is recorded once, then changed commit by commit."""
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name).resolve() / "repo"
        for name, text in FILES.items():
            path = cls.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text).lstrip("\n"))
        git(cls.root, "init", "-q", "-b", "main")
        git(cls.root, "add", "-A")
        git(cls.root, "commit", "-q", "-m", "first")
        cls.first = git(cls.root, "rev-parse", "HEAD")
        out = Path(cls.directory.name) / "map.json.gz"
        script = f"import sys; sys.path.insert(0, {str(SOURCE)!r}); from queuekeeper import parallel; " \
                 f"sys.exit(parallel.unittest_main(['-s', 'tests', '--split', 'class', '--record-map', {str(out)!r}]))"
        environment = {key: value for key, value in os.environ.items() if not key.startswith("QUEUEKEEPER_FUNCTION")}
        cls.run_output = subprocess.run([sys.executable, "-c", script], cwd=cls.root, capture_output=True, text=True,
                                        env={**environment, "PYTHONPATH": ""})
        cls.map = function_map.read(out)
        if cls.map is not None: cls.map["commit"] = cls.first
        cls.out = out

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def functions(self, name):
        return {tuple(self.map["functions"][index]) for index in self.map["classes"][name]["functions"]}

    def commit(self, **changes):
        """Check out a new commit on the first with the given files changed, and return it."""
        git(self.root, "checkout", "-q", "--detach", self.first)
        for name, text in changes.items():
            path = self.root / name
            if text is None: path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(text).lstrip("\n"))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "change")
        return git(self.root, "rev-parse", "HEAD")

    def choose(self, commit, unread=lambda path: False):
        return function_map.choose(self.root, "gate", commit, ("tests", None), unread, found=self.map)


class Recording(Repository):
    def test_the_run_passed_and_wrote_a_map(self):
        self.assertEqual(self.run_output.returncode, 0, self.run_output.stdout + self.run_output.stderr)
        self.assertIsNotNone(self.map)
        self.assertEqual(sorted(self.map["classes"]), ["test_a.A", "test_a.B", "test_c.Child", "test_c.Isolated",
                                                        "test_c.Plain"])

    def test_each_class_has_the_repository_functions_it_entered(self):
        self.assertIn(("src/pkg/mod.py", "f"), self.functions("test_a.A"))
        self.assertNotIn(("src/pkg/mod.py", "g"), self.functions("test_a.A"))
        self.assertIn(("src/pkg/mod.py", "g"), self.functions("test_a.B"))
        self.assertIn(("tests/test_a.py", "A.test_f"), self.functions("test_a.A"))
        self.assertNotIn(("src/pkg/mod.py", "unused"), self.functions("test_a.B"))

    def test_each_function_the_map_names_has_the_lines_it_spans(self):
        index = self.map["functions"].index(["src/pkg/mod.py", "f"])
        self.assertEqual(self.map["ranges"][index], [4, 5])
        self.assertEqual(len(self.map["ranges"]), len(self.map["functions"]))

    def test_a_class_has_the_modules_its_process_loaded_and_the_files_it_read(self):
        entry = self.map["classes"]["test_a.B"]
        self.assertIn("src/pkg/mod.py", [self.map["paths"][index] for index in entry["modules"]])
        self.assertIn("data/b.json", [self.map["paths"][index] for index in entry["files"]])
        self.assertNotIn("data/b.json", [self.map["paths"][index] for index in self.map["classes"]["test_a.A"]["files"]])

    def test_functions_a_child_python_process_enters_belong_to_the_class_that_started_it(self):
        self.assertIn(("src/pkg/child.py", "run"), self.functions("test_c.Child"))
        self.assertNotIn(("src/pkg/child.py", "run"), self.functions("test_c.Plain"))
        self.assertFalse(self.map["classes"]["test_c.Child"]["opaque"])

    def test_a_child_that_cannot_record_leaves_its_class_opaque(self):
        self.assertTrue(self.map["classes"]["test_c.Isolated"]["opaque"])
        self.assertFalse(self.map["classes"]["test_c.Plain"]["opaque"])


class Folders(unittest.TestCase):
    def test_a_folder_listed_with_a_trailing_separator_is_named_without_one(self):
        """Path.rglob lists its starting folder so, and no changed file's folder ends in one (vocaro/queuekeeper#607)."""
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            state = function_recorder.State(root, root, None)
            self.assertEqual(state.relative(f"{root}/src/pkg/"), "src/pkg")
            self.assertEqual(state.relative(f"{root}/"), ".")


class Choosing(Repository):
    def test_a_change_inside_one_function_chooses_the_classes_that_entered_it(self):
        commit = self.commit(**{"src/pkg/mod.py": body("src/pkg/mod.py").replace("return 1", "return 1  # now\n    x = 0")})
        picked = self.choose(commit)
        self.assertEqual(picked["names"], ["test_a.A", "test_c.Isolated"])
        self.assertEqual((picked["selected"], picked["total"]), (2, 5))

    def test_a_change_to_module_level_code_chooses_every_class_that_imported_the_module(self):
        commit = self.commit(**{"src/pkg/mod.py": body("src/pkg/mod.py").replace("LIMIT = 5", "LIMIT = 6")})
        picked = self.choose(commit)
        self.assertEqual(picked["names"], ["test_a.A", "test_a.B", "test_c.Isolated"])

    def test_a_new_function_nothing_calls_chooses_nothing_of_its_own(self):
        commit = self.commit(**{"src/pkg/other.py": body("src/pkg/other.py") + "\n\ndef added():\n    return 1\n"})
        with self.assertRaisesRegex(function_map.Whole, "no class entered or read anything"):
            self.choose(commit)

    def test_a_narrowed_run_fails_for_a_module_it_does_not_choose_that_the_change_keeps_from_importing(self):
        """No class enters a function that a module only imports, so removing it chooses none (vocaro/queuekeeper#730)."""
        importing = body("tests/test_c.py").replace("from pkg import other\n",
                                                      "from pkg import other\nfrom pkg.mod import unused\n")
        found = {**self.map, "commit": self.commit(**{"tests/test_c.py": importing})}
        changed = {"src/pkg/mod.py": body("src/pkg/mod.py").replace("\n\ndef unused():\n    return 4\n", "").replace(
            "return 1", "return 1 + 0")}
        for name, text in changed.items(): (self.root / name).write_text(text)
        git(self.root, "commit", "-aqm", "second")
        picked = function_map.choose(self.root, "gate", git(self.root, "rev-parse", "HEAD"), ("tests", None),
                                     lambda path: False, found={**found, "classes": {
                                         name: {**entry, "opaque": False} for name, entry in found["classes"].items()}})
        self.assertEqual(picked["names"], ["test_a.A"])
        self.assertEqual(picked["arguments"], ["test_a.A", "--require-imports"])
        def run(words):
            done = subprocess.run([sys.executable, str(SOURCE.parents[1] / "scripts/qk"), "unittest", "--unadmitted", "-s",
                                   "tests", *words],
                                  cwd=self.root, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": ""})
            return done.returncode, done.stderr + done.stdout
        status, output = run(picked["arguments"])
        self.assertEqual(status, 1, output)
        self.assertIn("test_c failed to import in discovery", output)
        self.assertEqual(run(picked["names"])[0], 0)  # the control: by name alone the module does not count

    def test_a_new_method_or_decorated_function_counts_as_a_change_to_the_module(self):
        source = body("src/pkg/other.py") + "\n\n@staticmethod\ndef added():\n    return 1\n"
        picked = self.choose(self.commit(**{"src/pkg/other.py": source}))
        self.assertIn("test_c.Plain", picked["names"])

    def test_a_comment_or_blank_line_changes_no_class(self):
        commit = self.commit(**{"src/pkg/other.py": "# a note\n" + body("src/pkg/other.py")})
        with self.assertRaisesRegex(function_map.Whole, "no class entered or read anything"):
            self.choose(commit)

    def test_a_file_in_a_new_folder_chooses_the_classes_that_listed_the_folder_above(self):
        """A check that searches the source tree for .py files listed only the folders there were
        (vocaro/queuekeeper#607)."""
        found = copy.deepcopy(self.map)
        found["classes"]["test_c.Plain"]["dirs"].append(len(found["paths"]))
        found["paths"].append("data")   # a folder no class's imports listed
        picked = function_map.choose(self.root, "gate", self.commit(**{"data/new/deeper/mod.py": "x = 1\n"}),
                                     ("tests", None), lambda path: False, found=found)
        self.assertIn("test_c.Plain", picked["names"])
        self.assertNotIn("test_a.A", picked["names"])

    def test_a_data_file_chooses_the_classes_that_read_it(self):
        picked = self.choose(self.commit(**{"data/b.json": '{"b": 1, "c": 2}'}))
        self.assertEqual(picked["names"], ["test_a.B", "test_c.Isolated"])

    def test_tests_that_must_run_join_the_selection_by_their_whole_module(self):
        commit = self.commit(**{"data/b.json": '{"b": 1, "c": 2}'})
        def choose(*names):
            return function_map.choose(self.root, "gate", commit, ("tests", None), lambda path: False, found=self.map,
                                       always=dict.fromkeys(names, "the lists lane's tests"))
        for name in ("test_a", "test_a.A"):
            with self.subTest(name=name):
                picked = choose(name)
                self.assertEqual(picked["names"], ["test_a", "test_c.Isolated"])
                self.assertEqual((picked["selected"], picked["why"]["test_a"]), (3, "the lists lane's tests"))
        with self.assertRaisesRegex(function_map.Whole, "test_gone, which must run, is in no test module"):
            choose("test_gone")

    def test_a_data_file_no_class_read_runs_the_whole_lane(self):
        with self.assertRaisesRegex(function_map.Whole, "data/unread.txt changed, and no class was seen to read it"):
            self.choose(self.commit(**{"data/unread.txt": "y"}))

    def test_a_path_that_no_test_can_read_is_left_out(self):
        picked = self.choose(self.commit(**{"data/unread.txt": "y", "src/pkg/mod.py": body("src/pkg/mod.py").replace(
            "return 2", "return 2  # g")}), unread=lambda path: path.startswith("data/unread"))
        self.assertEqual(picked["names"], ["test_a.B", "test_c.Isolated"])

    def test_the_lane_configuration_runs_the_whole_lane(self):
        with self.assertRaisesRegex(function_map.Whole, "holds every lane's command"):
            self.choose(self.commit(**{"queuekeeper.json": "{}"}))

    def test_a_class_a_change_adds_to_a_test_module_runs_with_the_module(self):
        extra = body("tests/test_a.py") + "\n\nclass D(unittest.TestCase):\n    def test_d(self):\n        pass\n"
        picked = self.choose(self.commit(**{"tests/test_a.py": extra}))
        self.assertIn("test_a", picked["names"])
        self.assertNotIn("test_a.A", picked["names"])

    def test_a_new_test_module_runs_whole(self):
        added = "import host_isolation\nimport unittest\n\n\nclass E(unittest.TestCase):\n    def test_e(self):\n        pass\n"
        picked = self.choose(self.commit(**{"tests/test_e.py": added}))
        self.assertIn("test_e", picked["names"])

    def test_a_removed_test_module_names_none_of_its_classes(self):
        picked = self.choose(self.commit(**{"tests/test_c.py": None, "src/pkg/mod.py": body("src/pkg/mod.py").replace(
            "return 1", "return 1  # now\n    x = 0")}))
        self.assertEqual(picked["names"], ["test_a.A"])

    def test_the_whole_lane_runs_when_the_changes_reach_every_class(self):
        commit = self.commit(**{"tests/host_isolation.py": body("tests/host_isolation.py") + "\nx = 1\n"})
        with self.assertRaisesRegex(function_map.Whole, "every class"):
            self.choose(commit)

    def test_the_reason_names_the_files_and_top_level_lines_that_reached_the_most_classes(self):
        commit = self.commit(**{"tests/host_isolation.py": body("tests/host_isolation.py") + "x = 1\ny = 2\n",
                                "data/b.json": '{"b": 1, "c": 2}'})
        with self.assertRaises(function_map.Whole) as raised:
            self.choose(commit)
        self.assertEqual(str(raised.exception),
                         "the changes reach every class, most of them by tests/host_isolation.py changed at its top "
                         "level, line 4 `x = 1` and 1 more: 5 of 5 classes; data/b.json changed, which classes read: "
                         "1 of 5 classes")


class Keeping(unittest.TestCase):
    def test_a_map_is_kept_by_lane_and_commit_and_found_within_the_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            git(root, "init", "-q", "-b", "main")
            (root / "a").write_text("1")
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "one")
            first = git(root, "rev-parse", "HEAD")
            with self.assertRaisesRegex(function_map.Whole, "no map of gate has been recorded"):
                function_map.newest(root, "gate", first, 5)
            source = root / "m.gz"
            function_map.write(source, {"version": function_map.VERSION, "functions": [], "paths": [], "classes": {}})
            function_map.keep(root, "gate", first, source)
            (root / "a").write_text("2")
            git(root, "commit", "-q", "-am", "two")
            (root / "a").write_text("3")
            git(root, "commit", "-q", "-am", "three")
            found, behind = function_map.newest(root, "gate", git(root, "rev-parse", "HEAD"), 5)
            self.assertEqual((found["commit"], behind), (first, 2))
            with self.assertRaisesRegex(function_map.Whole, "2 commits behind, more than its limit of 1"):
                function_map.newest(root, "gate", git(root, "rev-parse", "HEAD"), 1)


class Settings(unittest.TestCase):
    def test_testMap_is_true_false_or_a_limit(self):
        self.assertEqual(function_map.settings({"testMap": True}), (True, function_map.MAX_COMMITS))
        self.assertEqual(function_map.settings({"testMap": {"maxCommits": 7}}), (True, 7))
        self.assertEqual(function_map.settings({"testMap": False})[0], False)
        self.assertEqual(function_map.settings({})[0], False)
        for bad in ("yes", {"maxCommits": 0}, {"other": 1}, {"maxCommits": "3"}):
            with self.assertRaises(ValueError): function_map.validate("gate", bad)

    def test_only_a_qk_unittest_lane_records(self):
        self.assertTrue(function_map.records({"testMap": True, "command": ["qk", "unittest", "-s", "tests"]}))
        self.assertFalse(function_map.records({"testMap": True, "command": ["swift", "test"]}))
        self.assertFalse(function_map.records({"command": ["qk", "unittest"]}))
        self.assertFalse(function_map.records({"testMap": True, "command": ["qk", "unittest", "--record-map", "x"]}))

    def test_the_configuration_parser_takes_the_key(self):
        parsed = config.parse(json.dumps({"schemaVersion": 1, "name": "p", "lanes": {"gate": {
            "command": ["qk", "unittest"], "testMap": {"maxCommits": 9}}}}))
        self.assertEqual(parsed["lanes"]["gate"]["testMap"], {"maxCommits": 9})
        with self.assertRaisesRegex(ValueError, "testMap"):
            config.parse(json.dumps({"schemaVersion": 1, "name": "p", "lanes": {"gate": {
                "command": ["qk", "unittest"], "testMap": "yes"}}}))


class Recorder(unittest.TestCase):
    def test_a_child_that_could_not_record_before_any_test_marks_only_its_shards_classes(self):
        def bucket(opaque=False):
            return {"functions": [], "files": [], "dirs": [], "opaque": opaque}

        with tempfile.TemporaryDirectory() as folder:
            def record(name, **fields):
                Path(folder, name + function_recorder.RECORD_SUFFIX).write_text(json.dumps(fields))

            record("shard-1", owner=None, pid=10, opaque=False, modules=[], buckets={"m.A": bucket(), "<import>": bucket()})
            record("shard-2", owner=None, pid=20, opaque=False, modules=[], buckets={"n.B": bucket(), "<import>": bucket()})
            record("child-1", owner="<import>", parent=10, pid=11, opaque=True, modules=[],
                   buckets={"<import>": bucket(True)})
            found = function_map.aggregate(folder)
        self.assertTrue(found["classes"]["m.A"]["opaque"])
        self.assertFalse(found["classes"]["n.B"]["opaque"])

    def test_a_child_that_asks_for_isolation_does_not_reach_the_record(self):
        state = function_recorder.State("/map", "/root", None)
        recording = {function_recorder.VARIABLE: "/map", "PYTHONPATH": os.pathsep.join(["/x", "/map"])}
        self.assertTrue(function_recorder.reaches(["python3", "-c", "1"], recording, state))
        self.assertFalse(function_recorder.reaches(["python3", "-I", "-c", "1"], None, state))
        self.assertFalse(function_recorder.reaches(["python3", "-sE", "-c", "1"], None, state))
        self.assertFalse(function_recorder.reaches(["python3", "-c", "1"], {"PATH": "/usr/bin"}, state))
        self.assertTrue(function_recorder.reaches(["python3", "-c", "1"], {
            function_recorder.VARIABLE: "/map", "PYTHONPATH": os.pathsep.join(["/x", "/map"])}, state))

    def test_what_may_run_python_is_told_from_what_cannot(self):
        self.assertTrue(function_recorder.python_like([sys.executable, "-c", "1"]))
        self.assertTrue(function_recorder.python_like(["/x/scripts/qk", "run"]))
        self.assertTrue(function_recorder.python_like(["sh", "-c", "python3 x.py"]))
        self.assertFalse(function_recorder.python_like(["git", "status"]))


SWIFT = "".join(f"line {number}\n" for number in range(1, 31))


class RangeFixture(unittest.TestCase):
    """A small Swift repository and the map of a plugin's recorder over it."""
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name).resolve() / "repo"
        (cls.root / "Sources").mkdir(parents=True)
        (cls.root / "Sources/A.swift").write_text(SWIFT)
        (cls.root / "Sources/Other.swift").write_text(SWIFT)
        git(cls.root, "init", "-q", "-b", "main")
        git(cls.root, "add", "-A")
        git(cls.root, "commit", "-q", "-m", "first")
        cls.first = git(cls.root, "rev-parse", "HEAD")
        # alpha spans lines 5-10 and beta 15-20, in A.swift; T1 entered alpha, T2 beta, T3 only a function of Other.swift,
        # and T4 alpha and outer, which holds it.
        cls.recorded = {
            "T1": {"functions": [["Sources/A.swift", "alpha", 5, 10]]},
            "T2": {"functions": [["Sources/A.swift", "beta", 15, 20]]},
            "T3": {"functions": [["Sources/Other.swift", "gamma", 1, 3]]},
            "T4": {"functions": [["Sources/A.swift", "alpha", 5, 10], ["Sources/A.swift", "outer", 4, 11]]},
        }
        cls.map = function_map.assemble(function_map.normalize(cls.recorded))
        cls.map["commit"] = cls.first

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def commit(self, edit, path="Sources/A.swift"):
        git(self.root, "checkout", "-q", "--detach", self.first)
        lines = (self.root / path).read_text().splitlines(keepends=True)
        (self.root / path).write_text("".join(edit(lines)))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "change")
        return git(self.root, "rev-parse", "HEAD")

    def reach(self, head, found=None):
        reach = function_map.Reach(found or self.map, self.root, self.first, head, lambda path: False, {})
        reach.run(function_map.changed_files(self.root, self.first, head))
        return set(reach.chosen)

    def change(self, edit, found=None):
        return self.reach(self.commit(edit), found)


class Ranges(RangeFixture):
    """A file that is not Python is placed by the lines a plugin's recorder gave for the functions it saw."""
    def test_a_change_inside_a_function_reaches_the_classes_that_entered_it(self):
        self.assertEqual(self.change(lambda lines: [*lines[:6], "changed\n", *lines[7:]]), {"T1", "T4"})
        self.assertEqual(self.change(lambda lines: [*lines[:16], "changed\n", *lines[17:]]), {"T2"})

    def test_an_insertion_between_two_lines_of_a_function_is_inside_it(self):
        self.assertEqual(self.change(lambda lines: [*lines[:7], "added\n", *lines[7:]]), {"T1", "T4"})

    def test_a_change_outside_every_function_reaches_every_class_that_entered_anything_in_the_file(self):
        self.assertEqual(self.change(lambda lines: [*lines[:24], "changed\n", *lines[25:]]), {"T1", "T2", "T4"})

    def test_a_function_s_first_line_and_an_insertion_beside_it_are_not_inside_it(self):
        # Line 5 is alpha's first, and inside outer (4-11): the classes of outer alone would leave out alpha's.
        self.assertEqual(self.change(lambda lines: [*lines[:4], "changed\n", *lines[5:]]), {"T1", "T2", "T4"})
        self.assertEqual(self.change(lambda lines: [*lines[:11], "added\n", *lines[11:]]), {"T1", "T2", "T4"})

    def test_one_change_outside_a_function_among_changes_inside_one_widens_the_file(self):
        edit = lambda lines: [*lines[:6], "changed\n", *lines[7:24], "changed\n", *lines[25:]]
        self.assertEqual(self.change(edit), {"T1", "T2", "T4"})

    def test_a_map_without_ranges_reaches_every_class_that_entered_anything_in_the_file(self):
        old = {key: value for key, value in self.map.items() if key != "ranges"}
        self.assertEqual(self.change(lambda lines: [*lines[:6], "changed\n", *lines[7:]], old), {"T1", "T2", "T4"})

    def test_a_file_no_class_entered_anything_in_runs_the_whole_lane(self):
        git(self.root, "checkout", "-q", "--detach", self.first)
        (self.root / "Sources/New.swift").write_text("x\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "more")
        with self.assertRaises(function_map.Whole):
            self.reach(git(self.root, "rev-parse", "HEAD"))

    def test_a_deleted_file_reaches_every_class_that_entered_anything_in_it(self):
        git(self.root, "checkout", "-q", "--detach", self.first)
        (self.root / "Sources/Other.swift").unlink()
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "delete")
        self.assertEqual(self.reach(git(self.root, "rev-parse", "HEAD")), {"T3"})

    def test_the_map_keeps_the_function_names_the_older_readers_know(self):
        self.assertEqual(self.map["functions"][0], ["Sources/A.swift", "alpha"])
        self.assertEqual(self.map["version"], function_map.VERSION)

    def test_a_python_file_of_a_lane_that_is_not_python_is_placed_by_range_like_any_other(self):
        (self.root / "tools").mkdir(exist_ok=True)
        git(self.root, "checkout", "-q", "--detach", self.first)
        (self.root / "tools/x.py").parent.mkdir(exist_ok=True)
        (self.root / "tools/x.py").write_text("def f():\n    return 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "tool")
        head = git(self.root, "rev-parse", "HEAD")
        reach = function_map.Reach(self.map, self.root, self.first, head, lambda path: False, {}, python=False)
        with self.assertRaises(function_map.Whole): reach.run(function_map.changed_files(self.root, self.first, head))

    def test_a_path_the_recorder_says_the_build_reads_whole_runs_the_whole_lane(self):
        head = self.commit(lambda lines: [*lines, "// x\n"], "Sources/Other.swift")
        reach = function_map.Reach(self.map, self.root, self.first, head, lambda path: False, {},
                                   runs_whole=lambda path: path.endswith("Other.swift"))
        with self.assertRaises(function_map.Whole): reach.run(function_map.changed_files(self.root, self.first, head))


class Narrowing(RangeFixture):
    """A lane a plugin's recorder records is narrowed by the classes the map names, and the others are left out."""
    class Skips(plugins.Recorder):
        def selection(self, lane, run, skip): return [word for name in skip for word in ("--skip-class", name)]

    def choice(self, edit, found=None):
        head = self.commit(edit)
        return function_map.choose_recorded(self.root, "gate", head, self.Skips(), lambda path: False,
                                            found=dict(found or self.map))

    def test_a_change_inside_a_function_runs_its_classes_and_skips_the_others_by_name(self):
        chose = self.choice(lambda lines: [*lines[:16], "changed\n", *lines[17:]])
        self.assertEqual(chose["names"], ["T2"])
        self.assertEqual(chose["arguments"], ["--skip-class", "T1", "--skip-class", "T3", "--skip-class", "T4"])
        self.assertEqual((chose["selected"], chose["total"]), (1, 4))

    def test_a_class_the_map_has_none_of_is_never_skipped(self):
        chose = self.choice(lambda lines: [*lines[:16], "changed\n", *lines[17:]])
        self.assertNotIn("T9", chose["arguments"])

    def test_a_class_that_could_not_be_traced_always_runs(self):
        found = json.loads(json.dumps(self.map))
        found["classes"]["T3"]["opaque"] = True
        self.assertEqual(self.choice(lambda lines: [*lines[:16], "changed\n", *lines[17:]], found)["names"], ["T2", "T3"])

    def test_changes_that_reach_every_class_run_the_whole_lane(self):
        with self.assertRaises(function_map.Whole):
            self.choice(lambda lines: [*lines[:6], "changed\n", *lines[7:]], {**self.map, "classes": {
                key: value for key, value in self.map["classes"].items() if key in ("T1", "T4")}})


class Hook(unittest.TestCase):
    """A plugin's recorder supplies a lane's recording and its map."""
    class Fake(plugins.Recorder):
        def __init__(self, output): self.output = output
        def records(self, lane): return lane.get("command", [""])[0] == "xcodebuild"
        def arguments(self, lane, results): return ["-enableCodeCoverage", "YES"]
        def environment(self, lane, results): return {"RECORD": str(results)}
        def read(self, lane, results):
            if isinstance(self.output, Exception): raise self.output
            return self.output

    def lane(self, command="xcodebuild"):
        return {"command": [command, "test"], "testMap": True}

    def test_a_plugin_s_recorder_records_a_lane_that_sets_testMap(self):
        fake = self.Fake({})
        with patch.object(plugins, "TEST_RECORDERS", [fake]):
            self.assertIs(function_map.recorder_of(self.lane()), fake)
            self.assertIsNone(function_map.recorder_of({"command": ["xcodebuild", "test"]}))
            self.assertIsNone(function_map.recorder_of(self.lane("make")))
            self.assertIsInstance(function_map.recorder_of({"testMap": True, "command": ["qk", "unittest"]}),
                                  function_map.PythonRecorder)

    def test_the_core_s_recorder_adds_record_map_and_writes_no_map_of_its_own(self):
        lane = {"testMap": True, "command": ["qk", "unittest"]}
        found = function_map.recorder_of(lane)
        self.assertEqual(found.arguments(lane, "/r"), ["--record-map", "/r/" + function_map.MAP_FILE])
        with tempfile.TemporaryDirectory() as results:
            self.assertIsNone(function_map.collect(found, lane, results))

    def test_what_a_recorder_read_is_written_as_the_map(self):
        output = {"T": {"functions": [["a.swift", "f", 2, 4]], "files": ["x.json"], "opaque": False}}
        with tempfile.TemporaryDirectory() as results:
            place = function_map.collect(self.Fake(output), self.lane(), results)
            found = function_map.read(place)
        self.assertEqual(found["functions"], [["a.swift", "f"]])
        self.assertEqual(found["ranges"], [[2, 4]])
        self.assertEqual(found["classes"]["T"]["opaque"], False)

    def test_nothing_or_something_unreadable_writes_no_map(self):
        bad = ({"T": {"functions": [["a.swift", "f", 4, 2]]}}, {"T": {"functions": [["a.swift", "f"]]}},
               {"T": {"functions": [["a.swift", "f", 0, 2]]}}, {"T": {"opaque": "no"}}, [], {}, None,
               RuntimeError("no profile"))
        for output in bad:
            with tempfile.TemporaryDirectory() as results:
                self.assertIsNone(function_map.collect(self.Fake(output), self.lane(), results), output)
                self.assertFalse((Path(results) / function_map.MAP_FILE).exists())


if __name__ == "__main__":
    unittest.main()
