"""One reading of the sections, without a server: what `qk dashboard now` prints, and what a pane beside a conversation
shows, in its order, words and limits.

The Macs', devices' and doctor's readings are those Queuekeeper last kept (views.kept). None is read here, which takes
seconds: when they are old a reading is started in a process of its own, which the next call has."""
from pathlib import Path
import time

from queuekeeper import views
from . import overview, queue, registry, repository, sources
from .now import quiet

WAITING_SHOWN = 6


def from_kept(roots):
    """The source of the readings Queuekeeper keeps (above), which starts a new reading when they are old
    and no reading of this process's own."""
    return sources.Saved(views.kept(*roots))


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
    source = from_kept([one.root for one in repositories.values()])
    selected = scope or name
    if scope == "all" or (not scope and not name):
        found = queue.everywhere(repositories, {}, source)
        mine = queue.sections.everywhere(found, session) if session else []
    elif selected in repositories:
        found = queue.data(repositories[selected], {}, source)
        active, pending = queue.split(found)
        for place, entry in enumerate(pending, 1):
            entry["place"] = place
        mine = queue.sections.one(selected, found, active, pending, session) if session else []
    else:
        raise ValueError(f"The dashboard shows no repository named {selected}")
    return {**pane_sections(found["sections"], mine, session, own_only=own_only), "at": int(time.time() * 1000),
            "here": name, "repositories": overview.listing(repositories)}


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
