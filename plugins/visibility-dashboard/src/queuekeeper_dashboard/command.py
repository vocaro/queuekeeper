"""`qk dashboard now`: the Now tab's sections (now) printed as JSON, with no server running, for a UI that draws them.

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
import time

from queuekeeper import views
from . import panels, registry, repository

HELP = "print what the dashboard's Now tab shows, as JSON, without serving it"
WAITING_SHOWN = 6


def from_kept(roots):
    """Give this process's panels the readings Queuekeeper keeps (see above), starting a new reading when they are
    old, and keep the panels from starting readings of their own."""
    farm, queue = panels.load("farm"), panels.load("queue")
    found = views.kept(*roots)
    fleet = found["fleet"] or {}
    queue.UNASKED = True
    with farm.LOCK:
        farm.STATE.update(busy=True, reading={"hosts": fleet.get("environmentHosts") or []}, error=None,
                          detail=fleet.get("detail") or {}, devices=fleet.get("devices"), at=fleet.get("at") or 0.0)
    with queue.DOCTOR_LOCK:
        for root in roots: queue.DOCTOR[root] = {"findings": found["doctor"][str(root)], "at": 0.0, "busy": True}


def repositories_at(project):
    folder = Path(project or ".").resolve()
    root = Path(views.place(folder)["root"])
    here = root if (root / ".git").is_dir() else None
    # Use the same names as the server so each picker and link resolves to the same place.
    known = repository.named(dict.fromkeys([*([here] if here else []), *registry.known()]))
    name = next((name for name, one in known.items() if one.root == here), "")
    return folder, name, known


def pane(project, scope, session, *, own_only=False):
    """A single reading of the shared sections for both conversation panes."""
    _, name, repositories = repositories_at(project)
    from_kept([one.root for one in repositories.values()])
    queue = panels.load("queue")
    selected = scope or name
    if scope == "all" or (not scope and not name):
        found = queue.everywhere(repositories, {})
        mine = queue.sections.everywhere(found, session) if session else []
    elif selected in repositories:
        found = queue.data(repositories[selected], {})
        active, pending = queue.split(found)
        for place, entry in enumerate(pending, 1):
            entry["place"] = place
        mine = queue.sections.one(selected, found, active, pending, session) if session else []
    else:
        raise ValueError(f"The dashboard shows no repository named {selected}")
    return {**pane_sections(found["sections"], mine, session, own_only=own_only), "at": int(time.time() * 1000),
            "here": name, "repositories": panels.load("home").listing(repositories)}


def pane_entry(row):
    """A pane's card facts, in display order, with clock values left for the reader."""
    facts = row.get("facts", [])
    if landing := row.get("landing"):
        estimate = landing if isinstance(landing, list) else [landing]
        unknown = str(estimate[0]).startswith("unknown")
        facts = [["landing time " if unknown else "lands ", *estimate]]
    return {**row, "paneFacts": [fact for fact in (
        f"number {row['place']} in line" if row.get("place") else None, *facts, *row.get("requests", []), row.get("age") or row.get("time"),
    ) if fact]}


def pane_sections(all_sections, mine, session, *, own_only=False):
    """Order, wording and limits shared by the Claude and Codex panes."""
    def first(sections, kind):
        return next((section for section in sections if section["kind"] == kind), {})

    listed = first(mine, "lists")
    needs = first(mine, "needs") if session else first(all_sections, "needs")
    groups = first(all_sections, "lists").get("groups", [])
    testing = next((group for group in groups if group["id"] == "testing"), {})
    gates, notes = testing.get("gates", []), testing.get("notes", [])
    testing_count = len(testing.get("rows", []))
    waiting_groups = listed.get("groups", []) if own_only else groups
    waiting = next((group.get("rows", []) for group in waiting_groups if group["id"] == "next"), [])
    # Queue progress is public. The extra lease references and diagnostics belong to gates testing this chat.
    own_gates = {(gate.get("repository"), gate.get("id")) for group in listed.get("groups", []) for gate in group.get("gates", [])}
    def compact(gate):
        if "environment" not in gate: return gate
        shown = {key: value for key, value in gate.items() if key not in ("environment", "entries", "shows")}
        if (gate.get("repository"), gate.get("id")) in own_gates:
            shown["facts"] = [*gate["facts"], gate["environment"]["text"]]
        return shown
    gates = [compact(gate) for gate in gates]
    if own_only:
        # Gate progress is queue-wide. Only the chat's own entry records go to Codex.
        gates = [{key: value for key, value in gate.items() if key not in ("entries", "shows")} for gate in gates]

    verdict = first(all_sections, "verdict")
    reason = verdict.get("text") if verdict.get("level") in ("danger", "warning", "unknown") else None
    if reason == verdict.get("summary"):
        reason = None
    notice_line = needs.get("quiet")
    attention = [row for row in needs.get("rows", []) if session or not row.get("entry")]
    notices = [row for row in attention if row.get("quiet") and notice_line]
    needs_rows = [row for row in attention if not row.get("quiet") or not notice_line]
    if not session and notices:
        from .now import quiet
        notice_line = quiet(notices)
    mine_rows = [pane_entry(row) for group in listed.get("groups", []) for row in group.get("rows", [])]
    finished = [pane_entry(row) for row in listed.get("finished", [])]
    summary = listed.get("brief", listed.get("summary", "")) if mine_rows or not finished else "recently finished"
    return {
        "verdict": verdict or None, "verdictReason": reason,
        "needs": needs_rows, "notices": notices, "noticeLine": notice_line,
        "mine": mine_rows + finished, "mineSummary": summary,
        "gates": gates, "notes": notes,
        "roundSummary": " · ".join(filter(None, (
            f"{len(gates)} gate" + ("s" if len(gates) != 1 else "") if gates else "",
            f"{testing_count} testing" if testing_count else "",
        ))) or "idle",
        "waiting": [dict({key: value for key, value in row.items() if key != "requests"},
                         yours=bool(session and row.get("session") == session), linePlace=row.get("place", i))
                    for i, row in enumerate(waiting[:WAITING_SHOWN], 1)],
        "waitingSummary": f"{len(waiting)} in line",
        "waitingRemainder": f"and {len(waiting) - WAITING_SHOWN} more" if len(waiting) > WAITING_SHOWN else "",
    }


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk dashboard", description=HELP)
    actions = parser.add_subparsers(dest="action", required=True)
    conversation = actions.add_parser("pane", help="print one reading for a conversation pane")
    conversation.add_argument("--session", metavar="ID", required=True)
    conversation.add_argument("--scope", metavar="REPOSITORY", default="", help="repository name or all")
    actions.add_parser("codex-mcp", help="serve the Codex conversation pane over stdio")
    now = actions.add_parser("now", help=HELP, description=HELP)
    now.add_argument("--json", action="store_true", help="print JSON, the only form there is")
    now.add_argument("--all", action="store_true", help="every repository the dashboard shows, not this project's alone")
    now.add_argument("--session", metavar="ID", help="one agent session's entries alone")
    now.add_argument("--repository", metavar="NAME", help="the repository the dashboard names NAME, not this project")
    args = parser.parse_args(argv)
    if args.action == "codex-mcp":
        from . import codex_pane
        return codex_pane.serve(project)
    if args.action == "pane":
        try:
            print(json.dumps(pane(project, args.scope, args.session)))
        except (OSError, ValueError) as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return 2
        return 0
    folder, here, repositories = repositories_at(project)
    if not here and not args.all and not args.repository:
        print(f"queuekeeper: {folder} is no checkout of a repository", file=sys.stderr)
        return 2
    query = {"session": args.session} if args.session else {}
    from_kept([one.root for one in repositories.values()])
    queue = panels.load("queue")
    if args.repository and args.repository not in repositories:
        print(f"queuekeeper: the dashboard shows no repository named {args.repository}", file=sys.stderr)
        return 2
    try:
        found = (queue.everywhere(repositories, query) if args.all
                 else queue.data(repositories[args.repository or here], query))
    except Exception as error:  # noqa: BLE001
        print(f"queuekeeper: the queue cannot be read: {error}", file=sys.stderr)
        return 2
    # The repositories too, each with what its queue is doing, for a UI that offers them to choose from.
    print(json.dumps({"sections": found["sections"], "repositories": panels.load("home").listing(repositories)}, indent=2))
    return 0
