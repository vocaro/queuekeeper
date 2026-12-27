"""The options and operations plugins add to the core's commands (queuekeeper.parameters), with plugins of the test's own."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, config, isolation, isolated_execution, parameters, plugins, visibility

VM = {"kind": "clean-vm", "profile": "books-ui-v1"}


def adding(owner, command, *names, **settings):
    """Options of a plugin whose package is owner, adding each of names to command."""
    def add(self, parser):
        for name in names: parser.add_argument(name, **settings)
    return type("Added", (plugins.Options,), {"command": command, "add": add, "__module__": f"{owner}.command_options"})()


class Registered(unittest.TestCase):
    def setUp(self):
        for registry in (plugins.COMMAND_OPTIONS, plugins.OPERATIONS):
            patcher = patch.dict(registry, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def operation(self, owner, command="remote", name="tidy", **options):
        def execute(root, args, settings): return 5
        execute.__module__ = f"{owner}.tidy"
        plugins.add_operation(command, name, "tidy the other Mac", lambda parser: parser.add_argument("--far"), execute, **options)


class Hook(Registered):
    def test_a_loaded_plugins_options_are_listed_under_its_name_and_read(self):
        plugins.add_options(adding("example_paint", ("run",), "--colour"))
        parser, commands = cli.command_parser(True)
        said = commands["run"].format_help()
        self.assertIn("options of the example_paint plugin", said)
        self.assertIn("[--colour COLOUR] lane", said)
        self.assertEqual(parser.parse_args(["run", "--colour", "red", "unit"]).colour, "red")
        self.assertNotIn("--colour", cli.command_parser(False)[1]["run"].format_help())

    def test_registering_twice_adds_once(self):
        for _ in range(2):
            plugins.add_options(adding("example_paint", ("run",), "--colour")) if not plugins.COMMAND_OPTIONS else \
                plugins.add_options(plugins.COMMAND_OPTIONS["run",][0])
            self.operation("example_paint")
        self.assertEqual(len(plugins.COMMAND_OPTIONS["run",]), 1)
        cli.command_parser(True)

    def test_two_plugins_that_claim_one_option_or_operation_are_both_named(self):
        plugins.add_options(adding("example_paint", ("run",), "--colour"))
        with self.assertRaisesRegex(ValueError, "example_print adds --colour to qk run, which example_paint already does"):
            plugins.add_options(adding("example_print", ("run",), "--colour"))
        # The same name on another command, or another name, is no conflict.
        plugins.add_options(adding("example_print", ("remote", "run"), "--colour"))
        with self.assertRaisesRegex(ValueError, "which example_paint already does"):
            plugins.add_options(adding("example_print", ("run",), "--hue", dest="colour"))
        self.operation("example_paint")
        with self.assertRaisesRegex(ValueError, "example_print adds the operation qk remote tidy, which example_paint already does"):
            self.operation("example_print")

    def test_an_option_the_core_has_or_would_read_as_its_own_is_refused(self):
        for name, settings, said in (("--expect", {}, "reads it as --expect"), ("--iso", {}, "reads it as --isolation"),
                                     ("--tests", {"dest": "lane"}, "as lane")):
            with self.subTest(name), patch.dict(plugins.COMMAND_OPTIONS, clear=True):
                plugins.add_options(adding("example_paint", ("run",), name, **settings))
                with self.assertRaisesRegex(ValueError, f"example_paint adds {name} to qk run.*{said}"): cli.command_parser(True)
                with self.assertRaises(cli.StartFailed), contextlib.redirect_stderr(StringIO()) as error: cli.whole_parser()
                self.assertIn(f"example_paint adds {name}", error.getvalue())
        self.operation("example_paint", name="passed")
        with self.assertRaisesRegex(ValueError, "qk remote passed, which Queuekeeper itself has"): cli.command_parser(True)

    def test_only_long_optional_arguments_of_open_commands_are_taken(self):
        for names, settings in ((("lane2",), {}), (("-c",), {}), (("--colour",), {"required": True})):
            with self.subTest(names), self.assertRaisesRegex(ValueError, "only optional arguments that begin with --"):
                plugins.add_options(adding("example_paint", ("run",), *names, **settings))
        for command in (("queue", "run"), ("farm",), ("agents", "setup")):
            with self.subTest(command), self.assertRaisesRegex(ValueError, "takes none from a plugin"):
                plugins.add_options(adding("example_paint", command, "--colour"))
        plugins.add_options(adding("example_paint", ("nothing",), "--colour"))
        with self.assertRaisesRegex(ValueError, "qk nothing, which is no command"): cli.command_parser(True)

    def test_a_visibility_features_clash_is_said_and_costs_no_command(self):
        plugins.add_options(adding("example_panel", ("run",), "--expect"))
        with patch.object(visibility, "available", return_value={"panel": "example_panel"}), \
                contextlib.redirect_stderr(StringIO()) as said:
            cli.command_parser(True)
        self.assertIn("example_panel adds --expect", said.getvalue())
        self.assertIn("left out", said.getvalue())

    def test_what_options_ask_reaches_the_core_in_its_own_terms(self):
        added = adding("example_paint", ("admit",), "--colour")
        type(added).work = lambda self, args, work: setattr(work, "foreground", args.colour is not None)
        type(added).forwarded = lambda self, args: ["--colour", args.colour] if args.colour else []
        type(added).answer = lambda self, root, settings, args: 7 if args.colour == "none" else None
        plugins.add_options(added)
        parser, _ = cli.command_parser(True)
        plain, red, none = (parser.parse_args(["admit", *words]) for words in ([], ["--colour", "red"], ["--colour", "none"]))
        self.assertEqual([plugins.asked(args).foreground for args in (plain, red)], [False, True])
        self.assertEqual([plugins.forwarded(args) for args in (plain, red)], [[], ["--colour", "red"]])
        self.assertEqual([plugins.answer(None, {}, args) for args in (plain, red, none)], [None, None, 7])


class Refusals(Registered):
    def refused(self, *words, found=None, listed=()):
        parser, commands = cli.command_parser(True)
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(StringIO()) as said, \
                patch.object(parameters, "inventory", return_value=found) as asked, \
                patch.object(config, "plugins_of", return_value=[(module, None) for module in listed]):
            with self.assertRaises(SystemExit) as stopped: parameters.read(parser, commands, list(words), Path(folder))
        self.assertEqual(stopped.exception.code, 2)
        return said.getvalue(), asked

    def test_a_refusal_names_the_plugin_that_is_not_loaded(self):
        found = {"options": {"run": {"--colour": "example_paint"}}, "operations": {"remote tidy": "example_paint"}}
        said, _ = self.refused("run", "--colour=red", "unit", found=found)
        self.assertIn("--colour is an option of qk run that the example_paint plugin adds", said)
        self.assertIn("list example_paint", said)
        said, _ = self.refused("remote", "tidy", "--far", "x", found=found)
        self.assertIn("qk remote tidy is an operation that the example_paint plugin adds", said)
        said, _ = self.refused("run", "--colour", "red", "unit", found=found, listed=("example_paint",))
        self.assertIn("although the project lists it", said)
        said, _ = self.refused("run", "--nonsense", "unit", found=found)
        self.assertNotIn("plugin", said)

    def test_a_refusal_of_the_cores_own_words_asks_no_plugin(self):
        self.refused("run", "--expect", "many", "unit", found={})[1].assert_not_called()


class EarlyReading(Registered):
    """A command that checks isolation before any project code runs reads its words with the core's parser alone."""

    def refuse(self, project, *words, policy=None):
        args, unread = cli.command_parser(False)[0].parse_known_args(list(words))
        args.passed = None
        self.assertTrue(unread)
        with patch.object(isolation, "working_tree", return_value=project), \
                patch.object(isolation, "operator", return_value=policy or {}):
            parameters.refuse_unread(Path("/nowhere"), args, unread)

    def test_an_unread_option_is_refused_whichever_word_could_be_an_isolated_lane(self):
        project = {"lanes": {"unit": {"command": ["true"]}, "install": {"command": ["true"], "isolation": VM}}}
        for words in (["run", "--colour", "red", "unit"], ["run", "unit", "--colour"], ["remote", "run", "--colour", "red", "unit"]):
            self.refuse(project, *words)
        for words in (["run", "--colour", "red", "install"], ["run", "--colour", "unit", "install"], ["run", "install", "--colour"],
                      ["run", "--colour", "install", "unit"], ["remote", "run", "install", "--colour", "unit"],
                      ["run", "--colour", "unit", "--isolation", "clean-vm:books-ui-v1"]):
            with self.subTest(words), self.assertRaisesRegex(isolation.Invalid, "--colour is not an option of Queuekeeper's own"):
                self.refuse(project, *words)
        with self.assertRaises(isolation.Invalid):
            self.refuse({"lanes": {"unit": {"command": ["true"]}}}, "run", "--colour", "unit",
                        policy={"unit": isolation.requirement("unit", VM)})

    def test_a_group_with_an_isolated_member_is_refused(self):
        project = {"lanes": {"pair": {"parallel": ["install"]}, "install": {"command": ["true"], "isolation": VM}}}
        with self.assertRaises(ValueError): self.refuse(project, "run", "--colour", "pair")

    def test_a_command_that_selects_its_own_lanes_is_refused_when_any_is_isolated(self):
        isolated = {"lanes": {"install": {"command": ["true"], "isolation": VM}}}
        for project in (isolated, {"lanes": {"unit": {"command": ["true"]}}}):
            with self.subTest(project), contextlib.suppress(isolation.Invalid) if project is isolated else contextlib.nullcontext():
                self.refuse(project, "preflight", "--colour")
                self.assertIsNot(project, isolated)

    def test_a_pull_request_not_fetched_yet_is_refused(self):
        with self.assertRaises(isolation.Invalid): self.refuse({"lanes": {}}, "land", "--pr", "5", "--colour")


class Commands(Registered):
    """cli.main's order: a project's plugins load only once nothing the words may name needs isolation."""

    def run_qk(self, lanes, *words, loads=None):
        loaded = []
        def load(*_args, **_kwargs):
            loaded.append(True)
            if loads: loads()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (folder / config.FILE).write_text(json.dumps({"schemaVersion": 1, "name": "one", "lanes": lanes}))
        with patch.object(cli, "load_plugins", side_effect=load), patch.object(visibility, "load"), \
                patch.object(isolation, "operator", return_value={}), \
                contextlib.redirect_stderr(StringIO()) as error, contextlib.redirect_stdout(StringIO()) as output:
            try: status = cli.main(["--project", str(folder), *words])
            except SystemExit as stopped: status = stopped.code
        return status, output.getvalue() + error.getvalue(), loaded

    def test_isolated_work_with_an_unread_option_loads_nothing(self):
        lanes = {"install": {"command": ["true"], "isolation": VM}, "unit": {"command": ["true"]}}
        for words in (["run", "--colour", "red", "install"], ["remote", "run", "--colour", "unit", "install"],
                      ["preflight", "--colour"]):
            with self.subTest(words):
                status, said, loaded = self.run_qk(lanes, *words)
                self.assertEqual((status, loaded), (2, []), said)
                self.assertIn("--colour is not an option of Queuekeeper's own", said)

    def test_a_lane_run_takes_an_option_its_plugin_added_after_the_check(self):
        added = adding("example_paint", ("run",), "--colour")
        type(added).lane_arguments = lambda self, args: [args.colour] if args.colour else []
        type(added).answer = lambda self, root, settings, args: 9 if (args.lane, args.colour) == ("unit", "red") else 1
        status, said, loaded = self.run_qk({"unit": {"command": ["true"]}}, "run", "--colour", "red", "unit",
                                           loads=lambda: plugins.add_options(added))
        self.assertEqual((status, loaded), (9, [True]), said)

    def test_help_lists_a_plugins_options_and_a_plugin_that_fails_leaves_the_cores(self):
        status, said, _ = self.run_qk({}, "run", "--help",
                                      loads=lambda: plugins.add_options(adding("example_paint", ("run",), "--colour")))
        self.assertEqual(status, 0, said)
        self.assertIn("--colour", said)
        plugins.COMMAND_OPTIONS.clear()
        def fail(): raise cli.StartFailed(cli.could_not_start(ValueError("broken")))
        status, said, _ = self.run_qk({}, "run", "--help", loads=fail)
        self.assertEqual(status, 0, said)
        self.assertIn("--isolation", said)
        self.assertNotIn("--colour", said)

    def test_a_guest_whose_program_is_isolated_already_reads_the_option(self):
        lanes = {"install": {"command": ["true"], "isolation": VM}}
        with patch.dict(os.environ, {isolated_execution.GUEST: "1"}), patch.object(parameters, "refuse_unread") as refuse:
            self.run_qk(lanes, "run", "--colour", "install")
        refuse.assert_not_called()


if __name__ == "__main__":
    unittest.main()
