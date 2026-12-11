"""The Activity tab: what the queue did, newest first, one row for each round it tested and one line for each time
it was held, resumed, closed or reopened (queuekeeper.round_feed); and every repository's at once (everywhere), merged
by time. present adds what the page says of each row: its pills, chips, links and words, and what it is found by."""
import time

from queuekeeper import round_feed, trends
from . import each
from .. import now as words

TITLE, ORDER = "Activity", 90
ROUNDS = round_feed.ROUNDS  # the rounds a repository's feed shows, newest first; ?rounds asks for more


def notice(event):
    """A hold, resume, closure or reopening in words."""
    kind = event["kind"]
    if kind == "queue.held": return f"The queue was held {event.get('why') or ''}".strip()
    if kind == "queue.resumed": return "The queue resumed" + (f" after it was held {event['was']}" if event.get("was") else "")
    if kind == "queue.closed": return f"The queue was closed to new entries by {event.get('by') or 'someone'}" + (f": {event['why']}" if event.get("why") else "")
    if kind == "queue.renewed": return f"The closure by {event.get('by') or 'someone'} was renewed"
    if kind == "queue.lapsed": return f"The queue reopened by itself: the closure by {event.get('by') or 'someone'} lapsed"
    return "The queue reopened to new entries"


def reason(why):
    """The first clause of why, as the Now tab's Needs attention gives it (queue.reason)."""
    from . import load
    return load("queue").reason(why)


def rounds(journal, now, most=ROUNDS):
    """The last most rounds and the notices among them, newest first (round_feed.feed), each notice in words and each
    entry that came back with the first clause of why."""
    found = round_feed.feed(journal, now, most)
    for one in found:
        if one["kind"] == "notice":
            event = {"kind": one.pop("notice"), **{key: one.pop(key) for key in ("by", "why", "was")}}
            one["text"] = notice(event)
        for entry in one.get("entries", []):
            if entry.get("why"): entry["reason"] = reason(entry["why"])
    return found


def most_of(query):
    try: return max(ROUNDS, min(2000, int(query.get("rounds") or ROUNDS)))
    except ValueError: raise LookupError("rounds is a number") from None


def facts(repository, query):
    """The feed's rows and how many rounds the journal holds, before present says them."""
    journal = repository.events()
    return {"feed": rounds(journal, time.time(), most_of(query)), "total": sum(1 for event in journal if event["kind"] == "round.began")}


def data(repository, query):
    return present(facts(repository, query), getattr(repository, "name", None))


# How the page says an entry's state: a pill's style and its words.
PILLS = {"landed": "landed", "back": "failed", "conflict": "conflict", "removed": "removed", "testing": "testing", "retested": "queued"}
SAID = {"landed": "landed", "back": "came back", "conflict": "conflicted", "removed": "removed", "testing": "testing", "retested": "tested again"}
# "running", not "run": the Now tab styles a gate tile as .run, which a chip of that class would take on.
CHIPS = {"running": "running", "passed": "ok", "unmeasured": "unknown", "failed": "bad"}
FILTERS = (("everything", "Everything"), ("back", "Came back"), ("landed", "Landed"))


def chip(lane, repository):
    """A lane's chip: its tone, its label, what follows it (how it ended, unless it passed), its title and its log."""
    tone = CHIPS[trends.outcome(lane.get("status"))]
    said = {"running": "running", "ok": "passed", "unknown": "unmeasured", "bad": f"exited {lane.get('status')}"}[tone]
    label = " ".join(part for part in (lane.get("role") if lane.get("role") != "batch" else None, lane.get("lane")) if part)
    took = words.span(lane["seconds"]) if words.number(lane.get("seconds")) else None
    after = None if tone == "ok" else " · " + ((f"{took} so far" if took else "running") if tone == "running" else said)
    return {"tone": tone, "label": label, "after": after, "title": f"{label}: {said}" + (f", {took}" if took else "") + (". Opens its log." if lane.get("log") else ""),
            "link": words.to_log(repository, lane["log"]) if lane.get("log") else None}


def round_row(one, repository):
    """A round as the page draws it: whether it came back or landed, its pills, each entry's link and why, its flaky
    tests and its lanes' chips, and the text a search finds it by."""
    where = one.get("repository") or repository
    entries, several = one["entries"], len(one["entries"]) > 1
    states = list(dict.fromkeys(entry["state"] for entry in entries))
    if "testing" in states: pills = [{"tone": "testing", "text": "testing"}]
    else: pills = [{"tone": PILLS[state], "text": (f"{sum(entry['state'] == state for entry in entries)} " if several else "") + SAID[state]} for state in states]
    found = [one.get("repository"), one.get("round"), *(value for entry in entries for value in (entry.get("subject"), entry.get("branch"), entry.get("id"), entry.get("landedAs"))),
             *(lane.get("lane") for lane in one["lanes"]), *(flake.get("test") for flake in one["flaky"])]
    return {**one, "back": round_feed.came_back(one), "landed": round_feed.landed(one), "pills": pills,
            "together": words.plural(len(entries), "entry", "entries") + " tested together" if several else None,
            "landedAs": "→ " + entries[0]["landedAs"][:8] if len(entries) == 1 and entries[0].get("landedAs") else None,
            "entries": [{**entry, "title": entry.get("subject") or entry["id"], "link": words.to_entry(where, entry["id"]),
                         "pill": {"tone": PILLS[entry["state"]], "text": SAID[entry["state"]]} if several else None,
                         "said": entry.get("reason") or entry.get("why"),
                         "whole": entry["why"] if entry.get("reason") and entry["reason"] != entry.get("why") else None} for entry in entries],
            "flaky": [{**flake, "issueLink": words.issue(flake["issue"]) if flake.get("issue") else None} for flake in one["flaky"]],
            "chips": [chip(lane, where) for lane in one["lanes"]],
            "find": "\n".join(str(value).lower() for value in found if value)}


def present(answer, repository=None):
    """answer, its rows said as the page draws them (round_row), with what the page says when nothing is shown and the
    way to older rounds."""
    count = sum(one["kind"] == "round" for one in answer["feed"])
    return {**answer, "feed": [round_row(one, repository) if one["kind"] == "round" else one for one in answer["feed"]],
            "filters": [{"value": value, "label": label} for value, label in FILTERS],
            "empty": "No round has run yet." if not answer["feed"] else None,
            "noMatch": f"Nothing in the last {words.plural(count, 'round')} matches.",
            "older": {"rounds": count + ROUNDS, "text": f"Show older rounds · {answer['total'] - count:,} more"} if count < answer["total"] else None,
            "unreadSaid": [f"{one['name']} cannot be read: {one['error']}" for one in answer.get("unread") or []]}


def combine(parts, most=ROUNDS):
    """Every repository's feed at once, from parts, [(name, its Activity answer (data), None)] or (name, None, why
    it cannot be read), merged newest first and cut at most rounds, each row naming its repository."""
    rows = sorted(({**one, "repository": name} for name, found, _ in parts if found for one in found["feed"]), key=lambda one: -one["time"])
    kept, count = [], 0
    for one in rows:
        if one["kind"] == "round":
            if count == most: break
            count += 1
        kept.append(one)
    return {"feed": kept, "total": sum(found["total"] for _, found, _ in parts if found),
            "unread": [{"name": name, "error": why} for name, found, why in parts if found is None]}


def everywhere(repositories, query):
    most = most_of(query)
    return present(combine(each(repositories, lambda repository: facts(repository, query)), most))
