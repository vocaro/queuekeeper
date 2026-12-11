"""Stage and passively observe a real login recovery test. Installs nothing and reboots nothing.

Run prepare through qk admit. The printed manifest names the three staged LaunchAgents for the owner to install.
Keep DIRECTORY: its repositories, receipts and snapshots are evidence, not disposable caches.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time


def command(*words, cwd=None, check=True):
    return subprocess.run(words, cwd=cwd, check=check, capture_output=True, text=True, timeout=120)


def boot():
    return command("/usr/sbin/sysctl", "-n", "kern.boottime").stdout.strip()


def write_json(path, value):
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(value, indent=2) + "\n")
    partial.replace(path)


def prepare(args):
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    toolkit = directory / "toolkit"
    toolkit.mkdir()
    # Freeze a landed revision in a test-only Git repository: no worker refresh writes in a production checkout.
    revision = command("git", "rev-parse", "HEAD", cwd=args.toolkit).stdout.strip()
    archive = directory / "toolkit.tar"
    command("git", "archive", "--format=tar", "--output", str(archive), revision, cwd=args.toolkit)
    command("/usr/bin/tar", "-xf", str(archive), "-C", str(toolkit))
    os.environ.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
                       "GIT_AUTHOR_NAME": "Queuekeeper login fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                       "GIT_COMMITTER_NAME": "Queuekeeper login fixture",
                       "GIT_COMMITTER_EMAIL": "fixture@example.invalid", "QUEUEKEEPER_ROOT": str(toolkit)})
    for name in ("QUEUEKEEPER_RESOURCE_TOKEN", "QUEUEKEEPER_DEVICE_OWNER"):
        # The login worker must take its own real admission, rather than inherit prepare's ending admission.
        os.environ.pop(name, None)
    command("git", "init", "-q", "-b", "main", str(toolkit))
    command("git", "add", ".", cwd=toolkit)
    command("git", "commit", "-qm", f"Login fixture toolkit from {revision}", cwd=toolkit)
    command("git", "clone", "-q", "--bare", str(toolkit), str(directory / "toolkit-origin.git"))
    command("git", "remote", "add", "origin", str(directory / "toolkit-origin.git"), cwd=toolkit)
    command("git", "fetch", "-q", "origin", cwd=toolkit)
    sys.path.insert(0, str(toolkit / "src/python"))
    from queuekeeper import merge_queue as mq

    copied_script = directory / "observe.py"
    shutil.copy2(__file__, copied_script)
    agents = directory / "agents"
    agents.mkdir()
    cases = {}
    for name in ("mixed", "held"):
        repo, origin = directory / name, directory / f"{name}-origin.git"
        command("git", "init", "-q", "--bare", "-b", "main", str(origin))
        command("git", "clone", "-q", str(origin), str(repo))
        gate_log = directory / f"{name}-gates.jsonl"
        # A host-local assertion about the login worker's real admission and the exact tree it gates.
        (repo / "gate.py").write_text(
            "import json, os, pathlib, socket, subprocess, time\n"
            "assert os.environ.get('QUEUEKEEPER_RESOURCE_TOKEN'), 'gate was not admitted'\n"
            "assert pathlib.Path('queued.txt').read_text() == 'queued\\n'\n"
            "assert pathlib.Path('interrupted.txt').read_text() == 'testing\\n'\n"
            f"with open({str(gate_log)!r}, 'a') as log:\n"
            "    log.write(json.dumps({'time': time.time(), 'pid': os.getpid(), 'host': socket.gethostname(),\n"
            "        'head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()}) + '\\n')\n")
        (repo / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": f"login-{name}", "integration": "direct-main", "plugins": [],
            "queue": {"followLandings": False},
            "lanes": {"gate": {"command": [sys.executable, "gate.py"], "timeout": 120,
                                "here": "checks this login worker's admission and writes host-local evidence"}}}))
        command("git", "add", ".", cwd=repo)
        command("git", "commit", "-qm", "Login recovery fixture", cwd=repo)
        command("git", "push", "-q", "origin", "HEAD:main", cwd=repo)
        command("git", "remote", "set-head", "origin", "main", cwd=repo)
        queue = mq.Queue(repo)
        identifiers = []
        with queue.worker() as free:
            if not free: raise RuntimeError("a new fixture unexpectedly has a worker")
            for branch, content in (("interrupted", "testing"), ("queued", "queued")):
                command("git", "checkout", "-q", "-B", branch, "origin/main", cwd=repo)
                (repo / f"{branch}.txt").write_text(content + "\n")
                command("git", "add", ".", cwd=repo)
                command("git", "commit", "-qm", f"Fixture {branch}", cwd=repo)
                mq.add(repo, branch)
                identifiers.append(next(e["id"] for e in queue.all() if e["branch"] == branch))
            command("git", "checkout", "-q", "main", cwd=repo)
            queue.mark([queue.read(identifiers[0])], mq.TESTING)
            if name == "held": queue.hold_file.write_text("for a session: login recovery negative control\n")
        agent = queue.launcher_plist(args.app, toolkit_root=toolkit)
        # Keep fixture identity and file-only origins in the worker after this staging process ends.
        agent["EnvironmentVariables"].update({key: os.environ[key] for key in (
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_ALLOW_PROTOCOL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")})
        path = agents / f"{agent['Label']}.plist"
        path.write_bytes(plistlib.dumps(agent))
        cases[name] = {"repo": str(repo), "queue": str(queue.directory), "ids": identifiers, "agent": str(path),
                       "label": agent["Label"], "entries": [queue.read(i) for i in identifiers],
                       "hold": queue.hold_file.read_text() if queue.hold_file.exists() else None}

    observer_label = "com.vocaro.queuekeeper.login-observer." + hashlib.sha256(os.fsencode(directory)).hexdigest()[:16]
    observer = {"Label": observer_label, "RunAtLoad": True,
                "ProgramArguments": [sys.executable, str(copied_script), "observe", str(directory)],
                "StandardOutPath": str(directory / "observer.log"), "StandardErrorPath": str(directory / "observer.log")}
    (agents / f"{observer_label}.plist").write_bytes(plistlib.dumps(observer))
    manifest = {"preparedBoot": boot(), "preparedAt": time.time(), "sourceRevision": revision,
                "uid": os.getuid(), "python": sys.executable, "cases": cases,
                "observerLabel": observer_label}
    write_json(directory / "manifest.json", manifest)
    print(f"Prepared {directory}; no agent was installed and no reboot requested.")
    print("Install the observer first; wait for guard-ready.json before loading the two queue agents:")
    ordered = [agents / f"{observer_label}.plist", *(Path(case["agent"]) for case in cases.values())]
    for path in ordered:
        destination = Path.home() / "Library/LaunchAgents" / path.name
        print(shlex.join(["install", "-m", "644", str(path), str(destination)]))
        print(shlex.join(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(destination)]))


def observe(directory):
    """Before reboot, hold the fixture lock. After reboot, only read: no queue command or worker start."""
    with contextlib.ExitStack() as lifetime:
        return observe_login(directory, lifetime)


def observe_login(directory, lifetime):
    manifest = json.loads((directory / "manifest.json").read_text())
    started, current_boot = time.time(), boot()
    lock = None
    if current_boot == manifest["preparedBoot"]:
        # The observer is launchd-managed, not a child left behind by admitted preparation. Supervision correctly
        # stops such children when their admitted command ends, even if they created a process group of their own.
        lock = lifetime.enter_context((directory / "mixed/.git/queuekeeper-queue/worker.lock").open("w"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        write_json(directory / "guard-ready.json", {"pid": os.getpid(), "boot": current_boot,
                   "identity": command("/bin/ps", "-p", str(os.getpid()), "-o", "lstart=,command=").stdout.strip()})
    with (directory / "observations.jsonl").open("a", buffering=1) as log:
        while time.time() - started < 300:
            sample = {"time": time.time(), "boot": current_boot, "cases": {}}
            for name, case in manifest["cases"].items():
                folder = Path(case["queue"])
                registered = command("/bin/launchctl", "print", f"gui/{manifest['uid']}/{case['label']}", check=False)
                row = {"serviceStatus": registered.returncode, "service": registered.stdout,
                       "serviceError": registered.stderr}
                try:
                    row["entries"] = [json.loads((folder / "entries" / f"{i}.json").read_text()) for i in case["ids"]]
                    row["hold"] = (folder / "hold").read_text() if (folder / "hold").exists() else None
                    row["round"] = json.loads((folder / "round.json").read_text()) if (folder / "round.json").exists() else None
                except (OSError, ValueError) as error: row["readError"] = str(error)
                sample["cases"][name] = row
            # Only process names and parent IDs: enough to correlate a worker with its signed launcher.
            sample["processes"] = command("/bin/ps", "-axo", "pid,ppid,comm").stdout
            log.write(json.dumps(sample) + "\n")
            time.sleep(5)
    # On the preparation boot only, retain the fixture lock until reboot or explicit abandonment. No gate or
    # admission is held. The same agent after reboot is a bounded passive observer and exits after five minutes.
    if lock is not None:
        while True: signal.pause()


def verify(directory):
    try: return verify_observations(directory)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = {"qualified": False, "failures": [f"recovery evidence could not be verified: {error}"]}
        write_json(directory / "verification.json", result)
        print(json.dumps(result, indent=2))
        return 1


def verify_observations(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    samples = [json.loads(line) for line in (directory / "observations.jsonl").read_text().splitlines()]
    samples = [s for s in samples if s["boot"] != manifest["preparedBoot"]]
    failures = []
    if not samples: failures.append("no post-reboot login observation; loading agents alone does not qualify reboot recovery")
    if samples and samples[-1]["time"] - samples[0]["time"] < 240:
        failures.append("need at least four minutes of post-login observation for the held interval control")
    for sample in samples:
        held = sample["cases"]["held"]
        if held.get("entries") != manifest["cases"]["held"]["entries"] or held.get("hold") != manifest["cases"]["held"]["hold"]:
            failures.append("held control changed or could not be read")
            break
    if samples:
        mixed_case = manifest["cases"]["mixed"]
        mixed = {"entries": [json.loads((Path(mixed_case["queue"]) / "entries" / f"{i}.json").read_text())
                             for i in mixed_case["ids"]]}
        if [entry["state"] for entry in mixed.get("entries", [])] != ["landed", "landed"]:
            failures.append("mixed entries have not both landed")
        started = [s for s in samples if s["time"] <= samples[0]["time"] + 180
                   and s["cases"]["mixed"]["serviceStatus"] == 0
                   and (runs := re.search(r"\bruns = (\d+)", s["cases"]["mixed"].get("service", "")))
                   and int(runs[1]) > 0]
        if not started: failures.append("mixed launcher did not run within three minutes of login observation")
        for name in ("mixed", "held"):
            if not any(s["cases"][name]["serviceStatus"] == 0 for s in samples):
                failures.append(f"{name}: no registered service observed after login")
        runs = re.search(r"\bruns = (\d+)", samples[-1]["cases"]["held"]["service"])
        if not runs or int(runs[1]) < 2:
            failures.append("held control has no observed periodic launchd check after RunAtLoad")
        if (directory / "held-gates.jsonl").exists(): failures.append("held control ran a gate")
        gate = directory / "mixed-gates.jsonl"
        if not gate.exists(): failures.append("mixed gate has no admitted tree assertion receipt")
        else:
            receipts = [json.loads(line) for line in gate.read_text().splitlines()]
            boot_seconds = re.search(r"sec = (\d+)", samples[0]["boot"])
            if not boot_seconds or len(receipts) != 1 or receipts[0]["time"] < int(boot_seconds[1]):
                failures.append("mixed gate did not run once after this reboot")
        # Prove the landed entries reached the fixture's own origin, independently of their state files.
        origin = directory / "mixed-origin.git"
        for entry in mixed.get("entries", []):
            landed = entry.get("landedAs")
            if not landed or command("git", "--git-dir", str(origin), "merge-base", "--is-ancestor", landed,
                                     "main", check=False).returncode:
                failures.append(f"{entry['id']}: landing not confirmed on the fixture origin")
    result = {"qualified": not failures, "failures": failures, "postRebootSamples": len(samples),
              "sourceRevision": manifest["sourceRevision"],
              "scope": "login recovery of seeded queued/testing states and a held control; no hard crash was induced"}
    write_json(directory / "verification.json", result)
    print(json.dumps(result, indent=2))
    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    staging = operations.add_parser("prepare")
    staging.add_argument("directory", type=Path)
    staging.add_argument("--toolkit", type=Path, required=True)
    staging.add_argument("--app", type=Path, required=True)
    for name in ("observe", "verify"):
        operations.add_parser(name).add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.operation == "prepare": return prepare(args)
    return {"observe": observe, "verify": verify}[args.operation](args.directory.resolve())


if __name__ == "__main__":
    sys.exit(main())
