"""What `qk --help` lists: each command in one line, under what it is for. `qk COMMAND -h` holds the rest.

CORE holds the core's commands. A plugin's command says its own line where it registers itself (plugins.COMMANDS and
PARSED_COMMANDS), and its heading in plugins.COMMAND_HEADINGS; one that names no heading is listed under OTHER.
A visibility feature's command, which has the feature's name, goes under SEE without naming it.
"""
import argparse
import re
import textwrap

from . import plugins, visibility

LAND, TEST, SEE, MACS, SETUP = ("Land work", "Build and test", "See what is happening", "Macs and devices",
                                "Set up and check a project")
OTHER = "Other commands"
CORE = {
    LAND: {
        "land": "land a finished commit through the merge queue",
        "queue": "follow and manage the queue: status, results, logs, holds",
        "pr": "check a GitHub pull request on your own Macs",
        "preflight": "run the quick checks that qk land runs before it queues",
    },
    TEST: {
        "run": "run one of the project's lanes: qk run LANE",
        "admit": "run any other heavy command: qk admit -- COMMAND",
        "unittest": "run a Python unittest suite, its modules side by side",
        "progress": "how far each long run started here has got",
        "timing": "how long lanes usually take, and their retained runs",
    },
    SEE: {
        "features": "turn the dashboard, notifications and live view on or off",
        "view": "print one of the readings the dashboard draws, for scripts",
    },
    MACS: {
        "admissions": "who holds and who waits for each Mac's slots now",
        "pause": "stop new queue entries and admissions across the farm",
        "resume": "lift this Mac's farm-wide pause",
        "farm": "the other Macs that take work: list, add, pause, remove",
        "remote": "run a lane or command on another Mac",
        "host": "read a Mac's state, such as whether its screen is locked",
        "disk": "list disk space that can be reclaimed",
    },
    SETUP: {
        "doctor": "check this project and its Macs, and repair what it can",
        "agents": "connect the project's coding agents to the queue",
        "plugins": "see or choose whether this project's own plugins load",
        "docs": "check the project's Markdown links and commands",
        "help": "show this list, or a command's help: qk help COMMAND",
    },
}
# Commands that a hook, a lane or a rare repair runs. They are named, so that they can be found, and not described.
INTERNAL = ("checkpoint-hold", "hook", "launcher-patch", "pre-push", "python-path", "test-count")
WIDTH = 78


def listed():
    """{heading: {command: its line}} for the core and the plugins loaded, in the order they are shown."""
    found = {heading: dict(commands) for heading, commands in CORE.items()}
    features = visibility.available()
    for name, (line, *_) in [*plugins.COMMANDS.items(), *plugins.PARSED_COMMANDS.items()]:
        found.setdefault(plugins.COMMAND_HEADINGS.get(name, SEE if name in features else OTHER), {})[name] = line
    # The features themselves come before the switch that turns them on.
    found[SEE] = {name: found[SEE][name] for name in sorted(found[SEE], key=lambda name: name in CORE[SEE])}
    return found


def features_off():
    """The visibility features here that are off, whose commands are therefore missing."""
    return sorted(set(visibility.available()) - set(visibility.enabled()))


def text():
    """The commands as `qk --help` prints them."""
    groups = listed()
    column = max(len(name) for commands in groups.values() for name in commands) + 4
    lines = []
    for heading, commands in groups.items():
        lines.append(f"{heading}:")
        for name, line in commands.items():
            lines += textwrap.wrap(line, WIDTH, initial_indent=f"  {name}".ljust(column),
                                   subsequent_indent=" " * column, break_on_hyphens=False)
        if heading == SEE and (off := features_off()):
            lines += textwrap.wrap(f"Off until you run qk features enable NAME: {', '.join(off)}", WIDTH,
                                   initial_indent="  ", subsequent_indent="    ", break_on_hyphens=False)
        lines.append("")
    lines += textwrap.wrap(f"Run by hooks, lanes and repairs: {', '.join(INTERNAL)}", WIDTH, subsequent_indent="  ",
                           break_on_hyphens=False)
    return "\n".join([*lines, "", "qk COMMAND -h explains a command and its options."])


class Parser(argparse.ArgumentParser):
    """The command's own parser, whose help is the list above and not argparse's."""
    def error(self, message):
        # The list of every command buries what was wrong.
        super().error(re.sub(r"(argument COMMAND: invalid choice: .*?) \(choose from .*\)$", r"\1; qk help lists the commands",
                             message))

    def format_help(self):
        return (f"{self.format_usage()}\n{textwrap.fill(self.description, WIDTH)}\n\n{text()}\n\nOptions:\n"
                "  --project PATH  the project to work on, by default the current folder's\n"
                "  --version       print Queuekeeper's version\n"
                "  -h, --help      show this list\n")
