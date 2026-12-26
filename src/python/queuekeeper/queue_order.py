"""The order the merge queue takes its waiting entries in, for everything that tests them or shows them: the worker's
choice of its next round (Worker.choose), the trial a submission is checked by, `qk queue status`, the landing
estimates and the views the dashboard and desktop panes draw. One rule here, so that no list disagrees with the worker."""

# The states of an entry before it waits for a round, first to land first; any other state is after them.
STATES = {"passed": 0, "testing": 1}
IN_LINE = 3  # turn's answer for an entry nothing puts ahead of its place


def turn(entry):
    """How far ahead of its place in line entry goes, lowest first: one `--front` put first that lands without the
    gate too (vocaro/queuekeeper#26), one `--front` or `qk queue front` put first, one a gate waiting for an unlocked
    screen lets go ahead (vocaro/queuekeeper#383), then the rest, IN_LINE."""
    if entry.get("front"): return 0 if entry.get("noGate") else 1
    return 2 if entry.get("screenAhead") else IN_LINE


def put_first(entries):
    """The one of entries, oldest first, that goes ahead of the rest, as a batch of its own, or None when each keeps
    its place."""
    return min((entry for entry in entries if turn(entry) < IN_LINE), key=turn, default=None)


def round_order(entries):
    """Waiting entries in the order rounds put them on main (Worker.choose): a batch that passed, then a batch in its
    gate, then those put first (turn), then the rest, each oldest first. It does not say which docs-only entries go
    ahead of code (Worker.docs_ahead), which takes the project's settings and each entry's paths."""
    return sorted(entries, key=lambda entry: (STATES.get(entry.get("state"), len(STATES)), turn(entry),
                                              entry.get("submitted") or 0, entry.get("id") or ""))
