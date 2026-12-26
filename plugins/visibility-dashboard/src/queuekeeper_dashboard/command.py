"""`qk dashboard`, which serves the page (server) unless its first word is one of READINGS.

`qk dashboard now`: the Now tab's sections (now) printed as JSON, with no server running, for a UI that draws them.

It reads the queue's snapshot and journal, and the Macs', the devices' and doctor's readings as Queuekeeper last kept
them (views.kept), the same whether or not the dashboard's server runs. It reads none of those itself, which
takes seconds; when they are old it starts a reading in a process of its own, which the next call has. Before any is
kept, the verdict's signs of the Macs and devices are unknown, and with nothing running or waiting they leave an idle
queue quiet rather than unknown (health.assess's unasked).
"""
import argparse
import json
from pathlib import Path
import sys

from queuekeeper import plugins
from queuekeeper_sections import overview, panes
from . import panels

HELP = "print what the dashboard's Now tab shows, as JSON, without serving it"
READINGS = ("now",)
# What this command did before the panes were features of their own, by the command that does it now. A pane installed
# before then still asks here, until 2027-03-26.
MOVED = {"pane": ("claude-pane", "read"), "codex-mcp": ("codex-pane", "serve")}


def main(argv, project=None):
    if argv[:1] and argv[0] in READINGS: return reading(argv, project)
    if argv[:1] and argv[0] in MOVED: return moved(argv, project)
    from . import server
    return server.main(argv, project)


def moved(argv, project):
    """Answer a command that is another feature's now, through the command that feature registered."""
    name, operation = MOVED[argv[0]]
    if name not in plugins.COMMANDS:
        print(f"queuekeeper: `qk dashboard {argv[0]}` is `qk {name} {operation}` now, and that feature is off: "
              f"qk features enable {name}", file=sys.stderr)
        return 2
    return plugins.COMMANDS[name][1]([operation, *argv[1:]], project)


def reading(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk dashboard", description=HELP)
    actions = parser.add_subparsers(dest="action", required=True)
    now = actions.add_parser("now", help=HELP, description=HELP)
    now.add_argument("--json", action="store_true", help="print JSON, the only form there is")
    now.add_argument("--all", action="store_true", help="every repository the dashboard shows, not this project's alone")
    now.add_argument("--session", metavar="ID", help="one agent session's entries alone")
    now.add_argument("--repository", metavar="NAME", help="the repository the dashboard names NAME, not this project")
    args = parser.parse_args(argv)
    folder, here, repositories = panes.repositories_at(project)
    if not here and not args.all and not args.repository:
        print(f"queuekeeper: {folder} is no checkout of a repository", file=sys.stderr)
        return 2
    query = {"session": args.session} if args.session else {}
    source = panes.from_kept([one.root for one in repositories.values()])
    queue = panels.load("queue")
    if args.repository and args.repository not in repositories:
        print(f"queuekeeper: the dashboard shows no repository named {args.repository}", file=sys.stderr)
        return 2
    try:
        found = (queue.everywhere(repositories, query, source) if args.all
                 else queue.data(repositories[args.repository or here], query, source))
    except Exception as error:  # noqa: BLE001
        print(f"queuekeeper: the queue cannot be read: {error}", file=sys.stderr)
        return 2
    # The repositories too, each with what its queue is doing, for a UI that offers them to choose from.
    print(json.dumps({"sections": found["sections"], "repositories": overview.listing(repositories)}, indent=2))
    return 0
