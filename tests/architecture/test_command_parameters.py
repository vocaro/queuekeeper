"""The core defines no plugin's parameter: one that concerns a platform is the plugin's to add (plugins.add_options)."""
import argparse
import re
import unittest

import host_isolation  # noqa: F401  Keeps every test out of the host's heavy-work admission.
from queuekeeper import cli, parameters, plugins

# Words that name what a platform plugin does. A core option, or its help, that uses one is a plugin's unless it is below.
PLATFORM = re.compile(r"simulator|emulator|\bdevices?\b|foreground|voiceover|\bruntimes?\b|\bxcode\b|\bxctest\b|\badb\b|"
                      r"\bunity\b|\bios\b|\bandroid\b|notification cent", re.IGNORECASE)
# {(command, option or operation): why the core has it}. It is the one-run form of, or describes, something the core does
# with no plugin loaded.
CORE = {
    ("admit", "--here"): "keeps any command on this Mac; its help gives a command naming a simulator or device as an example",
    ("admit", "--model"): "takes the core's one model slot per Mac; its help gives a model in a simulator as an example",
    ("queue", "health"): "judges the queue; it also reads the devices that any loaded plugin contributes (plugins.DEVICES)",
    ("queue", "run"): "runs the queue's worker in the foreground of a terminal, not of a Mac's screen",
}
# What the plugins took over, which the core must not define again.
MOVED = {
    "queuekeeper_apple": {"run": {"--erase", "--template", "--only"}, "remote setup": {"--runtimes"}},
    "queuekeeper_mac_desktop": {command: {"--foreground", "--app", "--hold-reason"} for command in ("admit", "remote admit")},
    "queuekeeper_mobile": {"run": {"--repeat"}, "remote run": {"--device", "--device-owner"},
                           "remote admit": {"--device", "--device-owner", "--git-commit"}},
}


def core():
    """[(command, its parser)] of the core's own commands and operations, with no plugin's."""
    found, left = [], list(cli.command_parser(False)[1].items())
    while left:
        name, parser = left.pop()
        found.append((name, parser))
        left += [(f"{name} {word}", each) for word, each in parameters.subcommands(parser).items()]
    return found


def platform_words(commands):
    """(command, option or operation) of each parameter in commands that speaks of a platform."""
    for command, parser in commands:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for choice in action._choices_actions:
                    if PLATFORM.search(f"{choice.dest} {choice.help}"): yield command, choice.dest
            elif PLATFORM.search(" ".join([*action.option_strings, action.dest, action.help or ""])):
                yield command, (action.option_strings or [action.dest])[0]


class CommandParameters(unittest.TestCase):
    def test_the_core_parser_has_nothing_a_plugin_adds(self):
        found = parameters.inventory()
        for owner, commands in MOVED.items():
            for command, names in commands.items():
                for name in names:
                    with self.subTest(command=command, name=name):
                        self.assertEqual(found["options"].get(command, {}).get(name), owner)
        self.assertEqual(found["operations"].get("remote foreground"), "queuekeeper_mac_desktop")
        for command, parser in core():
            self.assertEqual(parameters.option_names(parser) & set(found["options"].get(command, {})), set(), command)
            self.assertEqual({f"{command} {word}" for word in parameters.subcommands(parser)} & set(found["operations"]), set())

    def test_a_core_parameter_that_speaks_of_a_platform_says_why_it_is_the_cores(self):
        found = set(platform_words(core()))
        self.assertEqual(found - set(CORE), set(), "a parameter that concerns a platform belongs to its plugin: add it with "
                         "plugins.add_options or add_operation, or say in CORE why the core needs it with no plugin loaded")
        self.assertEqual(set(CORE) - found, set(), "these are gone or no longer speak of a platform: delete them from CORE")

    def test_the_check_sees_a_platform_parameter(self):
        parser = argparse.ArgumentParser()
        parser.add_argument("--warm", help="boot the simulator first")
        parser.add_argument("--quiet", help="say less")
        parser.add_subparsers().add_parser("screen", help="the foreground's holder")
        self.assertEqual(set(platform_words([("run", parser)])), {("run", "--warm"), ("run", "screen")})

    def test_commands_closed_to_plugins_are_commands(self):
        words = {tuple(command.split()) for command, _ in core()}
        self.assertEqual({command for command in plugins.CLOSED_COMMANDS if command not in words}, set())

    def test_a_command_that_reads_its_own_arguments_is_closed_to_plugins(self):
        # The core's parser only names such a command, so an option a plugin added there would never be read. An operation
        # with no arguments, such as qk queue resume, is read by that parser like any other.
        for command, parser in core():
            if " " in command or any(not isinstance(action, argparse._HelpAction) for action in parser._actions): continue
            with self.subTest(command=command):
                self.assertIn(tuple(command.split()), plugins.CLOSED_COMMANDS)


if __name__ == "__main__":
    unittest.main()
