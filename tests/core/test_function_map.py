"""The function map that narrows a `qk unittest` gate to the test classes a change reaches (vocaro/queuekeeper#378)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import config, function_recorder, function_map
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

    def test_a_new_method_or_decorated_function_counts_as_a_change_to_the_module(self):
        source = body("src/pkg/other.py") + "\n\n@staticmethod\ndef added():\n    return 1\n"
        picked = self.choose(self.commit(**{"src/pkg/other.py": source}))
        self.assertIn("test_c.Plain", picked["names"])

    def test_a_comment_or_blank_line_changes_no_class(self):
        commit = self.commit(**{"src/pkg/other.py": "# a note\n" + body("src/pkg/other.py")})
        with self.assertRaisesRegex(function_map.Whole, "no class entered or read anything"):
            self.choose(commit)

    def test_a_data_file_chooses_the_classes_that_read_it(self):
        picked = self.choose(self.commit(**{"data/b.json": '{"b": 1, "c": 2}'}))
        self.assertEqual(picked["names"], ["test_a.B", "test_c.Isolated"])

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


if __name__ == "__main__":
    unittest.main()
