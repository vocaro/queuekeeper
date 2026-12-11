"""`qk dashboard now`: the Now tab's sections (now) printed as JSON, with no server running, for a UI that draws them.

It reads the queue's snapshot and journal and nothing else. It asks no Mac and no device, and runs no doctor, which the
server does in the background and a command that ends at once could only leave half done; so the verdict's signs of the
Macs and devices are unknown here, as they are on the server before its first reading. With nothing running or
waiting, no work needs them, so they leave an idle queue quiet rather than unknown (health.assess's unasked)."""
import argparse
import json
from pathlib import Path
import sys

from queuekeeper import git_state
from . import panels, registry, repository

HELP = "print what the dashboard's Now tab shows, as JSON, without serving it"


def without_readings(roots):
    """Keep this process's panels from starting their readings in the background (see above)."""
    farm, queue = panels.load("farm"), panels.load("queue")
    queue.UNASKED = True
    with farm.LOCK: farm.STATE["busy"] = True
    with queue.DOCTOR_LOCK:
        for root in roots: queue.DOCTOR[root] = {"findings": None, "at": 0.0, "busy": True}


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk dashboard", description=HELP)
    now = parser.add_subparsers(dest="action", required=True).add_parser("now", help=HELP, description=HELP)
    now.add_argument("--json", action="store_true", help="print JSON, the only form there is")
    now.add_argument("--all", action="store_true", help="every repository the dashboard shows, not this project's alone")
    now.add_argument("--session", metavar="ID", help="one agent session's entries alone")
    args = parser.parse_args(argv)
    folder = Path(project or ".").resolve()
    root = git_state.main_checkout(folder) or folder
    here = root if (root / ".git").is_dir() else None
    if here is None and not args.all:
        print(f"queuekeeper: {folder} is no checkout of a repository", file=sys.stderr)
        return 2
    # As the server names them, so that a link means the same there.
    repositories = repository.named(dict.fromkeys([*([here] if here else []), *registry.known()]))
    query = {"session": args.session} if args.session else {}
    without_readings([one.root for one in repositories.values()])
    queue = panels.load("queue")
    try:
        found = (queue.everywhere(repositories, query) if args.all
                 else queue.data(next(one for one in repositories.values() if one.root == here), query))
    except Exception as error:  # noqa: BLE001
        print(f"queuekeeper: the queue cannot be read: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"sections": found["sections"]}, indent=2))
    return 0
