#!/usr/bin/env python3
"""Compare process listings and sample a slow ps while it is alive (vocaro/queuekeeper#76).

Run through admission: python3 scripts/qk admit -- python3 tools/probes/process-listing-probe.py
The default is sixty simultaneous pairs, two seconds apart, with and without args=.
Only timings and row counts are retained, never the listed processes' arguments.
Samples and diagnostics stay in the output folder on the Mac admission chooses.
Sampling can perturb a slow trial; it is evidence of the wait, not a benchmark.
--sudo-sample uses previously authorized sudo for the sampler only; it never prompts.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


FIELDS = ("pid=,ppid=,uid=,lstart=,args=", "pid=,ppid=,uid=,lstart=")


def memory():
    """A bounded pressure and swap reading, outside the timed listings."""
    try:
        result = subprocess.run(["/usr/sbin/sysctl", "kern.memorystatus_vm_pressure_level", "vm.swapusage"],
                                capture_output=True, text=True, timeout=2)
        return {"status": result.returncode, "reading": result.stdout.strip()}
    except (OSError, subprocess.SubprocessError) as error:
        return {"error": str(error)}


def sampler_command(pid, path, *, sudo_sample=False, kernel_stack=False):
    """Sample one exact PID, requesting sudo only for the explicitly privileged modes."""
    if kernel_stack:
        return ["/usr/bin/sudo", "-n", "/usr/sbin/spindump", str(pid), "1", "10", "-onlyTarget", "-o", str(path)]
    prefix = ["/usr/bin/sudo", "-n"] if sudo_sample else []
    return [*prefix, "/usr/bin/sample", str(pid), "1", "10", "-file", str(path)]


def target_state(pid, timeout=2):
    """Read just the target's start and kernel wait channel, without its command arguments."""
    try:
        env = dict(os.environ, LC_ALL="C")
        found = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat=,wchan=WAIT_CHANNEL__________,lstart=,comm="],
                               capture_output=True, text=True, timeout=timeout, check=True, env=env).stdout.splitlines()
        state, wait, *rest = found[-1].split(maxsplit=7)
        started = datetime.strptime(" ".join(rest[:5]), "%a %b %d %H:%M:%S %Y").timestamp()
        return {"state": state, "waitChannel": wait, "startedAt": started, "name": Path(rest[5]).name}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def measure(command, output, *, timeout=30, sample_after=2, sudo_sample=False, kernel_stack=False,
            capture_wait=False, clock=time.monotonic):
    """Sample once after the threshold, without extending the listing's timeout for sampling.

    The native sampler runs beside ps and gets at most five more seconds to finish after
    the listing ends. Failure to sample does not discard the timing or leave ps running. A timeout kills and reaps
    the listing, as subprocess.run does; a stuck kernel call can still delay that reap.
    """
    began = clock()
    sampler = None
    native = command[-1] == "--native-child"
    name = "native" if native else "ps"
    row = {"command": command, "time": datetime.now(timezone.utc).isoformat(), "sample": None}
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        row["pid"] = process.pid
        try:
            try:
                stdout, stderr = process.communicate(timeout=min(sample_after, timeout))
            except subprocess.TimeoutExpired:
                remaining = timeout - (clock() - began)
                if remaining > 0:
                    path = output / f"{name}-{process.pid}.sample.txt"
                    try:
                        sample_command = sampler_command(process.pid, path, sudo_sample=sudo_sample, kernel_stack=kernel_stack)
                        sampler = subprocess.Popen(sample_command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                        row["sample"] = str(path)
                    except OSError as error:
                        row["sampleError"] = str(error)
                    if capture_wait:
                        remaining = timeout - (clock() - began)
                        if remaining > 0: row["targetState"] = target_state(process.pid, min(2, remaining))
                try:
                    stdout, stderr = process.communicate(timeout=max(0, timeout - (clock() - began)))
                except subprocess.TimeoutExpired:
                    row["timedOut"] = True
                    process.kill()
                    stdout, stderr = process.communicate()
            row.update(seconds=round(clock() - began, 4), status=process.returncode,
                       rows=len(stdout.splitlines()), stderr=stderr[:500])
            if native and process.returncode == 0:
                row["nativeTiming"] = json.loads(stdout)
                row["rows"] = row["nativeTiming"].get("processes")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
            if sampler is not None:
                try:
                    status, _ = sampler.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    sampler.kill()
                    status, _ = sampler.communicate()
                    row["sampleTimedOut"] = True
                row["sampleStatus"] = sampler.returncode
                (output / f"{name}-{process.pid}.sample-status.txt").write_text(status)
    return row


def live_target(row):
    """A fresh pending census belonging to the same still-running supervisor or ps process, or None."""
    pid = row.get("pid")
    ps = row.get("kind") == "ps"
    if (row.get("state") not in ("pending", "reaping") or type(pid) is not int or pid <= 0
            or (not ps and not row.get("thread"))):
        return None
    try:
        observed = datetime.fromisoformat(row["time"]).timestamp()
        if not 0 <= time.time() - observed <= 5: return None
        # Verify the process predates the blocked call, even if its PID was reused between the log and the sample.
        found = target_state(pid)
        if not found or found["startedAt"] > observed - row["wallSeconds"]: return None
        name = found["name"].lower().strip("()")
        if (ps and name == "ps") or (not ps and name.startswith("python")):
            row["targetState"] = found
            return pid
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        pass
    return None


def watch_live(log, output, seconds, *, sudo_sample=False, kernel_stack=False):
    """Observe pending production censuses without starting one. Follow the log across its rotation."""
    deadline = time.monotonic() + seconds
    seen, inode, offset = {}, None, 0
    try:
        info = log.stat()
        inode, offset = info.st_ino, info.st_size
    except FileNotFoundError:
        pass
    with (output / "live-samples.jsonl").open("x") as recorded:
        while time.monotonic() < deadline:
            try:
                with log.open() as source:
                    info = os.fstat(source.fileno())
                    if inode != info.st_ino or info.st_size < offset:
                        inode, offset = info.st_ino, 0
                    source.seek(offset)
                    lines = source.readlines()
                    offset = source.tell()
            except FileNotFoundError:
                lines = []
            for line in lines:
                if not line.endswith("\n"):
                    offset -= len(line.encode())
                    break  # The writer has yet to finish this line.
                try: row = json.loads(line)
                except ValueError: continue
                pid = live_target(row)
                if pid is None or time.monotonic() - seen.get(pid, -float("inf")) < 60: continue
                seen[pid] = time.monotonic()
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
                ps = row.get("kind") == "ps"
                if ps and not (sudo_sample or kernel_stack):
                    recorded.write(json.dumps(row) + "\n")
                    recorded.flush()
                    print(f"{row['time']}: ps {pid}: {row['targetState']['waitChannel']}", flush=True)
                    continue  # ps is setuid root; unprivileged sampling is refused by macOS.
                name = "ps" if ps else "native"
                path = output / f"{name}-{pid}-{stamp}.sample.txt"
                command = sampler_command(pid, path, sudo_sample=sudo_sample, kernel_stack=kernel_stack)
                row["sample"] = str(path)
                # Record the target before the sampler runs, including when the sampler itself stalls.
                recorded.write(json.dumps(row) + "\n")
                recorded.flush()
                try:
                    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
                    status = f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
                except (OSError, subprocess.SubprocessError) as error:
                    status = str(error)
                path.with_suffix(".status.txt").write_text(status)
                print(f"{row['time']}: sampled census supervisor {pid}: {status.splitlines()[0]}", flush=True)
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def positive(value):
    value = float(value)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be positive and finite")
    return value


def main():
    if sys.argv[1:] == ["--native-child"]:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
        from queuekeeper import processes
        os.environ["LC_ALL"] = "C"
        listed, error, timing = processes.measured_snapshot()
        print(json.dumps(timing))
        return int(error is not None or listed is None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=60)
    parser.add_argument("--interval", type=positive, default=2)
    parser.add_argument("--timeout", type=positive, default=30)
    parser.add_argument("--sample-after", type=positive, default=2)
    parser.add_argument("--sudo-sample", action="store_true", help="use previously authorized sudo for sample, without prompting")
    parser.add_argument("--native", action="store_true", help="also time the native supervision census")
    parser.add_argument("--kernel-stack", action="store_true", help="use previously authorized sudo for target-only spindump")
    parser.add_argument("--watch-live", type=positive, metavar="SECONDS",
                        help="observe pending production censuses for this long without starting any census")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    output = args.output or Path(".build/process-listings") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    output.mkdir(parents=True, exist_ok=False)
    host = socket.gethostname()
    (output / "run.json").write_text(json.dumps({"host": host, "system": list(os.uname()),
                                               "trials": args.trials, "interval": args.interval,
                                               "timeout": args.timeout, "sampleAfter": args.sample_after,
                                               "sudoSample": args.sudo_sample, "native": args.native,
                                               "kernelStack": args.kernel_stack, "watchLive": args.watch_live}) + "\n")
    print(f"{host}: process listing evidence: {output.resolve()}", flush=True)
    if args.watch_live:
        import pwd
        base = Path(os.environ["HEAVY_SLOT_DIR"]) if os.environ.get("HEAVY_SLOT_DIR") else \
            Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library/Application Support/queuekeeper"
        watch_live(base / "slow-census.jsonl", output, args.watch_live,
                   sudo_sample=args.sudo_sample, kernel_stack=args.kernel_stack)
        return 0
    commands = [["/bin/ps", "-axww", "-o", fields] for fields in FIELDS]
    if args.native: commands.append([sys.executable, str(Path(__file__).resolve()), "--native-child"])
    with (output / "timings.jsonl").open("x") as log, ThreadPoolExecutor(len(commands)) as pool:
        for trial in range(args.trials):
            began = time.monotonic()
            load = list(os.getloadavg())
            before = memory()
            trial_output = output / f"trial-{trial}"
            trial_output.mkdir()
            futures = [pool.submit(measure, command, trial_output,
                                   timeout=args.timeout, sample_after=args.sample_after,
                                   sudo_sample=args.sudo_sample, kernel_stack=args.kernel_stack,
                                   capture_wait=True) for command in commands]
            rows = [future.result() for future in futures]
            after = memory()
            for found in rows:
                row = dict(found, host=host, trial=trial, load=load, memoryBefore=before, memoryAfter=after)
                line = json.dumps(row)
                log.write(line + "\n")
                log.flush()
                print(line, flush=True)
            if trial + 1 < args.trials:
                time.sleep(max(0, args.interval - (time.monotonic() - began)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
