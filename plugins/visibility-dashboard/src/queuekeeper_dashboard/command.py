"""`qk dashboard now`: the Now tab's sections (now) printed as JSON, with no server running, for a UI that draws them.

It reads the queue's snapshot and journal, and the Macs', the devices' and doctor's readings as Queuekeeper last kept
them (queuekeeper.readings), the same whether or not the dashboard's server runs. It reads none of those itself, which
takes seconds; when they are old it starts a reading in a process of its own, which the next call has. Before any is
kept, the verdict's signs of the Macs and devices are unknown, and with nothing running or waiting they leave an idle
queue quiet rather than unknown (health.assess's unasked).
"""
import argparse
import json
from pathlib import Path
import sys

from queuekeeper import git_state, readings
from . import panels, registry, repository

HELP = "print what the dashboard's Now tab shows, as JSON, without serving it"


def from_kept(roots):
    """Give this process's panels the readings Queuekeeper keeps (see above), starting a new reading when they are
    old, and keep the panels from starting readings of their own."""
    farm, queue = panels.load("farm"), panels.load("queue")
    found = readings.ask(roots)
    fleet = found.get("fleet") or {}
    queue.UNASKED = True
    with farm.LOCK:
        farm.STATE.update(busy=True, detail=fleet.get("detail") or {}, devices=fleet.get("devices"), at=fleet.get("at") or 0.0)
    with queue.DOCTOR_LOCK:
        for root in roots: queue.DOCTOR[root] = {"findings": readings.doctor_of(found, root), "at": 0.0, "busy": True}


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk dashboard", description=HELP)
    now = parser.add_subparsers(dest="action", required=True).add_parser("now", help=HELP, description=HELP)
    now.add_argument("--json", action="store_true", help="print JSON, the only form there is")
    now.add_argument("--all", action="store_true", help="every repository the dashboard shows, not this project's alone")
    now.add_argument("--session", metavar="ID", help="one agent session's entries alone")
    now.add_argument("--repository", metavar="NAME", help="the repository the dashboard names NAME, not this project")
    args = parser.parse_args(argv)
    folder = Path(project or ".").resolve()
    root = git_state.main_checkout(folder) or folder
    here = root if (root / ".git").is_dir() else None
    if here is None and not args.all and not args.repository:
        print(f"queuekeeper: {folder} is no checkout of a repository", file=sys.stderr)
        return 2
    # As the server names them, so that a link means the same there.
    repositories = repository.named(dict.fromkeys([*([here] if here else []), *registry.known()]))
    query = {"session": args.session} if args.session else {}
    from_kept([one.root for one in repositories.values()])
    queue = panels.load("queue")
    if args.repository and args.repository not in repositories:
        print(f"queuekeeper: the dashboard shows no repository named {args.repository}", file=sys.stderr)
        return 2
    try:
        found = (queue.everywhere(repositories, query) if args.all
                 else queue.data(repositories[args.repository] if args.repository
                                 else next(one for one in repositories.values() if one.root == here), query))
    except Exception as error:  # noqa: BLE001
        print(f"queuekeeper: the queue cannot be read: {error}", file=sys.stderr)
        return 2
    # The repositories too, each with what its queue is doing, for a UI that offers them to choose from.
    print(json.dumps({"sections": found["sections"], "repositories": panels.load("home").listing(repositories)}, indent=2))
    return 0
