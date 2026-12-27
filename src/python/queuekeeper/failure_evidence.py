"""What one look at a failed gate found (Evidence), and the decisions the merge queue makes from such facts alone
(vocaro/queuekeeper#625).

Each rerun of a failed gate returns its own Evidence, which the decision that uses it is handed, so that no attempt
reads what another one left behind. The queue's worker (merge_queue.Worker) collects the facts, from the gate's log,
Git and the reruns, and acts on the outcome: nothing here runs a command, reads the queue, logs or keeps anything
between calls."""
from dataclasses import dataclass

# What one look at a failed gate came to (Evidence.outcome).
BISECT = "bisect"        # nothing settled: bisect, or send back a lone entry
LAND = "land"            # every failed test passed alone, and the batch cannot reach it: it lands by its flakes
REGATE = "regate"        # gate the same commits again, once: an isolated lane, a gate cut short, or a flaky failure
WITHDRAWN = "withdrawn"  # an entry left the queue while the failed tests waited to run alone
VOIDED = "voided"        # the gate failed though its tests passed: no verdict on them
NAMED = "named"          # an entry answers for it, as it adds, changes or removes the tests: it goes back
REFUSED = "refused"      # qk unittest refused the gate before running anything: blame reads the refusal
CONFIRMED = "confirmed"  # reruns alone confirmed failures: blame reads them

# What a failed qk unittest log asks for before any test is rerun (read_log), beside REFUSED.
PASSED = "passed"        # its verdict was OK
UNNAMED = "unnamed"      # it names no failed test
TOO_MANY = "too many"    # more failed than a flake would fail
RERUN = "rerun"          # run each failed test alone


@dataclass(frozen=True)
class Evidence:
    """One look at one failed gate. outcome says which of the other fields the decision reads."""
    outcome: str = BISECT
    flakes: list | None = None    # LAND: the flakes the batch lands by
    cause: str | None = None      # VOIDED: why the gate is no verdict
    at_once: bool = False         # VOIDED: running again would give the same, so the queue holds
    named: tuple | None = None    # NAMED: (the entry, why it goes back)
    refusal: tuple | None = None  # REFUSED: (lane, the refusal's line, the queue's settings)
    confirmed: dict | None = None  # CONFIRMED: the tests confirmed, and what blame runs them by (Worker.blame)
    # What the reruns saw, whatever the outcome, which a probe of the search for entries that fail together reads
    # (Probe.confirm): whether a test failed again alone, and whether every failed test passed alone at least once.
    repeated: bool = False
    passed_alone: bool = False


def once(gated_before):
    """REGATE the first time a commit, or a batch with a flaky failure, asks to be gated again, BISECT after that."""
    return BISECT if gated_before else REGATE


def after_passing_alone(barred, cut_short, gated_before):
    """What a batch whose failed tests all passed alone does: BISECT when barred, as it reaches a failed test; when
    the gate was cut short, so that what it left unfinished never ran, REGATE once and then BISECT; else LAND."""
    if barred: return BISECT
    if cut_short: return once(gated_before)
    return LAND


def read_log(tests, refusal, passed, most):
    """What a failed qk unittest log asks for: tests, the ids it names as failed, or None; refusal, the line that
    refused the run before it started, when the log has one and no summary; passed, whether its verdict was OK; most,
    the number of tests beyond which they are not rerun."""
    if tests is None:
        if refusal: return REFUSED
        return PASSED if passed else UNNAMED
    return TOO_MANY if len(tests) > most else RERUN


def passed_gate(lane, short, removing, entries, error):
    """(the Evidence or None, the ID of the entry to send back or None, what the log says) of a failed gate whose
    tests all passed (vocaro/queuekeeper#290): short, the line that says it ran too few tests, or None; removing,
    {entry ID: what it removes} of the entries that remove test definitions; entries, how many the batch has; error,
    why the lane's receipt says it failed, or None. An entry to send back comes with no Evidence, as its reason names
    the entry, which the caller holds."""
    if short is None:
        cause = (f"{lane} failed though qk unittest's verdict was OK, so its tests gave no verdict"
                 + (f": {error}" if error else ""))
        return Evidence(VOIDED, cause=cause), None, f"{cause}: no rerun of a test and no bisect"
    if len(removing) == 1:
        [(identifier, removed)] = removing.items()
        return None, identifier, (f"{lane} ran too few tests, though every test it ran passed, and only {identifier} "
                                  f"removes tests from its suite ({removed}), which no rerun would change: {short}")
    found = (f"{'no entry' if not removing else f'{len(removing)} entries'} of the batch's {entries} "
             + ("remove tests" if len(removing) > 1 else "removes tests")
             + (f" ({'; '.join(f'{key}: {words}' for key, words in removing.items())})" if removing else ""))
    cause = (f"{lane} ran too few tests, though every test it ran passed, and {found}, so no commit is blamed and "
             f"no rerun would change the count: {short}")
    return Evidence(VOIDED, cause=cause, at_once=True), None, f"{cause}: holding"


def refusal_culprit(modules, reached, doubt, entries):
    """(the one entry's ID, how it brings the refusal, None), or (None, None, why no one entry is blamed): modules,
    the test modules the refusal names; reached, {entry ID: how it brings it}; doubt, why some entry could not be
    read, or None; entries, how many the batch has."""
    if not doubt and len(reached) == 1:
        [(identifier, reason)] = reached.items()
        return identifier, reason, None
    if doubt: return None, None, doubt
    if not modules: return None, None, "the refusal names no test module"
    return None, None, (f"{'no entry' if not reached else f'{len(reached)} entries'} of the batch's {entries} "
                        + ("bring it" if len(reached) > 1 else "brings it")
                        + (f" ({'; '.join(f'{key}: {why}' for key, why in reached.items())})" if reached else ""))


def reached_entry(test, reached, entries):
    """(the one entry's ID that a confirmed failure of test reaches, why, None), or (None, None, what the log says
    of blaming no commit): reached, {entry ID: why test reaches it}; entries, how many the batch has."""
    if len(reached) == 1:
        [(identifier, why)] = reached.items()
        return identifier, why, None
    return None, None, (f"{test} reaches {'no entry' if not reached else f'{len(reached)} entries'} of the batch's "
                        f"{entries}" + (f" ({'; '.join(f'{key}: {why}' for key, why in reached.items())})"
                                        if reached else "") + ", so its imports and output blame no commit")


def one_culprit(found, whys, owners):
    """(the one entry's ID to blame, None), or (None, what the log says): found, the IDs the confirmed failures
    reach, each named in whys; owners, {test: entry ID} of the tests that passed alone which an entry adds or
    changes."""
    if len(found) != 1:
        return None, f"the failed tests reach different entries ({'; '.join(whys)}), so their imports and output blame no commit"
    [identifier] = found
    others = {test: owner for test, owner in owners.items() if owner != identifier}
    if others:
        return None, (f"the confirmed failures reach {identifier}, but {', '.join(others)}, which passed alone, "
                      f"{'is' if len(others) == 1 else 'are'} {', '.join(sorted(set(others.values())))}'s, which the "
                      "batch adds or changes, so their imports and output blame no commit")
    return identifier, None
