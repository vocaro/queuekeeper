"""GitHub batch pull requests, with publication and settlement bound to a durable candidate."""
import json
import os
import re
import time
import uuid

from . import config as configuration, hosted_validation, isolation, pull_requests

JOURNAL = "hosted-batch.json"
PREFIX = "queuekeeper/batch/"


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


def journal_path(queue):
    return queue.directory / JOURNAL


def active(queue):
    return journal_path(queue).exists()


def read(queue):
    path = journal_path(queue)
    if not path.exists(): return None
    batch = json.loads(path.read_text())
    if (not isinstance(batch, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(batch.get("id")))
            or batch.get("branch") != PREFIX + batch["id"]
            or any(not re.fullmatch(r"[0-9a-f]{40}", str(batch.get(key))) for key in ("base", "head"))
            or batch.get("mode") not in ("hosted", "combined")
            or not isinstance(batch.get("entries"), list) or not batch["entries"]
            or any(not isinstance(entry, dict) or not entry.get("id") or not entry.get("tip")
                   or not entry.get("pullRequest") for entry in batch["entries"])):
        raise ValueError(f"incomplete or invalid hosted batch journal {path}")
    return batch


def save(queue, batch):
    path = journal_path(queue)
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


def remote_head(worker, batch):
    from .merge_queue import Hold, CLEARS
    ref = "refs/heads/" + batch["branch"]
    status, out, error = pull_requests.git(worker.checkout, "ls-remote", "origin", ref)
    if status: raise Hold(CLEARS, f"could not read the hosted batch ref: {error}")
    rows = out.splitlines()
    if not rows: return None
    if len(rows) != 1 or not rows[0].endswith("\t" + ref):
        raise Hold(CLEARS, f"unexpected hosted batch ref response: {out}")
    return rows[0].split("\t", 1)[0]


def find(worker, github, batch):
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
        save(worker.queue, batch)
    return request


def publish(worker, github, batch):
    from .merge_queue import Hold, OWNER, CLEARS
    ref = "refs/heads/" + batch["branch"]
    request = find(worker, github, batch)
    if request: return request
    actual = remote_head(worker, batch)
    if actual is not None and actual != batch["head"]:
        raise Hold(OWNER, f"hosted batch branch {batch['branch']} was externally changed")
    if actual is None:
        status, _, err = pull_requests.git(worker.checkout, "push", "--no-verify", f"--force-with-lease={ref}:",
                                           "origin", f"{batch['head']}:{ref}")
        if status: raise Hold(CLEARS, f"hosted batch branch publication is unverified: {err}")
    batch["creating"] = True
    save(worker.queue, batch)
    request = github.create_batch(batch)
    if not same_request(batch, github, request) or type(request.get("number")) is not int:
        raise Hold(OWNER, f"GitHub created an unexpected pull request for hosted batch {batch['id']}")
    batch["number"] = request["number"]
    save(worker.queue, batch)
    return request


def cleanup(worker, github, batch, request):
    """Retire the exact batch PR and branch. An external edit or an unexpected merge holds the queue."""
    from .merge_queue import Hold, OWNER, CLEARS
    if not request and batch.get("creating"):
        raise Hold(CLEARS, f"creation of hosted batch {batch['id']} is unverified; wait for GitHub's pull request listing")
    if request and request.get("state") == "open":
        request = github.close(request["number"])
        if not same_request(batch, github, request) or request.get("state") != "closed" or request.get("merged") is not False:
            raise Hold(OWNER, f"could not prove hosted batch {batch['id']} closed unmerged")
    if request and request.get("merged") is True and not batch.get("settled"):
        raise Hold(OWNER, f"hosted batch {batch['id']} merged before cleanup; reconcile it")
    actual = remote_head(worker, batch)
    if actual is not None:
        if actual != batch["head"]:
            raise Hold(OWNER, f"hosted batch branch {batch['branch']} was externally changed; inspect it")
        ref = "refs/heads/" + batch["branch"]
        status, _, err = pull_requests.git(worker.checkout, "push", "--no-verify",
                                           f"--force-with-lease={ref}:{actual}", "origin", f":{ref}")
        if status: raise Hold(CLEARS, f"hosted batch branch cleanup is unverified: {err}")
    if not batch.get("settled") and (batch.get("candidateChecks") or {}).get("verdict") != "failed":
        worker.queue.drop_field(batch["entries"], "candidateChecks")
        worker.queue.drop_field(batch["entries"], "batchPullRequest")
    journal_path(worker.queue).unlink()


def verified_merge(worker, github, batch, request):
    from .merge_queue import Hold, OWNER, CLEARS, MAIN, git, text, fetch_main, LANDED, WAITING
    evidence = batch.get("candidateChecks") or {}
    if (not batch.get("merging") or evidence.get("verdict") != "passed" or evidence.get("revision") != batch["head"]
            or (batch["mode"] == "combined" and not batch.get("localPassed"))):
        raise Hold(OWNER, f"hosted batch {batch['id']} merged without a recorded Queuekeeper authorization")
    merge = request.get("merge_commit_sha")
    if not merge or not fetch_main(worker.queue.main_checkout, worker.say):
        raise Hold(CLEARS, f"hosted batch {batch['id']} merge is not yet verifiable on origin/main")
    if git(worker.checkout, "merge-base", "--is-ancestor", merge, MAIN).returncode:
        raise Hold(CLEARS, f"GitHub's merge {merge} is not yet reachable from origin/main")
    parents = text(worker.checkout, "rev-list", "--parents", "-n", "1", merge).split()
    if parents != [merge, batch["base"], batch["head"]] or text(worker.checkout, "rev-parse", f"{merge}^{{tree}}") != text(
            worker.checkout, "rev-parse", f"{batch['head']}^{{tree}}"):
        raise Hold(OWNER, f"GitHub's merge {merge} differs from the authorized hosted candidate {batch['head']}")
    remaining = []
    for entry in batch["entries"]:
        original = github.request(entry["pullRequest"]["number"])
        if original.get("merged") is not True or (original.get("head") or {}).get("sha") != entry["tip"]:
            raise Hold(CLEARS, f"original pull request {entry['pullRequest']['number']} has no verified merged head")
        current = worker.queue.read(entry["id"])
        original_evidence = (current or {}).get("originalChecks") or {}
        if original_evidence.get("verdict") != "passed" or original_evidence.get("revision") != entry["tip"]:
            raise Hold(OWNER, f"hosted batch {batch['id']} lacks the original check evidence for {entry['id']}")
        if current and current["state"] in WAITING:
            remaining.append(current)
        elif not current or current["state"] != LANDED:
            raise Hold(OWNER, f"hosted batch {batch['id']} merged but entry {entry['id']} changed before settlement")
    if remaining:
        worker.reset(batch["head"])
        for entry in remaining:
            worker.queue.record(entry, candidateChecks=batch["candidateChecks"], batchPullRequest=batch["number"])
        worker.settle_pushed(remaining, batch["base"], merge, batch["base"], None, {}, None,
                             batch.get("gate"), executions=batch.get("gateExecution"))
        worker.passed(len(remaining))
    batch["settled"] = True
    save(worker.queue, batch)
    cleanup(worker, github, batch, request)


def originals_lapsed(worker, github, entries, config):
    """Recheck original PR identity against the explicit origin repository, including current label policy."""
    from .merge_queue import Hold, CLEARS, REMOVED
    label = configuration.queue_label(config)
    lapsed = False
    for entry in entries:
        original = github.request(entry["pullRequest"]["number"])
        base, head = original.get("base") or {}, original.get("head") or {}
        labels = original.get("labels")
        if (original.get("state") not in ("open", "closed") or type(original.get("draft")) is not bool
                or not head.get("sha") or not base.get("ref") or not isinstance(labels, list)):
            raise Hold(CLEARS, f"GitHub returned incomplete eligibility for original pull request {entry['pullRequest']['number']}")
        number = entry["pullRequest"]["number"]
        reason = None
        if original["state"] != "open": reason = f"is {original['state']}"
        elif original["draft"]: reason = "became a draft"
        elif base["ref"] != "main" or (base.get("repo") or {}).get("full_name", "").lower() != github.repository:
            reason = "changed integration branch or repository"
        elif head["sha"] != entry["tip"]: reason = f"changed head to {head['sha']}"
        elif label not in {item.get("name") for item in labels if isinstance(item, dict)}:
            reason = f"no longer carries the {label} label"
        elif entry["pullRequest"].get("label") != label: reason = f"was queued under a different label than {label}"
        if reason:
            worker.queue.settle(entry, REMOVED, removedWhy=f"original pull request {number} {reason}")
            lapsed = True
    return lapsed


def record_evidence(worker, batch, result):
    batch["candidateChecks"] = result.record()
    save(worker.queue, batch)
    log = worker.queue.logs / f"hosted-{batch['id']}.log"
    with log.open("a") as stream:
        stream.write(json.dumps({"at": time.time(), **result.record()}) + "\n")
    for entry in batch["entries"]:
        current = worker.queue.read(entry["id"]) or {}
        logs = [item for item in current.get("logs", []) if item.get("path") != str(log)]
        logs.append({"lane": "hosted", "path": str(log),
                     "status": {"passed": 0, "failed": 1, "waiting": 75}[result.verdict]})
        worker.queue.record(entry, candidateChecks=batch["candidateChecks"], batchPullRequest=batch.get("number"), logs=logs)


def run_round(worker, selected, base, config):
    from .merge_queue import (Hold, OWNER, CLEARS, MAIN, QUEUED, TESTING, WAITING,
                              NO_VERDICT, WITHDRAWN, git, text, lanes_of, quick_lanes, fetch_main,
                              check_landing, isolation_data)
    queue = worker.queue
    required = configuration.required_checks(config, "candidateChecks")
    mode = configuration.validation_mode(config)
    worker.prepare()
    github = GitHub(queue.root)
    batch = read(queue)
    request = find(worker, github, batch) if batch else None
    if batch and request and request.get("merged") is True:
        verified_merge(worker, github, batch, request)
        return True
    if batch:
        entries = [queue.read(entry["id"]) for entry in batch["entries"]]
        changed = (base != batch["base"] or mode != batch["mode"] or not required
                   or any(not entry or entry["state"] not in WAITING for entry in entries))
        lapsed = not changed and (originals_lapsed(worker, github, entries, config)
                                  or worker.original_checks_failed(entries, config))
        if changed or lapsed or (request and request.get("state") != "open"):
            cleanup(worker, github, batch, request)
            queue.mark([entry for entry in entries if entry], QUEUED)
            return True
    else:
        if not selected: return False
        if mode == "local": return False
        if any(not entry.get("pullRequest") or entry.get("noGate") for entry in selected):
            raise Hold(OWNER, "hosted validation requires pull request entries and cannot be bypassed with --no-gate")
        if originals_lapsed(worker, github, selected, config) or worker.original_checks_failed(selected, config):
            queue.mark(selected, QUEUED)
            return True
        github.protection(required)
        for entry in selected:
            if git(worker.checkout, "merge-base", "--is-ancestor", entry["tip"], base).returncode == 0:
                raise Hold(CLEARS, f"original pull request {entry['pullRequest']['number']} is already reachable from "
                                   "main but GitHub does not yet report it merged")
        entries = worker.integrate(selected, base, exact_pull_requests=True)
        if not entries: return True
        identity = uuid.uuid4().hex
        batch = {"id": identity, "base": base, "head": worker.head(), "branch": PREFIX + identity,
                 "entries": entries, "mode": mode, "alone": worker.alone}
        save(queue, batch)
        queue.drop_field(entries, "candidateChecks")
        queue.drop_field(entries, "batchPullRequest")
    head = batch["head"]
    worker.reset(head)
    worker.alone = bool(batch.get("alone"))
    worker.required_isolation = worker.entry_isolation(entries)
    selected = check_landing(queue.main_checkout, config, isolation_data(worker.checkout, head),
                             lambda: worker.changed(base, head))
    for lane, requirement in selected.items():
        worker.required_isolation[lane] = isolation.resolve(lane, worker.required_isolation.get(lane), requirement)
    if worker.required_isolation: worker.start_project = None
    if mode == "hosted" and worker.required_isolation:
        raise Hold(OWNER, "hosted-only validation cannot satisfy the candidate's required local isolation lanes; use combined")
    if mode == "combined" and batch.get("localPassed"):
        worker.gate_executions = batch.get("gateExecution") or {}
        if any(not worker.isolated_pass(lane, requirement, head)
               for lane, requirement in worker.required_isolation.items()):
            batch.pop("localPassed")
            save(queue, batch)
    worker.gating = tuple(entry["id"] for entry in entries)
    queue.mark(entries, TESTING)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}"
    worker.begun(name, head, base, entries)
    if mode == "combined" and not batch.get("localPassed"):
        worker.load_project()
        worker.toolkit()
        worker.pin()
        worker.reset(head)
        result, log = worker.gate(lanes_of(config), name, quick=quick_lanes(config, code=True))
        if result == WITHDRAWN:
            cleanup(worker, github, batch, request)
            queue.mark(entries, QUEUED)
            return True
        if result in NO_VERDICT:
            raise Hold(CLEARS, f"combined local validation gave no verdict; see {log}")
        if result:
            cleanup(worker, github, batch, request)
            worker.failed(entries, log)
            return True
        if not config.get("queue", {}).get("hookCoveredBy"):
            status, log = worker.pre_push(head)
            if status in NO_VERDICT:
                raise Hold(CLEARS, f"combined local pre-push hook gave no verdict. See {log}")
            if status:
                cleanup(worker, github, batch, request)
                worker.failed(entries, log)
                return True
        if worker.head() != head or any(not worker.isolated_pass(lane, requirement, head)
                                       for lane, requirement in worker.required_isolation.items()):
            raise Hold(CLEARS, "combined local gate did not verify the exact hosted candidate and required isolation")
        batch.update(localPassed=True, gate=worker.measured, gateExecution=worker.gate_executions)
        save(queue, batch)
    request = publish(worker, github, batch)
    queue.note(lambda state: state.update(waiting=f"hosted checks on batch pull request #{batch['number']} at {head[:12]}",
                                          waitingSince=time.time()))
    if request.get("merged") is True:
        verified_merge(worker, github, batch, request)
        return True
    if request.get("state") != "open" or remote_head(worker, batch) != head:
        raise Hold(OWNER, f"hosted batch {batch['id']} is no longer an open, unchanged candidate")
    result = hosted_validation.validate(queue.root, head, required)
    record_evidence(worker, batch, result)
    if result.verdict == "waiting":
        details = ", ".join(f"{check.required.name}: {check.reason}" for check in result.checks if check.verdict != "passed")
        raise Hold(CLEARS, f"waiting for hosted batch PR #{batch['number']} at {head[:12]}: {details}")
    if result.verdict == "failed":
        log = queue.logs / f"hosted-{batch['id']}.log"
        cleanup(worker, github, batch, request)
        if len(entries) == 1:
            from .merge_queue import FAILED
            details = ", ".join(f"{check.required.name}: {check.reason}" for check in result.checks
                                if check.verdict == "failed")
            queue.settle(entries[0], FAILED, why=f"hosted batch checks failed: {details}", log=str(log))
            if not worker.alone: worker.limit, worker.suspects = None, 0
        else:
            worker.failed(entries, log)
        return True
    if not fetch_main(queue.main_checkout, worker.say) or text(queue.main_checkout, "rev-parse", MAIN) != base:
        cleanup(worker, github, batch, request)
        queue.mark(entries, QUEUED)
        return True
    if originals_lapsed(worker, github, entries, config):
        cleanup(worker, github, batch, request)
        queue.mark(entries, QUEUED)
        return True
    if any(not (current := queue.read(entry["id"])) or current["state"] not in WAITING for entry in entries):
        cleanup(worker, github, batch, request)
        queue.mark(entries, QUEUED)
        return True
    github.protection(required)
    request = find(worker, github, batch)
    if not request or request.get("state") != "open" or remote_head(worker, batch) != head:
        raise Hold(OWNER, f"hosted batch {batch['id']} changed before merge")
    # Re-read the exact check evidence after all preconditions, so a rerun that began during the checks is seen.
    result = hosted_validation.validate(queue.root, head, required)
    record_evidence(worker, batch, result)
    if result.verdict != "passed":
        raise Hold(CLEARS, f"hosted batch {batch['id']} no longer has a passing check verdict")
    if (not fetch_main(queue.main_checkout, worker.say) or text(queue.main_checkout, "rev-parse", MAIN) != base
            or originals_lapsed(worker, github, entries, config)
            or worker.original_checks_failed(entries, config)
            or any(not (current := queue.read(entry["id"])) or current["state"] not in WAITING for entry in entries)):
        cleanup(worker, github, batch, request)
        queue.mark(entries, QUEUED)
        return True
    batch["merging"] = True
    save(queue, batch)
    github.merge(batch["number"], head)
    request = find(worker, github, batch)
    if not request or request.get("merged") is not True:
        raise Hold(CLEARS, f"GitHub has not verified merge of hosted batch {batch['id']}")
    verified_merge(worker, github, batch, request)
    return True
