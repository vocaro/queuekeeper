"""GitHub-hosted validation evidence for the pull-request queue (vocaro/queuekeeper#416)."""
from dataclasses import dataclass
import json
import re

from . import pull_requests


@dataclass(frozen=True)
class RequiredCheck:
    name: str
    app_id: int

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("a required check needs a nonempty name")
        if type(self.app_id) is not int or self.app_id <= 0:
            raise ValueError("a required check needs a positive GitHub App ID")


@dataclass(frozen=True)
class CheckEvidence:
    required: RequiredCheck
    verdict: str
    reason: str
    run_id: int | None = None
    url: str | None = None


@dataclass(frozen=True)
class Validation:
    revision: str
    checks: tuple[CheckEvidence, ...]

    @property
    def verdict(self):
        if any(check.verdict == "failed" for check in self.checks):
            return "failed"
        if not self.checks or any(check.verdict == "waiting" for check in self.checks):
            return "waiting"
        return "passed"

    def record(self):
        return {"revision": self.revision, "verdict": self.verdict, "checks": [
            {"name": check.required.name, "appId": check.required.app_id, "verdict": check.verdict,
             "reason": check.reason, "runId": check.run_id, "url": check.url} for check in self.checks
        ]}


def check_runs(root, revision):
    """Read all check runs on a full commit SHA, preserving reruns and GitHub App identities.

    An incomplete or unavailable response cannot establish validation. GitHub's listing is paginated;
    the total count also detects an incomplete listing (for example, changes during pagination).
    """
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("hosted validation requires a full commit SHA")
    from .merge_queue import github_repository
    status, origin, err = pull_requests.git(root, "remote", "get-url", "origin")
    repository = github_repository(origin) if not status else None
    if not repository:
        raise ValueError(f"GitHub check validation requires a GitHub origin: {err or 'unknown repository'}")
    status, out, err = pull_requests.run([
        "gh", "api", "--hostname", "github.com", "--paginate", "--slurp",
        f"repos/{repository}/commits/{revision}/check-runs?filter=all&per_page=100",
    ], root)
    if status:
        raise ValueError(f"GitHub could not list check runs on {revision[:12]}: {err or out or status}")
    try:
        pages = json.loads(out)
        if not isinstance(pages, list) or not pages:
            raise ValueError("missing check-run pages")
        runs = []
        for page in pages:
            if not isinstance(page, dict) or not isinstance(page.get("check_runs"), list):
                raise ValueError("missing check-run list")
            runs.extend(page["check_runs"])
        for run in runs:
            if (not isinstance(run, dict) or type(run.get("id")) is not int or not run.get("name")
                    or run.get("head_sha") != revision or not run.get("status") or "app" not in run):
                raise ValueError("incomplete check-run record or wrong revision")
            app = run["app"]
            if app is not None and (not isinstance(app, dict) or type(app.get("id")) is not int):
                raise ValueError("incomplete check-run provider")
        if len({run["id"] for run in runs}) != len(runs) or any(
                page.get("total_count") != len(runs) for page in pages):
            raise ValueError("check-run listing changed or is incomplete")
    except (TypeError, ValueError) as error:
        raise ValueError(f"GitHub gave no complete check-run listing on {revision[:12]}: {error}") from error
    return runs


def evaluate(revision, required, runs):
    """Evaluate only the configured check names and provider IDs on the exact revision.

    A newer run supersedes a completed older one. Any matching unfinished run prevents a pass,
    including a rerun whose predecessor succeeded. GitHub conclusions other than explicit success
    and failure give no verdict. In particular a skipped, neutral, cancelled or timed-out check
    never establishes a pass.
    """
    evidence = []
    for check in required:
        matching = [run for run in runs if run.get("name") == check.name
                    and run.get("head_sha") == revision and isinstance(run.get("app"), dict)
                    and run["app"].get("id") == check.app_id]
        if not matching:
            evidence.append(CheckEvidence(check, "waiting", "required check is missing on this revision"))
            continue
        latest = max(matching, key=lambda run: run["id"])
        unfinished = [run for run in matching if run.get("status") != "completed"]
        if unfinished:
            latest = max(unfinished, key=lambda run: run["id"])
            verdict, reason = "waiting", str(latest.get("status") or "unknown status")
        else:
            conclusion = latest.get("conclusion")
            verdict = {"success": "passed", "failure": "failed"}.get(str(conclusion), "waiting")
            reason = str(conclusion or "missing conclusion")
        evidence.append(CheckEvidence(check, verdict, reason, latest["id"], latest.get("html_url")))
    return Validation(revision, tuple(evidence))


def validate(root, revision, required):
    """Obtain a fresh verdict, keeping a reason and available run evidence for every required check."""
    required = tuple(required)
    try:
        runs = check_runs(root, revision)
    except ValueError as error:
        return Validation(revision, tuple(CheckEvidence(check, "waiting", str(error)) for check in required))
    return evaluate(revision, required, runs)
