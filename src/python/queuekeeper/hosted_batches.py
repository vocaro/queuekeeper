"""GitHub batch pull requests, with publication and settlement bound to a durable candidate.

This module keeps the journal and speaks to GitHub and the batch branch. It never sees the queue's worker: a round
is given a Round, of inputs, and the Operations it may ask of the merge queue, and returns an outcome (Idle,
Continued, Requeue, Rejected or Merged) on which the merge queue counts and settles the entries
(vocaro/queuekeeper#626; the developer guide's "Hosted pull-request batches")."""
from dataclasses import dataclass
import json
import os
import re
import time
from pathlib import Path
from typing import Protocol
import uuid

from . import config as configuration, hosted_validation, pull_requests

JOURNAL = "hosted-batch.json"
PREFIX = "queuekeeper/batch/"


@dataclass(frozen=True)
class Round:
    """What one hosted round starts from. directory holds the journal (journal_path)."""
    selected: list        # the entries the queue chose, which a new batch takes; a journaled batch keeps its own
    base: str             # origin/main's commit
    config: dict          # main's settings at base
    root: Path            # the checkout whose origin is the GitHub repository
    main_checkout: Path   # where origin/main is fetched and read
    checkout: Path        # the worker's own, which holds the candidate and pushes the batch branch
    directory: Path       # the queue's, in the common Git directory
    logs: Path


@dataclass(frozen=True)
class LocalGate:
    """What the combined local gate of the exact candidate came to (Operations.gate). hook says the pre-push hook,
    not a lane, gave the outcome. measured and executions are a pass's record."""
    outcome: str          # "passed", "withdrawn", "no verdict", "failed" or "unverified"
    log: object = None
    hook: bool = False
    measured: object = None
    executions: dict | None = None


@dataclass(frozen=True)
class Candidate:
    """What Operations.integrate put on top of the base: entries, those that applied; head, the commit; alone,
    whether the queue's round is one entry on its own."""
    entries: list
    head: str | None = None
    alone: bool = False


class Operations(Protocol):
    """All that a hosted round may ask of the merge queue. None lets the round choose an entry's state: the queue
    settles what original_lapse or the original checks refuse, and what integrate cannot put on the base."""

    def say(self, words): """A line in the worker's log."""
    def prepare(self): """Make the worker's own checkout, when it has none."""
    def entry(self, identifier): """The entry's record as it stands, or None."""
    def withdraw_lapsed(self, github, entries):
        """Take out each entry whose original pull request original_lapse refuses: True when any was."""
    def original_checks_failed(self, entries):
        """Read the original pull requests' required checks, record them, and send back a failed one: True when
        any entry was taken out or sent back. Holds while a check is waiting."""
    def integrate(self, selected, base):
        """A Candidate: selected on top of base, each pull request merged by its own head; the rest are settled."""
    def stage(self, entries, head, alone):
        """Put the checkout at exactly head and resolve the lanes its entries require isolated: True when any."""
    def reuse_local_pass(self, head, executions):
        """Whether a recorded local pass's receipts still give head every required isolation."""
    def begin(self, entries, head, base):
        """Mark entries testing and start the round's account of head on base."""
    def gate(self, head):
        """A LocalGate: the project's lanes, and its pre-push hook when they do not cover it, on exactly head.
        stage and begin come first: stage resolves the isolation it verifies, begin names the round it gates."""
    def record_evidence(self, entries, checks, number, log, status):
        """Record the candidate's checks, its batch pull request and the log of them on each waiting entry."""
    def forget_evidence(self, entries):
        """Drop the candidate's checks and batch pull request from the waiting entries."""
    def waiting(self, words):
        """Say in the round's account what the queue waits for."""


@dataclass(frozen=True)
class Idle:
    """There is nothing for a hosted round to do."""


@dataclass(frozen=True)
class Continued:
    """The round went on, and leaves no entry for the queue to move."""


@dataclass(frozen=True)
class Requeue:
    """The candidate is retired, or was never made: its waiting entries go back to the queue."""
    entries: list


@dataclass(frozen=True)
class Rejected:
    """The candidate failed, and its pull request and branch are retired: the queue bisects entries, or sends a lone
    one back, saying why when given, then calls discard, which must be the next write. alone is the candidate's."""
    entries: list
    log: object
    why: str | None = None
    alone: bool = False


@dataclass(frozen=True)
class Merged:
    """GitHub's merge of the authorized candidate, proved from Git and GitHub. The queue settles remaining, the
    entries not yet landed, then calls retire, which must be the next write."""
    remaining: list
    base: str
    head: str
    merge: str
    checks: dict
    number: int
    gate: object
    executions: dict | None
    github: object
    batch: dict
    request: dict


class GitHub:
    def __init__(self, root):
        from .merge_queue import github_repository
        self.root = root
        status, url, reason = pull_requests.git(root, "remote", "get-url", "origin")
        self.repository = github_repository(url) if not status else None
        if not self.repository:
            raise ValueError(f"hosted batches require a GitHub origin: {reason or 'unknown repository'}")
        status, push_url, _ = pull_requests.git(root, "remote", "get-url", "--push", "origin")
        if status or github_repository(push_url) != self.repository:
            raise ValueError("hosted batches require origin's fetch and push URLs to identify the same GitHub repository")

    def api(self, path="", method="GET", fields=(), missing=False, pages=False):
        from .merge_queue import Hold, CLEARS
        command = ["gh", "api", "--hostname", "github.com", "--method", method]
        if pages: command += ["--paginate", "--slurp"]
        command.append(f"repos/{self.repository}{path}")
        for key, value in fields:
            command += ["-f", f"{key}={value}"]
        status, out, err = pull_requests.run(command, self.root)
        if status:
            if missing and "HTTP 404" in err: return None
            raise Hold(CLEARS, f"GitHub {method} {path or 'repository'} gave no usable answer: {err or out or status}")
        try: result = json.loads(out)
        except ValueError as error:
            raise Hold(CLEARS, f"GitHub {method} {path} returned no JSON: {error}") from error
        if pages:
            if not isinstance(result, list) or any(not isinstance(page, list) for page in result):
                raise Hold(CLEARS, f"GitHub {path} returned an incomplete listing")
            found = [item for page in result for item in page]
            if any(not isinstance(item, dict) for item in found):
                raise Hold(CLEARS, f"GitHub {path} returned an incomplete listing")
            return found
        if not isinstance(result, dict):
            raise Hold(CLEARS, f"GitHub {path} returned an incomplete record")
        return result

    def request(self, number):
        return self.api(f"/pulls/{number}")

    def approval(self, number, original, label):
        """pull_requests.approval of original, GitHub's record of pull request number, at its head."""
        head = original["head"]
        return pull_requests.approval(self.root, number, head["sha"], label, (head.get("repo") or {}).get("full_name"),
                                      head.get("ref"), self.repository)

    def find_batch(self, branch):
        owner = self.repository.split("/", 1)[0]
        return self.api(f"/pulls?state=all&base=main&head={owner}:{branch}&per_page=100", pages=True)

    def create_batch(self, batch):
        return self.api("/pulls", "POST", (("base", "main"), ("head", batch["branch"]),
                        ("title", f"Queuekeeper batch {batch['id']}"), ("body", marker(batch))))

    def merge(self, number, head):
        return self.api(f"/pulls/{number}/merge", "PUT", (("sha", head), ("merge_method", "merge")))

    def close(self, number):
        return self.api(f"/pulls/{number}", "PATCH", (("state", "closed"),))

    def protection(self, required):
        """Require a server-side up-to-date check with no bypass for this credential before using GitHub merge."""
        from .merge_queue import Hold, OWNER
        repository = self.api()
        if repository.get("allow_merge_commit") is not True:
            raise Hold(OWNER, "hosted batches require GitHub merge commits to be enabled")
        classic = self.api("/branches/main/protection", missing=True)
        rules = self.api("/rules/branches/main", pages=True)
        strict = False
        enforced = set()
        declared = {(check.name, check.app_id) for check in required}

        def matches(check, provider):
            name, app = check.get("context"), check.get(provider)
            return any(name == wanted and (app in (None, -1) or app == expected) for wanted, expected in declared)

        if classic:
            checks = classic.get("required_status_checks") or {}
            required_checks = checks.get("checks") or []
            required_names = set(checks.get("contexts") or [])
            if (any(not matches(check, "app_id") for check in required_checks)
                    or required_names - {name for name, _ in declared}):
                raise Hold(OWNER, "pullRequests.candidateChecks does not cover GitHub's required branch checks")
            if (classic.get("required_linear_history") or {}).get("enabled") is True:
                raise Hold(OWNER, "hosted batches require merge commits, incompatible with GitHub linear history")
            if (classic.get("enforce_admins") or {}).get("enabled") is True:
                enforced.update((check.get("context"), check.get("app_id")) for check in required_checks)
                strict = bool(checks.get("strict") is True and required_checks)
        for rule in rules:
            if rule.get("type") in ("merge_queue", "required_linear_history"):
                raise Hold(OWNER, f"hosted batches cannot use GitHub's {rule['type']} rule on main")
            if rule.get("type") == "pull_request":
                methods = (rule.get("parameters") or {}).get("allowed_merge_methods")
                if methods is not None and "merge" not in methods:
                    raise Hold(OWNER, "the applicable GitHub ruleset forbids merge commits")
            if rule.get("type") != "required_status_checks": continue
            parameters = rule.get("parameters") or {}
            checks = parameters.get("required_status_checks") or []
            if any(not matches(check, "integration_id") for check in checks):
                raise Hold(OWNER, "pullRequests.candidateChecks does not cover the applicable GitHub ruleset checks")
            identifier = rule.get("ruleset_id")
            if not identifier or not checks: continue
            # The repository endpoint includes inherited rulesets; if it cannot expose the rule and bypass policy,
            # the worker cannot establish that its credential is constrained by this rule.
            ruleset = self.api(f"/rulesets/{identifier}?includes_parents=true", missing=True)
            if ruleset and ruleset.get("enforcement") == "active" and (
                    ruleset.get("bypass_actors") == [] or ruleset.get("current_user_can_bypass") == "never"):
                enforced.update((check.get("context"), check.get("integration_id")) for check in checks)
                strict |= parameters.get("strict_required_status_checks_policy") is True
        if not strict or not declared <= enforced:
            raise Hold(OWNER, "hosted batches require all candidate checks with their GitHub App IDs to be enforced "
                              "on main, strict up-to-date checks and no bypass for the merging credential; "
                              "configure branch protection or a ruleset")


# The journal is in place.directory, whether place is the queue or a Round.
def journal_path(place):
    return place.directory / JOURNAL


def active(place):
    return journal_path(place).exists()


def read(place):
    path = journal_path(place)
    if not path.exists(): return None
    batch = json.loads(path.read_text())
    if (not isinstance(batch, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(batch.get("id")))
            or batch.get("branch") != PREFIX + batch["id"]
            or any(not re.fullmatch(r"[0-9a-f]{40}", str(batch.get(key))) for key in ("base", "head"))
            or batch.get("mode") not in ("hosted", "combined")
            or ("rejected" in batch and (not isinstance(batch["rejected"], dict) or not batch["rejected"].get("log")))
            or not isinstance(batch.get("entries"), list) or not batch["entries"]
            or any(not isinstance(entry, dict) or not entry.get("id") or not entry.get("tip")
                   or not entry.get("pullRequest") for entry in batch["entries"])):
        raise ValueError(f"incomplete or invalid hosted batch journal {path}")
    return batch


def save(place, batch):
    path = journal_path(place)
    staged = path.with_suffix(f".{os.getpid()}.tmp")
    staged.write_text(json.dumps(batch, indent=2) + "\n")
    os.replace(staged, path)


def marker(batch):
    return f"Queuekeeper batch {batch['id']}\n\nCandidate {batch['head']} based on {batch['base']}"


def same_request(batch, github, request):
    head, base = request.get("head"), request.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict): return False
    if not isinstance(head.get("repo"), dict) or not isinstance(base.get("repo"), dict): return False
    return (request.get("body") == marker(batch) and head.get("ref") == batch["branch"]
            and head.get("sha") == batch["head"] and base.get("ref") == "main"
            and str(head["repo"].get("full_name") or "").lower() == github.repository
            and str(base["repo"].get("full_name") or "").lower() == github.repository)


def remote_head(round, batch):
    from .merge_queue import Hold, CLEARS
    ref = "refs/heads/" + batch["branch"]
    status, out, error = pull_requests.git(round.checkout, "ls-remote", "origin", ref)
    if status: raise Hold(CLEARS, f"could not read the hosted batch ref: {error}")
    rows = out.splitlines()
    if not rows: return None
    if len(rows) != 1 or not rows[0].endswith("\t" + ref):
        raise Hold(CLEARS, f"unexpected hosted batch ref response: {out}")
    return rows[0].split("\t", 1)[0]


def find(round, github, batch):
    """Reconcile a lost create reply using the immutable batch identity before creating another PR."""
    from .merge_queue import Hold, OWNER
    if batch.get("number"):
        request = github.request(batch["number"])
    else:
        found = github.find_batch(batch["branch"])
        if not found: return None
        if len(found) != 1:
            raise Hold(OWNER, f"multiple GitHub pull requests match hosted batch {batch['id']}")
        number = found[0].get("number")
        if type(number) is not int:
            raise Hold(OWNER, f"GitHub listing has no pull request number for hosted batch {batch['id']}")
        request = github.request(number)
    if not same_request(batch, github, request) or type(request.get("number")) is not int:
        raise Hold(OWNER, f"GitHub pull request for hosted batch {batch['id']} has an unexpected identity or head")
    if not batch.get("number"):
        batch["number"] = request["number"]
        save(round, batch)
    return request


def publish(round, github, batch):
    from .merge_queue import Hold, OWNER, CLEARS
    ref = "refs/heads/" + batch["branch"]
    request = find(round, github, batch)
    if request: return request
    actual = remote_head(round, batch)
    if actual is not None and actual != batch["head"]:
        raise Hold(OWNER, f"hosted batch branch {batch['branch']} was externally changed")
    if actual is None:
        status, _, err = pull_requests.git(round.checkout, "push", "--no-verify", f"--force-with-lease={ref}:",
                                           "origin", f"{batch['head']}:{ref}")
        if status: raise Hold(CLEARS, f"hosted batch branch publication is unverified: {err}")
    batch["creating"] = True
    save(round, batch)
    request = github.create_batch(batch)
    if not same_request(batch, github, request) or type(request.get("number")) is not int:
        raise Hold(OWNER, f"GitHub created an unexpected pull request for hosted batch {batch['id']}")
    batch["number"] = request["number"]
    save(round, batch)
    return request


def withdraw(round, operations, github, batch, request):
    """Retire the exact batch PR and branch, and keep the journal. An external edit or an unexpected merge holds the
    queue. Doing it again changes nothing."""
    from .merge_queue import Hold, OWNER, CLEARS
    if not request and batch.get("creating"):
        raise Hold(CLEARS, f"creation of hosted batch {batch['id']} is unverified; wait for GitHub's pull request listing")
    if request and request.get("state") == "open":
        request = github.close(request["number"])
        if not same_request(batch, github, request) or request.get("state") != "closed" or request.get("merged") is not False:
            raise Hold(OWNER, f"could not prove hosted batch {batch['id']} closed unmerged")
    if request and request.get("merged") is True and not batch.get("settled"):
        raise Hold(OWNER, f"hosted batch {batch['id']} merged before cleanup; reconcile it")
    actual = remote_head(round, batch)
    if actual is not None:
        if actual != batch["head"]:
            raise Hold(OWNER, f"hosted batch branch {batch['branch']} was externally changed; inspect it")
        ref = "refs/heads/" + batch["branch"]
        status, _, err = pull_requests.git(round.checkout, "push", "--no-verify",
                                           f"--force-with-lease={ref}:{actual}", "origin", f":{ref}")
        if status: raise Hold(CLEARS, f"hosted batch branch cleanup is unverified: {err}")
    if not batch.get("settled") and (batch.get("candidateChecks") or {}).get("verdict") != "failed":
        operations.forget_evidence(batch["entries"])


def cleanup(round, operations, github, batch, request):
    """Retire the batch: its PR and branch, then its journal."""
    withdraw(round, operations, github, batch, request)
    journal_path(round).unlink()


def reject(round, operations, github, batch, request, entries):
    """The Rejected outcome of a batch whose journal records its failure (rejected). The journal stands until the
    queue has settled the entries, so that a worker that dies before then, or a retirement that must be tried again,
    leaves the failure for the next round instead of a new batch to check (vocaro/queuekeeper#594)."""
    withdraw(round, operations, github, batch, request)
    failure = batch["rejected"]
    return Rejected(entries, Path(failure["log"]), failure.get("why"), bool(batch.get("alone")))


def discard(round):
    """After the queue has settled or split a Rejected's entries: drop the journal of the failed batch. A worker that
    dies before this finds a lone entry already settled, or splits the same entries again."""
    journal_path(round).unlink()


def verified_merge(round, operations, github, batch, request):
    """The Merged outcome of a merged batch, or a Hold when the merge cannot be proved the authorized one. It writes
    nothing."""
    from .merge_queue import Hold, OWNER, CLEARS, MAIN, git, text, fetch_main, LANDED, WAITING
    evidence = batch.get("candidateChecks") or {}
    if (not batch.get("merging") or evidence.get("verdict") != "passed" or evidence.get("revision") != batch["head"]
            or (batch["mode"] == "combined" and not batch.get("localPassed"))):
        raise Hold(OWNER, f"hosted batch {batch['id']} merged without a recorded Queuekeeper authorization")
    merge = request.get("merge_commit_sha")
    if not merge or not fetch_main(round.main_checkout, operations.say):
        raise Hold(CLEARS, f"hosted batch {batch['id']} merge is not yet verifiable on origin/main")
    if git(round.checkout, "merge-base", "--is-ancestor", merge, MAIN).returncode:
        raise Hold(CLEARS, f"GitHub's merge {merge} is not yet reachable from origin/main")
    parents = text(round.checkout, "rev-list", "--parents", "-n", "1", merge).split()
    if parents != [merge, batch["base"], batch["head"]] or text(round.checkout, "rev-parse", f"{merge}^{{tree}}") != text(
            round.checkout, "rev-parse", f"{batch['head']}^{{tree}}"):
        raise Hold(OWNER, f"GitHub's merge {merge} differs from the authorized hosted candidate {batch['head']}")
    remaining = []
    for entry in batch["entries"]:
        original = github.request(entry["pullRequest"]["number"])
        if original.get("merged") is not True or (original.get("head") or {}).get("sha") != entry["tip"]:
            raise Hold(CLEARS, f"original pull request {entry['pullRequest']['number']} has no verified merged head")
        current = operations.entry(entry["id"])
        original_evidence = (current or {}).get("originalChecks") or {}
        if original_evidence.get("verdict") != "passed" or original_evidence.get("revision") != entry["tip"]:
            raise Hold(OWNER, f"hosted batch {batch['id']} lacks the original check evidence for {entry['id']}")
        if current and current["state"] in WAITING:
            remaining.append(current)
        elif not current or current["state"] != LANDED:
            raise Hold(OWNER, f"hosted batch {batch['id']} merged but entry {entry['id']} changed before settlement")
    return Merged(remaining, batch["base"], batch["head"], merge, batch.get("candidateChecks"), batch.get("number"),
                  batch.get("gate"), batch.get("gateExecution"), github, batch, request)


def retire(round, operations, merged):
    """After the queue has settled merged.remaining: journal the batch settled, then retire its branch and journal.
    A worker that dies before this finds the merge again, with the entries already landed."""
    merged.batch["settled"] = True
    save(round, merged.batch)
    cleanup(round, operations, merged.github, merged.batch, merged.request)


def original_lapse(github, entry, label):
    """Why entry's original pull request may no longer land, by its identity in the explicit origin repository and
    the current label policy, or None."""
    from .merge_queue import Hold, CLEARS
    number = entry["pullRequest"]["number"]
    original = github.request(number)
    base, head = original.get("base") or {}, original.get("head") or {}
    labels = original.get("labels")
    if (original.get("state") not in ("open", "closed") or type(original.get("draft")) is not bool
            or not head.get("sha") or not base.get("ref") or not isinstance(labels, list)):
        raise Hold(CLEARS, f"GitHub returned incomplete eligibility for original pull request {number}")
    reason = None
    if original["state"] != "open": reason = f"is {original['state']}"
    elif original["draft"]: reason = "became a draft"
    elif base["ref"] != "main" or (base.get("repo") or {}).get("full_name", "").lower() != github.repository:
        reason = "changed integration branch or repository"
    elif head["sha"] != entry["tip"]: reason = f"changed head to {head['sha']}"
    elif label not in {item.get("name") for item in labels if isinstance(item, dict)}:
        reason = f"no longer carries the {label} label"
    elif entry["pullRequest"].get("label") != label: reason = f"was queued under a different label than {label}"
    if reason: return f"original pull request {number} {reason}"
    approved, why = github.approval(number, original, label)
    if approved is None: raise Hold(CLEARS, why)
    return None if approved else why


def checks_log(round, batch):
    return round.logs / f"hosted-{batch['id']}.log"


def record_evidence(round, operations, batch, result):
    batch["candidateChecks"] = result.record()
    save(round, batch)
    tell_evidence(round, operations, batch)


def tell_evidence(round, operations, batch):
    """Put the journaled candidateChecks in the batch's log and on its entries."""
    checks, log = batch["candidateChecks"], checks_log(round, batch)
    with log.open("a") as stream:
        stream.write(json.dumps({"at": time.time(), **checks}) + "\n")
    operations.record_evidence(batch["entries"], checks, batch.get("number"), log,
                               {"passed": 0, "failed": 1, "waiting": 75}[checks["verdict"]])


def run_round(round, operations):
    """One hosted round, as far as the journaled batch, or a new one from round.selected, can go: the outcome the
    merge queue acts on."""
    from .merge_queue import Hold, OWNER, CLEARS, MAIN, WAITING, git, text, fetch_main
    selected, base, config = round.selected, round.base, round.config
    required = configuration.required_checks(config, "candidateChecks")
    mode = configuration.validation_mode(config)
    operations.prepare()
    github = GitHub(round.root)
    batch = read(round)
    request = find(round, github, batch) if batch else None
    if batch and request and request.get("merged") is True:
        return verified_merge(round, operations, github, batch, request)
    if batch:
        entries = [operations.entry(entry["id"]) for entry in batch["entries"]]
        changed = (base != batch["base"] or mode != batch["mode"] or not required
                   or any(not entry or entry["state"] not in WAITING for entry in entries))
        lapsed = not changed and (operations.withdraw_lapsed(github, entries)
                                  or operations.original_checks_failed(entries))
        rejected = batch.get("rejected")  # its pull request may be closed already (reject)
        if changed or lapsed or (request and request.get("state") != "open" and not rejected):
            cleanup(round, operations, github, batch, request)
            return Requeue([entry for entry in entries if entry])
        if rejected:
            # The worker that journaled the failure may have died before the entries had its evidence.
            if rejected["log"] == str(checks_log(round, batch)): tell_evidence(round, operations, batch)
            return reject(round, operations, github, batch, request, entries)
    else:
        if not selected: return Idle()
        if mode == "local": return Idle()
        if any(not entry.get("pullRequest") or entry.get("noGate") for entry in selected):
            raise Hold(OWNER, "hosted validation requires pull request entries and cannot be bypassed with --no-gate")
        if operations.withdraw_lapsed(github, selected) or operations.original_checks_failed(selected):
            return Requeue(selected)
        github.protection(required)
        for entry in selected:
            if git(round.checkout, "merge-base", "--is-ancestor", entry["tip"], base).returncode == 0:
                raise Hold(CLEARS, f"original pull request {entry['pullRequest']['number']} is already reachable from "
                                   "main but GitHub does not yet report it merged")
        candidate = operations.integrate(selected, base)
        entries = candidate.entries
        if not entries: return Continued()
        identity = uuid.uuid4().hex
        batch = {"id": identity, "base": base, "head": candidate.head, "branch": PREFIX + identity,
                 "entries": entries, "mode": mode, "alone": candidate.alone}
        save(round, batch)
        operations.forget_evidence(entries)
    head = batch["head"]
    isolated = operations.stage(entries, head, bool(batch.get("alone")))
    if mode == "hosted" and isolated:
        raise Hold(OWNER, "hosted-only validation cannot satisfy the candidate's required local isolation lanes; use combined")
    if mode == "combined" and batch.get("localPassed"):
        if not operations.reuse_local_pass(head, batch.get("gateExecution") or {}):
            batch.pop("localPassed")
            save(round, batch)
    operations.begin(entries, head, base)
    if mode == "combined" and not batch.get("localPassed"):
        local = operations.gate(head)
        if local.outcome == "withdrawn":
            cleanup(round, operations, github, batch, request)
            return Requeue(entries)
        if local.outcome == "no verdict":
            raise Hold(CLEARS, f"combined local pre-push hook gave no verdict. See {local.log}" if local.hook
                       else f"combined local validation gave no verdict; see {local.log}")
        if local.outcome == "failed":
            batch["rejected"] = {"log": str(local.log)}
            save(round, batch)
            return reject(round, operations, github, batch, request, entries)
        if local.outcome != "passed":
            raise Hold(CLEARS, "combined local gate did not verify the exact hosted candidate and required isolation")
        batch.update(localPassed=True, gate=local.measured, gateExecution=local.executions)
        save(round, batch)
        # The gate can take long enough for an approval to lapse, and publishing starts the project's hosted CI.
        if operations.withdraw_lapsed(github, entries):
            cleanup(round, operations, github, batch, request)
            return Requeue(entries)
    request = publish(round, github, batch)
    operations.waiting(f"hosted checks on batch pull request #{batch['number']} at {head[:12]}")
    if request.get("merged") is True:
        return verified_merge(round, operations, github, batch, request)
    if request.get("state") != "open" or remote_head(round, batch) != head:
        raise Hold(OWNER, f"hosted batch {batch['id']} is no longer an open, unchanged candidate")
    result = hosted_validation.validate(round.root, head, required)
    if result.verdict == "failed":
        details = ", ".join(f"{check.required.name}: {check.reason}" for check in result.checks
                            if check.verdict == "failed")
        # In the same write as the checks (record_evidence), so that no failure is journaled without it.
        batch["rejected"] = {"log": str(checks_log(round, batch)), "why": f"hosted batch checks failed: {details}"}
    record_evidence(round, operations, batch, result)
    if result.verdict == "waiting":
        details = ", ".join(f"{check.required.name}: {check.reason}" for check in result.checks if check.verdict != "passed")
        raise Hold(CLEARS, f"waiting for hosted batch PR #{batch['number']} at {head[:12]}: {details}")
    if result.verdict == "failed": return reject(round, operations, github, batch, request, entries)

    def left():
        return any(not (current := operations.entry(entry["id"])) or current["state"] not in WAITING
                   for entry in entries)

    def retired():
        cleanup(round, operations, github, batch, request)
        return Requeue(entries)
    if not fetch_main(round.main_checkout, operations.say) or text(round.main_checkout, "rev-parse", MAIN) != base:
        return retired()
    if operations.withdraw_lapsed(github, entries): return retired()
    if left(): return retired()
    github.protection(required)
    request = find(round, github, batch)
    if not request or request.get("state") != "open" or remote_head(round, batch) != head:
        raise Hold(OWNER, f"hosted batch {batch['id']} changed before merge")
    # Re-read the exact check evidence after all preconditions, so a rerun that began during the checks is seen.
    result = hosted_validation.validate(round.root, head, required)
    record_evidence(round, operations, batch, result)
    if result.verdict != "passed":
        raise Hold(CLEARS, f"hosted batch {batch['id']} no longer has a passing check verdict")
    if (not fetch_main(round.main_checkout, operations.say) or text(round.main_checkout, "rev-parse", MAIN) != base
            or operations.withdraw_lapsed(github, entries)
            or operations.original_checks_failed(entries)
            or left()):
        return retired()
    batch["merging"] = True
    save(round, batch)
    github.merge(batch["number"], head)
    request = find(round, github, batch)
    if not request or request.get("merged") is not True:
        raise Hold(CLEARS, f"GitHub has not verified merge of hosted batch {batch['id']}")
    return verified_merge(round, operations, github, batch, request)
