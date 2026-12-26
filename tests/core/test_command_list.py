"""`qk --help` lists every command in one line under what it is for, and `qk help COMMAND` gives a command's own help.
A command that groups a platform's commands runs the one its first word names (plugins.add_group)."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import host_isolation  # noqa: F401
from queuekeeper import cli, command_list, config, plugins, resources, visibility


class CommandList(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def qk(self, *words):
        printed, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
            try: status = cli.main(["--project", str(self.root), *words])
            except SystemExit as stopped: status = stopped.code
        return status, printed.getvalue(), errors.getvalue()

    def test_every_command_is_listed_once(self):
        found = []
        def parsed(parser, *_):
            found.extend(next(action for action in parser._actions if action.dest == "action").choices)
            raise SystemExit(0)
        with patch.object(command_list.Parser, "parse_args", parsed): self.qk("doctor")
        listed = [name for commands in command_list.listed().values() for name in commands]
        self.assertCountEqual([*listed, *command_list.INTERNAL], found)

    def test_help_gives_each_command_one_line_under_its_heading(self):
        status, printed, _ = self.qk("--help")
        self.assertEqual(status, 0)
        self.assertEqual(self.qk("help"), (0, printed, ""))
        for heading, commands in command_list.CORE.items():
            self.assertIn(f"\n{heading}:\n", printed)
            for name, line in commands.items(): self.assertRegex(printed, rf"(?m)^  {name} +{line[:20]}")
        self.assertLessEqual(max(map(len, printed.splitlines())), 80)

    def test_a_plugins_command_goes_under_the_heading_it_names_or_under_other_commands(self):
        with patch.dict(plugins.COMMANDS, {"placed": ("one", None), "loose": ("two", None)}), \
                patch.dict(plugins.COMMAND_HEADINGS, {"placed": command_list.TEST}):
            listed = command_list.listed()
        self.assertEqual(listed[command_list.TEST]["placed"], "one")
        self.assertEqual(listed[command_list.OTHER], {"loose": "two"})

    def test_a_features_command_goes_with_what_shows_what_is_happening(self):
        with patch.dict(plugins.COMMANDS, {"hello": ("greet", None)}), \
                patch.object(visibility, "available", lambda: {"hello": "qk_hello"}):
            self.assertEqual(command_list.listed()[command_list.SEE]["hello"], "greet")

    def test_a_feature_that_is_off_is_named_with_how_to_turn_it_on(self):
        with patch.object(visibility, "available", lambda: {"hello": "qk_hello"}), \
                patch.object(visibility, "enabled", lambda: []):
            self.assertIn("Off until you run qk features enable NAME: hello", command_list.text())
            self.assertIn("hello is off; `qk features enable hello` turns it on", self.qk("hello")[2])

    def test_help_of_a_command_is_that_commands_own(self):
        for words in (["land"], ["queue", "status"], ["unittest"], ["features"]):
            with self.subTest(words=words):
                asked = self.qk("help", *words)
                self.assertEqual(asked, self.qk(*words, "--help"))
                self.assertEqual(asked[0], 0)
                self.assertIn(f"usage: qk {' '.join(words)}", asked[1].replace(f"--project {self.root} ", ""))

    def test_a_mistyped_command_is_told_the_nearest_and_not_every_command(self):
        status, _, errors = self.qk("lnad")
        self.assertEqual(status, 2)
        self.assertIn("invalid choice: 'lnad'", errors)
        self.assertIn("qk help lists the commands", errors)
        self.assertNotIn("choose from", errors)

    def test_admissions_alone_says_who_holds_and_waits_now(self):
        for words, given in (([], []), (["--json", "--here"], ["--json", "--here"]), (["now", "--here"], ["--here"])):
            with self.subTest(words=words), patch.object(resources, "now_main", return_value=0) as now:
                self.assertEqual(self.qk("admissions", *words)[0], 0)
                now.assert_called_once_with(given)
        with patch.object(resources, "report", return_value=0) as report:
            self.assertEqual(self.qk("admissions", "log")[0], 0)
            report.assert_called_once()
            self.assertEqual(self.qk("admissions", "--since", "2026-10-01")[0], 2)

    def test_a_group_runs_the_action_its_first_word_names_and_explains_the_rest(self):
        ran = []
        def action(name): return lambda arguments, project: ran.append((name, arguments, project)) or 7
        with patch.dict(plugins.COMMANDS), patch.dict(plugins.COMMAND_HEADINGS), patch.dict(plugins.GROUPS), \
                patch.object(plugins, "RUNNERS", set()):
            plugins.add_group("phone", "test phones, and list them", command_list.TEST,
                              {"tests": ("run the tests", action("tests")),
                               "list": ("list the phones", action("list"))},
                              runners=("tests",))
            self.assertEqual(plugins.RUNNERS, {("phone", "tests")})
            self.assertEqual(command_list.listed()[command_list.TEST]["phone"], "test phones, and list them")
            # What follows the action is the action's own, its --help too.
            self.assertEqual(self.qk("phone", "list", "--json", "--help")[0], 7)
            self.assertEqual(ran, [("list", ["--json", "--help"], str(self.root))])
            status, printed, _ = self.qk("phone", "--help")
            self.assertEqual((status, self.qk("help", "phone")[1]), (0, printed))
            for line in ("Test phones, and list them.", "run the tests", "list the phones"):
                self.assertIn(line, printed)
            for words, said in (([], "ACTION"), (["lst"], "invalid choice: 'lst'"), (["--json", "list"], "--json"),
                                (["--", "list"], "the action comes first")):
                with self.subTest(words=words):
                    status, _, errors = self.qk("phone", *words)
                    self.assertEqual(status, 2)
                    self.assertIn(said, errors)
            self.assertEqual(len(ran), 1)

    def test_a_lanes_command_is_found_by_all_the_words_that_name_it(self):
        at = config.queuekeeper_at
        self.assertEqual(at(["qk", "phone", "tests", "--one"], "phone", "tests"), 2)
        self.assertEqual(at(["python3", "scripts/qk", "--project", ".", "phone", "tests"], "phone", "tests"), 5)
        self.assertEqual(at(["qk", "unittest", "-s", "tests"], "unittest"), 1)
        for command in (["qk", "phone"], ["qk", "phone", "list"], ["qk", "tests"], ["phone", "tests"], ["qk"], None):
            with self.subTest(command=command): self.assertIsNone(at(command, "phone", "tests"))


if __name__ == "__main__":
    unittest.main()
