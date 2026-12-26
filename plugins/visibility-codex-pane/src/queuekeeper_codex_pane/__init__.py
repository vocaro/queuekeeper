"""The queue in a panel of a Codex conversation, served over MCP: `qk codex-pane serve`."""
import argparse

from queuekeeper import plugins

REQUIRES = ("queuekeeper_sections",)
FOLLOWS = "dashboard"  # which it was part of until 2026-12-26 (visibility.followed)
HELP = "serve the queue to the Codex app's conversation panel"


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk codex-pane", description=HELP)
    parser.add_subparsers(dest="action", required=True).add_parser(
        "serve", help="answer over stdio as an MCP server, which the Codex plugin starts")
    parser.parse_args(argv)
    from . import server
    return server.serve(project)


def register():
    plugins.COMMANDS["codex-pane"] = (HELP, main)
