"""The Now tab's sections as data, which any UI can draw: the verdict with its signs, Needs attention, and the Queue's
Testing and Up next lists, for one repository (one) and for every repository (everywhere). Everything here is plain
JSON, with no markup and no style names. The developer guide documents the vocabulary ("The Now tab's sections").

A panel's script and any other renderer only draw what these sections say: what is shown, in what order, in what words
and how pressing it is are decided here. A renderer fills in only what ticks or depends on its reader's clock, from the
times the sections give it (at)."""
import re
import shlex

from queuekeeper import views

ROLES = {"batch": "Current batch", "stacked": "Testing ahead"}
# A sign at one of these levels is quiet: the verdict already says it, so a renderer may leave it out.
QUIET = ("ok", "idle")
# Each entry state's tone; another state's is plain.
TONES = {"testing": "active", "passed": "active", "landed": "good", "failed": "danger", "conflict": "danger"}


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def plural(count, noun, nouns=None):
    return f"{count} {noun if count == 1 else nouns or noun + 's'}"


def span(seconds):
    """A fixed duration in two units, as the renderers show a ticking one: 45s, 4m 10s, 1h 5m."""
    seconds = max(0, round(seconds or 0))
    for unit, size, below, part in (("d", 86400, "h", 3600), ("h", 3600, "m", 60), ("m", 60, "s", 1)):
        if seconds >= size: return f"{seconds // size}{unit} {seconds % size // part}{below}"
    return f"{seconds}s"


def size(count):
    """Bytes as the page says them: 512 B, 40 KB, 1.5 MB, 2.0 GB."""
    count = count or 0
    if count < 1024: return f"{count} B"
    if count < 1024 ** 2: return f"{count / 1024:.0f} KB"
    if count < 1024 ** 3: return f"{count / 1024 ** 2:.1f} MB"
    return f"{count / 1024 ** 3:.1f} GB"


def usual_gate(trend):
    """The range a gate usually takes in a repository, {"low", "high"} seconds from the median to the nearest-rank p90 of
    its recent passing gate runs (the trend's), or None without them."""
    low, high = ((trend or {}).get(key) for key in ("medianGateSeconds", "p90GateSeconds"))
    return {"low": low, "high": high} if number(low) and number(high) and 0 < low <= high else None


def role_name(role):
    return ROLES.get(role, role)


# Text: a string, or a list of strings and times.

def at(when, how):
    """A time in a text, for the renderer to say: how is "since", "ago", "roughly", "time", "minute" or "clock". A time that is not
    known is nothing."""
    return {"at": when, "as": how} if number(when) else ""


def short_range(low, high):
    """A usual range as briefly as it reads: 18–20m where both ends are whole minutes under an hour, else as
    views.range_words says it (1h–1h 5m, or 12m once)."""
    words = views.range_words(low, high)
    both = re.fullmatch(r"(\d+)m–(\d+)m", words)
    return f"{both[1]}–{both[2]}m" if both else words


def landing(found):
    """An entry's estimated landing (the Queue panel's estimate) as text: when it may land, or why that is unknown."""
    if not found: return ""
    if found.get("unknown"): return f"unknown: {found['unknown']}"
    first, last = found["from"], found["to"]
    if first // 60 == last // 60: return ["about ", at(first, "minute")]
    return ["about ", at(first, "minute"), " to ", at(last, "minute")]


# Link targets.

def to_panel(panel, repository=None):
    return {"to": "panel", "panel": panel, "repository": repository}


def to_entry(repository, entry):
    return {"to": "entry", "repository": repository, "entry": entry}


def to_gate(repository, role, round_):
    return {"to": "gate", "repository": repository, "gate": role, "round": round_}


def to_log(repository, log):
    return {"to": "log", "repository": repository, "log": log}


def to_admission(repository, host, admission):
    return {"to": "admission", "repository": repository, "host": host, "admission": admission}


def issue(url):
    """A link to an issue, said by its number where the address names one: issue 41."""
    return {"text": "issue " + url.rsplit("/issues/", 1)[1] if "/issues/" in url else url, "link": {"to": "url", "url": url}}


def tag(repository):
    return {"text": repository, "repository": repository, "link": to_panel("queue", repository)}


# The pieces of the sections. `several` is whether every repository is shown, so that each piece names its own.

def entry_row(found, repository, several=False):
    repository = found.get("repository") or repository
    state = found.get("state")
    estimate = found.get("landing")
    facts = [found.get("id")]
    if estimate and not estimate.get("unknown"): facts.append(["lands ", *landing(estimate)])
    row = {"id": found.get("id"), "repository": repository, "state": state,
           "pill": {"text": state, "tone": TONES.get(state, "plain")},
           "title": found.get("subject") or found.get("id"), "link": to_entry(repository, found.get("id")),
           "facts": [fact for fact in facts if fact],
           "time": at(found["settled"], "ago") if number(found.get("settled")) else at(found.get("submitted"), "since")}
    # An entry still in the queue's time, said with what it is, for a renderer that draws it apart from the page's
    # columns: "queued 6m 50s ago".
    if not number(found.get("settled")) and number(found.get("submitted")): row["age"] = ["queued ", at(found["submitted"], "ago")]
    for key in ("session", "place"):
        if found.get(key): row[key] = found[key]
    if found.get("requests") and state == "queued":
        row["requests"] = [f"{record['lane']} · {environment(record)}" for record in found["requests"]]
    if estimate: row["landing"] = landing(estimate)
    # A few words for why it is unknown, as the queue view gives them (views.landing: brief).
    if estimate and estimate.get("brief"): row["landingBrief"] = estimate["brief"]
    if several and found.get("repository"): row["tag"] = tag(repository)
    return row


PHASES = {"sent": "Sent, not seen there yet", "checking": "Checking the original VM", "reserved": "Reserved", "preparing": "Preparing",
          "ready": "Ready", "running": "Testing",
          "collecting": "Collecting results", "disposing": "Verifying disposal", "quarantined": "Cleanup quarantined · No verdict",
          "unknown": "Placement unknown", "released": "Disposal confirmed", "unavailable": "No capable executor",
          "unconfirmed": "Cleanup uncertain", "blocked": "Earlier cleanup uncertain", "busy": "Admission busy",
          "not-started": "Stopped before a VM started"}


def environment(record, *, timings=False):
    """One line from the public gate or receipt, never from the current profile of a historical run."""
    name = f"VM {record.get('profile', '')}".strip()
    state = record["state"]
    if state == "requested": return "Requested " + name
    if state == "waiting": name = "Waiting for " + name
    elif state in ("unavailable", "unknown", "busy", "blocked", "not-started"): name = "Requested " + name
    if host := record.get("physicalHost"): name += " on " + host
    if revision := record.get("profileRevision"): name += f" · generation {revision}"
    parts = [name]
    if record.get("fresh") is False: parts.append("Last seen")
    if state != "waiting": parts.append(PHASES.get(state, state))
    if record.get("reason") and record["reason"] not in parts: parts.append(record["reason"])
    if number(record.get("elapsedSeconds")): parts.append(span(record["elapsedSeconds"]))
    if attempt := record.get("attempt"): parts.append("#" + attempt[:8])
    elif dispatch := record.get("dispatch"): parts.append("dispatch " + dispatch[:8])
    if record.get("stage") and record["outcome"] != "passed": parts.append(record["stage"])
    if result := record.get("outcome"):
        parts.append({"passed": "Passed", "failed": "Failed", "no-verdict": "No verdict"}[result])
    if timings:
        parts.extend(f"{key} {span(value)}" for key, value in record.get("phaseSeconds", {}).items())
    if record.get("next"): parts.append(record["next"])
    return " · ".join(parts)


def environment_link(record, repository, log=None):
    if record.get("kind") == "clean-vm" and record.get("attempt") and record.get("parentId") and not record.get("outcome"):
        return to_admission(repository, record["parentId"], record["attempt"])
    if log: return to_log(repository, log)
    return to_panel("farm", repository)


def gate_tile(found, usual, round_, repository, several=False):
    """A gate as a tile. A gate of the gate lane has a bar of how far it has gone against usual, the range that lane
    usually takes in its repository (usual_gate), past whose high end it is late. The text gives the range and the
    clock time the high end is reached, both to the nearest minute; a renderer adds how far over it is, from its own
    clock, in whole minutes and only once that is a minute or more. A renderer short of room says the range as usual
    and, until late, when it is due as due."""
    name, began = role_name(found.get("role")), found.get("began")
    repository = found.get("repository") or repository
    # Running goes unsaid: the tile's time, and any bar, say it; waiting, which they do not, is said.
    doing = "Waiting" if found.get("waiting") else found.get("phase")
    # Where every repository is shown, the title names the repository and the role both, since a repository may
    # have two gates, a batch and one testing ahead of it.
    tile = {"id": found.get("role"), "repository": repository, "title": f"{repository} · {name}" if several else name,
            "link": to_gate(repository, found.get("role"), round_), "entries": found.get("entries") or [],
            "state": "waiting" if found.get("waiting") else "running",
            "facts": [fact for fact in (found.get("lane"), doing, found.get("mac")) if fact],
            "time": at(began, "since")}
    if several: tile["mark"] = repository
    if record := found.get("isolation"):
        tile["facts"] = [found["lane"]]
        tile["state"] = "waiting" if record["state"] == "waiting" else "running"
        tile["environment"] = {"text": environment(record), "link": environment_link(record, repository, found.get("log")),
                               "label": "VM"}
    elif found.get("lane") == "gate" and usual and number(began):
        low, high = usual["low"], usual["high"]
        tile["bar"] = {"from": began, "low": low, "high": high, "lateAt": began + high,
                       "text": [f"Usually {views.range_words(low, high)} (", at(began + high, "time"), ")"],
                       "usual": f"usually {short_range(low, high)}", "due": ["ends ~", at(began + high, "time")]}
        # For a renderer short of room, all that the bar does not say: how far the gate has got, or that it waits.
        brief = "Waiting for a Mac" if found.get("waiting") else found.get("phase")
        if brief: tile["bar"]["brief"] = brief
    return tile


def bisecting(found, repository=None):
    found, who = found or {}, f"{repository}: " if repository else ""
    return (f"{who}bisecting {plural(found.get('suspects') or 0, 'entry', 'entries')}: older half {found.get('older') or 0}, "
            f"newer half {found.get('newer') or 'waiting for the older'}")


def verdict(health, said, began, repository):
    """Whether the queues are healthy, as `qk queue health` says it (health), then what they are doing (said), the
    forecast and the signs. began is when the earliest running gate began, for the forecast's bar."""
    level, cast = health["level"], health.get("forecast")
    found = {"id": "verdict", "kind": "verdict", "level": level, "label": health["label"], "summary": said,
             "text": health.get("summary") or health["sentence"],
             "signs": [{"id": one["name"], "level": one["level"], "title": one["title"], "text": one.get("short") or one["text"],
                        "detail": one["text"], "link": to_panel(one["panel"], repository),
                        **({"quiet": True} if one["level"] in QUIET else {})} for one in health["signs"]]}
    if cast:
        slow = level == "warning"
        found["forecast"] = {"heading": "Forecast", "text": ["Clears around " if slow else "Clears about ", at(cast["clearsAt"], "time")],
                             "bar": {"to": cast["clearsAt"], "late": slow,
                                     **({"from": began} if began and cast["clearsAt"] > began else {})}}
    return found


def attention(items, lines, repository, several=False):
    """What needs someone: the queues' own items, then the other panels' lines. None when nothing does."""
    rows = []
    for one in [*items, *lines]:
        about = one.get("repository") or repository
        links = []
        if one.get("entry"): links.append({"text": "Entry", "link": to_entry(about, one["entry"])})
        if one.get("log"): links.append({"text": "Log", "link": to_log(about, one["log"])})
        if one.get("issue"):
            links.append({"text": re.sub(r"^.*/issues/", "Issue ", one["issue"]), "link": {"to": "url", "url": one["issue"]}})
        if one.get("panel"): links.append({"text": "Open", "link": to_panel(one["panel"], None if several else repository)})
        row = {"id": f"{one.get('repository') or ''}\n{one.get('entry') or one.get('text')}", "level": one["level"],
               "title": one["title"], "text": one["text"], "links": links}
        if record := one.get("isolation"):
            row.update(title=record.get("lane") or one["title"], text=environment(record), wrap=True)
            row["id"] += "\n" + row["title"]
            if record.get("attempt") and not record.get("outcome") and record.get("kind") == "clean-vm":
                links.append({"text": "Guest", "link": environment_link(record, about)})
        if about: row["repository"] = about
        if several and one.get("repository"): row["tag"] = tag(about)
        if number(one.get("at")): row["time"] = at(one["at"], "ago")
        if one.get("reason"):
            row["reason"] = one["reason"]
            if one.get("detail") and one["detail"] != one["reason"]: row["detail"] = {"heading": "Why", "text": one["detail"]}
        if one.get("entry"): row["entry"] = one["entry"]
        if one.get("session"): row["session"] = one["session"]
        rows.append(row)
    if not rows: return None
    rows.sort(key=lambda row: row["level"] == "notice")  # a notice, such as a flaky test, after what needs acting on
    found = {"id": "attention", "kind": "needs", "heading": "Needs attention", "summary": plural(len(rows), "item"), "rows": rows}
    notices = [row for row in rows if row["level"] == "notice"]
    for row in notices: row["quiet"] = True
    if notices: found["quiet"] = quiet(notices)
    return found



def owner_inbox(repositories, unread=()):
    """The outstanding outcomes from all readable repositories, ordered by responsibility and severity. Each says why
    in one sentence; the whole message is on the entry's page, or for a hold on its queue's."""
    parties = {"owner": (0, "Owner"), "unknown": (1, "Responsibility unknown"), "session": (2, "Session")}
    ranked = []
    for repository, found in repositories:
        for outcome in found.get("actionableOutcomes", []):
            recovery = outcome["recovery"]
            rank, who = parties.get(recovery.get("responsibleParty"), parties["unknown"])
            hold = outcome["kind"] == "hold"
            title = "Held" if hold else "Conflict" if outcome["state"] == "conflict" else "Came back"
            entry = outcome.get("entry")
            commands = recovery.get("suggestedCommands", [])
            links = [{"text": "Queue", "link": to_panel("queue", repository)}] if hold else [
                {"text": "Entry", "link": to_entry(repository, entry)}]
            if outcome.get("log"): links.append({"text": "Log", "link": to_log(repository, outcome["log"])})
            row = {"id": f"inbox\n{repository}\n{entry or 'hold'}", "level": "danger" if hold else "warning",
                   "title": f"{who} · {title}", "tag": tag(repository), "repository": repository,
                   "text": outcome.get("subject") or "", "wrap": True, "links": links,
                   "reason": outcome["reason"], "time": at(outcome.get("at"), "ago")}
            if commands:
                row["detail"] = {"heading": "Run in project checkout", "text": "\n".join(shlex.join(command) for command in commands)}
            ranked.append(((rank, not hold, -(outcome.get("at") or 0), repository.casefold()), row))
    rows = [row for _, row in sorted(ranked, key=lambda pair: pair[0])]
    summary = plural(len(rows), "outcome")
    if unread: summary += f" · {plural(len(unread), 'queue')} could not be read"
    return {"id": "owner-inbox", "kind": "needs", "heading": "Owner inbox", "summary": summary,
            "rows": rows, "empty": "No outstanding outcomes in readable queues." if unread else "No outstanding outcomes."}

def quiet(notices):
    """A line for the notices among what needs attention, which need no one now, for a renderer short of room to show
    in their place until asked: how many flaky tests (or notices of other kinds), and whether an issue tracks each."""
    words = plural(len(notices), "flaky test") if all(row["title"] == "Flaky" for row in notices) else plural(len(notices), "notice")
    tracked = all(any(link["link"].get("to") == "url" and "/issues/" in link["link"].get("url", "") for link in row["links"])
                  for row in notices)
    return words + (("" if len(notices) == 1 else ", each") + " tracked by an issue" if tracked else "")


def queue(rounds, active, pending, repository, several=False, session=None):
    """The queue front to back: the rounds being tested, each gate a tile, and the entries in them; then what waits, in
    the order it is taken, or oldest first where every repository's is shown. A gate shows the entries it tests that
    no gate before it shows, so an entry tested twice, in a batch and ahead of it, is drawn once."""
    tiles = [gate_tile(gate, round_.get("usualGateSeconds"), round_.get("name"), repository, several)
             for round_ in rounds for gate in round_.get("gates") or []]
    shown = set()
    for tile in tiles:
        tile["shows"] = [one for one in tile["entries"] if (tile["repository"], one) not in shown]
        shown.update((tile["repository"], one) for one in tile["shows"])
    rows = lambda found: [entry_row(one, repository, several) for one in found]
    testing = {"id": "testing", "heading": "Testing now", "gates": tiles, "rows": rows(active),
               "summary": f"{plural(len(active), 'entry', 'entries')} in {plural(len(tiles), 'run')}",
               "notes": [bisecting(round_["bisect"], round_.get("repository") if several else None)
                         for round_ in rounds if round_.get("bisect")]}
    if not active and not tiles:
        testing["empty"] = "None of this session's entries is being tested." if session else "Nothing is being tested."
    order = "oldest first, each in its own repository's queue" if several else "in the order it is taken"
    following = {"id": "next", "heading": "Waiting", "ordered": True, "rows": rows(pending), "gates": [], "notes": [],
                 "summary": f"{plural(len(pending), 'entry', 'entries')} · {order}" if pending else ""}
    if not pending:
        following["empty"] = "None of this session's entries waits for a round." if session else "Nothing is waiting for a round."
    found = {"id": "queue", "kind": "lists", "heading": "Queue",
             "summary": f"{len(active)} testing · {len(pending)} waiting", "groups": [testing, following]}
    if session: found["brief"] = brief(active, pending)
    return found


def brief(active, pending):
    """One session's entries in a line: none, or how many are testing and waiting, and when the one entry there is
    may land if that is known."""
    if not active and not pending: return "no entries"
    counts = " · ".join(words for count, words in ((len(active), f"{len(active)} testing"), (len(pending), f"{len(pending)} waiting"))
                        if count)
    estimate = (active + pending)[0].get("landing") if len(active) + len(pending) == 1 else None
    return [counts, " · lands ", *landing(estimate)] if estimate and not estimate.get("unknown") else counts


def kept(session, rounds, active, pending, items):
    """(rounds, active, pending, items) with the entries of one agent session alone: its entries, the gates that test
    them, the items about them, and the items about no entry, such as a hold, which concern every session."""
    if not session: return rounds, active, pending, items
    own = lambda found: [one for one in found if one.get("session") == session]
    active, pending = own(active), own(pending)
    mine = {(one.get("repository"), one.get("id")) for one in active}
    rounds = [{**round_, "gates": gates} for round_ in rounds
              if (gates := [{**gate, "entries": [one for one in gate["entries"] if (round_.get("repository"), one) in mine]}
                            for gate in round_.get("gates") or []
                            if any((round_.get("repository"), one) in mine for one in gate.get("entries") or [])])]
    return rounds, active, pending, [one for one in items if not one.get("entry") or one.get("session") == session]


def with_finished(section, recent, repository, session):
    """Keep the last few isolated results for this chat after its gate leaves the round."""
    if session:
        rows = []
        for one in recent:
            if one.get("session") != session or not one.get("attempts"): continue
            row = entry_row(one, repository, several=repository is None)
            row["facts"] = [f"{record['lane']} · {environment(record)}" for record in one["attempts"]]
            rows.append(row)
        if rows: section["finished"] = rows[:3]
    return section


def earliest(rounds):
    return min((gate["began"] for round_ in rounds for gate in round_.get("gates") or [] if number(gate.get("began"))), default=None)


def one(repository, found, active, pending, session=None):
    """The sections of one repository's Queue answer (found, queue.data)."""
    overview = found["overview"]
    rounds = [{**found["round"], "usualGateSeconds": usual_gate(overview.get("trend"))}] if found.get("round") else []
    first = (verdict(found["health"], f"{overview['headline']}. {overview['detail']}", earliest(rounds), repository)
             if found.get("health") else {"id": "verdict", "kind": "verdict", "level": overview["level"],
                                          "heading": overview["headline"], "text": overview["detail"]})
    lines = [line for line in overview["lines"] if line.get("panel") != "queue" and line.get("level") in ("danger", "warning")]
    rounds, active, pending, items = kept(session, rounds, active, pending, found.get("attention") or [])
    return [section for section in (first, attention(items, lines, repository),
                                    with_finished(queue(rounds, active, pending, repository, session=session),
                                                  found.get("recent", []), repository, session)) if section]


def everywhere(found, session=None):
    """The sections of every repository's Queue answers combined (found, queue.combine)."""
    counts = found["counts"]
    # The queues' count holds the entries being tested too: said apart, as the Waiting list shows them.
    after = max(0, counts["waiting"] - counts["testing"])
    said = " · ".join(filter(None, (plural(len(found["repositories"]), "repository", "repositories"),
                                    f"{counts['testing']} testing" if counts["testing"] else None,
                                    f"{after} waiting" if after else None if counts["testing"] else "nothing queued")))
    first = (verdict(found["health"], said, earliest(found["rounds"]), None) if found.get("health")
             else {"id": "verdict", "kind": "verdict", "heading": said})
    lines = [line for line in found["lines"] if line.get("panel") != "queue"]
    rounds, active, pending, items = kept(session, found["rounds"], found["active"], found["pending"], found.get("attention") or [])
    return [section for section in (first, attention(items, lines, None, several=True),
                                    with_finished(queue(rounds, active, pending, None, several=True, session=session),
                                                  [one for repo in found["repositories"] for one in repo.get("recent", [])],
                                                  None, session)) if section]


# An entry's and a gate's own pages: their facts, {label, text, link}, with what is not known left out.

def facts(rows):
    return [{"label": label, "text": text if isinstance(text, (str, list, dict)) else str(text), **({"link": link} if link else {})}
            for label, text, link in rows if text not in (None, "")]


def log_fact(repository, log):
    return ("Output", "log" if log else None, to_log(repository, log) if log else None)


def entry_facts(found, repository):
    estimate = found.get("landing") or {}
    checks = "Gate bypass requested" if found.get("noGate") else "Landed ungated" if found.get("ungated") else None
    return facts([(label, text, None) for label, text in (
        ("Status", found.get("state")), ("Branch", found.get("branch")), ("Submitted", at(found.get("submitted"), "clock")),
        ("Estimated landing", landing(estimate)),
        ("Estimated from", "; ".join(estimate["basis"]) if estimate.get("basis") else None),
        ("Session", found.get("session")), ("Settled", at(found.get("settled"), "clock")), ("Commits", found.get("commits")),
        ("Tip", found.get("tip")), ("Base", found.get("base")), ("Landed as", found.get("landedAs")),
        ("Priority", "Front of the queue" if found.get("front") else None), ("Checks", checks),
        ("Flaky tests", found.get("flakes")))] + [log_fact(repository, found.get("log"))] +
                 [(record["lane"], environment(record), None) for record in found.get("requests", [])] +
                 [(record["lane"], environment(record, timings=True), to_log(repository, record["log"]) if record.get("log") else None)
                  for record in found.get("attempts", [])])


def gate_facts(found, repository):
    if record := found.get("isolation"):
        return facts([("Lane", found.get("lane"), None), ("Elapsed", at(found.get("began"), "since"), None),
                      ("Request", environment({**record, "state": "requested"}) if found.get("environment") else None, None),
                      ("Environment", environment(record), environment_link(record, repository, found.get("log"))),
                      log_fact(repository, found.get("log"))])
    return facts([(label, text, None) for label, text in (
        ("Status", "Waiting" if found.get("waiting") else "Running"), ("Lane", found.get("lane")), ("Mac", found.get("mac")),
        ("Elapsed", at(found.get("began"), "since")), ("Phase", found.get("phase")), ("Waiting for", found.get("waiting")),
        ("Waiting since", at(found.get("waitingSince"), "clock")))] + [log_fact(repository, found.get("log"))])


def gate_notes(found):
    if found.get("role") != "stacked": return []
    return [{"heading": role_name("stacked"), "text": "New arrivals are tested on top of the current batch. They can land after that "
             "batch lands; if its result changes, they are tested again."}]
