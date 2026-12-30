"""A live view of the queue in the terminal: `qk watch`.

It shows what the queue is doing in one line, then each running gate, the entries waiting, the last few settled
and the journal's last events, and draws it again every few seconds until interrupted. Where its output is not a
terminal, or with --once, it prints the view once. It changes nothing: it reads the queue view and the journal view
(queuekeeper.views), as every visibility feature does.
"""
import argparse
import contextlib
from pathlib import Path
import re
import shutil
import sys
import time
import textwrap

from queuekeeper import plugins, views

HELP = "show the queue's state in the terminal, drawn again as it changes"
CLEAR = "\x1b[H\x1b[2J"
RECENT = 5  # the settled entries shown, newest first


def register():
    plugins.COMMANDS["watch"] = (HELP, main)


def span(seconds):
    """A duration in its two largest units: 42s, 6m 12s, 2h 5m, 3d 4h."""
    seconds = max(0, int(seconds))
    for unit, size, below, part in (("d", 86400, "h", 3600), ("h", 3600, "m", 60), ("m", 60, "s", 1)):
        if seconds >= size: return f"{seconds // size}{unit} {seconds % size // part}{below}"
    return f"{seconds}s"


def count(number, noun, plural=None):
    return f"{number} {noun if number == 1 else plural or noun + 's'}"


def headline(state):
    """What the queue is doing, in one line: a hold first, since nothing moves until it is cleared."""
    waiting = len(state.get("waiting") or [])
    if state.get("held"): return f"Held {state['held']}"
    current = state.get("round") or {}
    if state.get("worker") and current.get("round"):
        testing = len(state.get("testing") or [])
        behind = waiting - testing
        return f"Testing {count(testing, 'entry', 'entries')}" + (f", {behind} more waiting" if behind > 0 else "")
    if state.get("worker"): return f"Worker running, {waiting} waiting"
    if waiting: return f"{waiting} waiting with no worker: `qk queue resume` starts one"
    return "Idle: nothing is waiting"


def environment_lines(record, width):
    status = {"sent": "Sent, not seen there yet", "checking": "Checking the original VM", "running": "Testing", "disposing": "Verifying disposal", "released": "Disposal confirmed",
              "quarantined": "Cleanup quarantined, no verdict", "unconfirmed": "Cleanup uncertain",
              "blocked": "Earlier cleanup uncertain", "unavailable": "No capable executor",
              "not-started": "Stopped before a VM started"}.get(
                  record["state"], record["state"].capitalize())
    parts = [f"VM {record.get('profile', '')}"]
    if record.get("physicalHost"): parts.append("on " + record["physicalHost"])
    if record.get("profileRevision"): parts.append(f"generation {record['profileRevision']}")
    if record.get("fresh") is False: parts.append("Last seen")
    parts.append(status)
    if record.get("reason"): parts.append(record["reason"])
    if record.get("outcome"): parts.append(record["outcome"].replace("-", " "))
    if "elapsedSeconds" in record: parts.append(span(record["elapsedSeconds"]))
    if reference := record.get("attempt") or record.get("dispatch"): parts.append("#" + reference[:8])
    if record.get("next"): parts.append(record["next"])
    words = " · ".join(parts)
    return ["    " + line for line in (textwrap.wrap(words, max(1, width - 4)) if width else [words])]


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def gate_lines(state, now, width=None):
    lines = []
    for role, gate in sorted(((state.get("round") or {}).get("gates") or {}).items()):
        began = gate.get("began")
        if record := gate.get("isolation"):
            lines.append(f"  {role}: {gate.get('lane')} lane" + (f", {span(now - began)}" if began else ""))
            lines.extend(environment_lines(record, width))
            continue
        lines.append(f"  {role}: {gate.get('lane')} lane on {gate.get('mac') or 'no Mac yet'}"
                     + (f", {span(now - began)}" if isinstance(began, (int, float)) else ""))
        if gate.get("waiting"):
            since = gate.get("waitingSince")
            lines.append(f"    waiting: {gate['waiting']}" + (f", for {span(now - since)}" if since else ""))
        for record in gate.get("progress") or []:
            if isinstance(record, dict) and record.get("phase"): lines.append(f"    phase: {record['phase']}")
        if gate.get("stuck"): lines.append(f"    {gate['stuck']}")
    return lines


def entry_line(entry, now):
    line = f"  {entry.get('state', '?'):8} {entry.get('id')}  {entry.get('subject') or ''}"
    if entry.get("landedAs"): line += f" -> {entry['landedAs'][:12]}"
    if entry.get("settled"): return f"{line}  ({span(now - entry['settled'])} ago)"
    return f"{line}  ({span(now - entry['submitted'])})" if entry.get("submitted") else line


def frame(name, state, recent_events, now=None, width=None):
    """The view's lines for a queue named name: state is its queue view (views.queue) and recent_events the journal's
    last events, oldest first, said as the journal view says them. A line longer than width is cut to it."""
    now = time.time() if now is None else now
    lines = [f"{name}  {time.strftime('%H:%M:%S', time.localtime(now))}", headline(state)]
    gates = gate_lines(state, now, width)
    if gates: lines += ["", "Gates", *gates]
    if state.get("waiting"):
        lines += ["", "Queue"]
        for entry in state["waiting"]:
            lines.append(entry_line(entry, now))
            if entry.get("state") == "queued":
                for request in views.environment_requests(entry): lines.extend(environment_lines(request, width))
            if entry.get("environmentAttempts") and not any(entry.get("id") in gate.get("entries", [])
                    for gate in ((state.get("round") or {}).get("gates") or {}).values()):
                for record in views.environment_history(entry)[-1:]: lines.extend(environment_lines(record, width))
    if state.get("ungated"): lines += ["", f"Ungated on main until the next gate covers them: {', '.join(state['ungated'])}"]
    if state.get("recent"):
        lines += ["", "Recent"]
        for entry in reversed(state["recent"][-RECENT:]):
            lines.append(entry_line(entry, now))
            for record in views.environment_history(entry): lines.extend(environment_lines(record, width))
    if recent_events:
        lines += ["", "Events", *(f"  {words[11:]}" for words in reversed(views.lines("journal", {"events": recent_events})))]
    # A commit's subject or a hold's words may hold control characters, which would move the cursor or change the screen.
    lines = [CONTROL.sub("\N{REPLACEMENT CHARACTER}", line) for line in lines]
    if width: lines = [line if len(line) <= width else line[:max(0, width - 1)] + "…" for line in lines]
    return lines


class Journal:
    """The journal's last events (the journal view), read again only when it has changed."""

    def __init__(self, root, most):
        self.root, self.most, self.seen, self.last = root, most, None, []

    def read(self):
        if not self.most: return []
        found = views.journal(self.root, self.most, known=self.seen)
        if found["events"] is not None: self.seen, self.last = found["mark"], found["events"]
        return self.last


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk watch", description=HELP)
    parser.add_argument("--once", action="store_true", help="print the view once and exit, as it does by itself "
                        "where its output is not a terminal")
    parser.add_argument("--interval", type=float, default=2.0, metavar="SECONDS", help="how often it is drawn again "
                        "(default 2)")
    parser.add_argument("--events", type=int, default=8, metavar="N", help="how many of the journal's last events it "
                        "shows (default 8; 0 for none)")
    args = parser.parse_args(argv)
    root = Path(project or ".").resolve()
    place = views.place(root)
    if place["error"]:
        print(f"queuekeeper: {root} has no queue to watch: {place['error']}", file=sys.stderr)
        return 2
    journal = Journal(root, max(0, args.events))
    live = sys.stdout.isatty() and not args.once
    with contextlib.suppress(KeyboardInterrupt):
        while True:
            size = shutil.get_terminal_size() if live else None
            state = views.snapshot(root)
            isolated = any(gate.get("environment") or gate.get("environmentAttempt")
                           for gate in ((state.get("round") or {}).get("gates") or {}).values())
            fleet = views.kept(root)["fleet"] if isolated else None
            lines = frame(place["name"], views.queue(root, state=state, fleet=fleet, kept=False), journal.read(),
                          width=size.columns if size else None)
            if size: lines = lines[:max(1, size.lines - 1)]
            print((CLEAR if live else "") + "\n".join(lines), flush=True)
            if not live: break
            time.sleep(max(0.2, args.interval))
    return 0
