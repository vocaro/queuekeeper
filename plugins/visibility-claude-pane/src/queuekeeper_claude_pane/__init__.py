"""The queue in a pane beside a Claude session: `qk claude-pane`, which installs it and gives it its readings."""
import argparse
import json
import sys

from queuekeeper import plugins

REQUIRES = ("queuekeeper_sections",)
FOLLOWS = "dashboard"  # which it was part of until 2026-12-26 (visibility.followed)
HELP = "show the queue in a pane beside a Claude session"


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk claude-pane", description=HELP)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("setup", help="install the pane for your user, in every project")
    actions.add_parser("check", help="say whether the pane is installed and what it reads; exit 0 when it is")
    actions.add_parser("remove", help="undo what setup changed")
    read = actions.add_parser("read", help="print one reading as JSON, which the pane draws")
    read.add_argument("--session", metavar="ID", required=True)
    read.add_argument("--scope", metavar="REPOSITORY", default="", help="repository name or all")
    args = parser.parse_args(argv)
    if args.action != "read":
        from . import installation
        return installation.main(args.action)
    from queuekeeper_sections import panes
    try: print(json.dumps(panes.pane(project, args.scope, args.session)))
    except (OSError, ValueError) as error:
        print(f"queuekeeper: {error}", file=sys.stderr)
        return 2
    return 0


def register():
    plugins.COMMANDS["claude-pane"] = (HELP, main)
