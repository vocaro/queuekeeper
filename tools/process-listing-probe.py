#!/usr/bin/env python3
"""Compare process listings and sample a slow ps while it is alive (vocaro/queuekeeper#76).

Run through admission: python3 scripts/qk admit -- python3 tools/process-listing-probe.py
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


def measure(command, output, *, timeout=30, sample_after=2, sudo_sample=False, clock=time.monotonic):
    """Sample once after the threshold, without extending the listing's timeout for sampling.

    The native sampler runs beside ps and gets at most five more seconds to finish after
    the listing ends. Failure to sample does not discard the timing or leave ps running. A timeout kills and reaps
    the listing, as subprocess.run does; a stuck kernel call can still delay that reap.
    """
    began = clock()
    sampler = None
    row = {"command": command, "time": datetime.now(timezone.utc).isoformat(), "sample": None}
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        row["pid"] = process.pid
        try:
            try:
                stdout, stderr = process.communicate(timeout=min(sample_after, timeout))
            except subprocess.TimeoutExpired:
                remaining = timeout - (clock() - began)
                if remaining > 0:
                    path = output / f"ps-{process.pid}.sample.txt"
                    try:
                        prefix = ["/usr/bin/sudo", "-n"] if sudo_sample else []
                        sampler = subprocess.Popen([*prefix, "/usr/bin/sample", str(process.pid), "1", "10", "-file", str(path)],
                                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                        row["sample"] = str(path)
                    except OSError as error:
                        row["sampleError"] = str(error)
                try:
                    stdout, stderr = process.communicate(timeout=max(0, timeout - (clock() - began)))
                except subprocess.TimeoutExpired:
                    row["timedOut"] = True
                    process.kill()
                    stdout, stderr = process.communicate()
            row.update(seconds=round(clock() - began, 4), status=process.returncode,
                       rows=len(stdout.splitlines()), stderr=stderr[:500])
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
                (output / f"ps-{process.pid}.sample-status.txt").write_text(status)
    return row


def positive(value):
    value = float(value)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be positive and finite")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=60)
    parser.add_argument("--interval", type=positive, default=2)
    parser.add_argument("--timeout", type=positive, default=30)
    parser.add_argument("--sample-after", type=positive, default=2)
    parser.add_argument("--sudo-sample", action="store_true", help="use previously authorized sudo for sample, without prompting")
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
                                               "sudoSample": args.sudo_sample}) + "\n")
    print(f"{host}: process listing evidence: {output.resolve()}", flush=True)
    with (output / "timings.jsonl").open("x") as log, ThreadPoolExecutor(2) as pool:
        for trial in range(args.trials):
            began = time.monotonic()
            load = list(os.getloadavg())
            before = memory()
            trial_output = output / f"trial-{trial}"
            trial_output.mkdir()
            futures = [pool.submit(measure, ["/bin/ps", "-axww", "-o", fields], trial_output,
                                   timeout=args.timeout, sample_after=args.sample_after,
                                   sudo_sample=args.sudo_sample) for fields in FIELDS]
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
