#!/usr/bin/env python3
"""Compare the paused reading of quiet with the stall monitor's own over kept progress records and lane receipts.

    python3 tools/probes/stall-shadow-summary.py FOLDER...

Every *.json file under each FOLDER is read, and each run is counted once. It reads only (vocaro/queuekeeper#596).
"""
import collections
import json
import os
import sys


def observations(value):
    """Every monitor record in a JSON value that has a paused reading."""
    if isinstance(value, dict):
        if isinstance(value.get("pausedQuiet"), dict) and value.get("run"): yield value
        else:
            for child in value.values(): yield from observations(child)
    elif isinstance(value, list):
        for child in value: yield from observations(child)


def kept(folders):
    """{run: its latest record} under these folders."""
    found = {}
    for folder in folders:
        for directory, _names, files in os.walk(folder):
            for name in files:
                if not name.endswith(".json"): continue
                try:
                    with open(os.path.join(directory, name), "rb") as stream: value = json.load(stream)
                except (OSError, ValueError): continue
                for record in observations(value):
                    held = found.get(record["run"])
                    if held is None or record.get("observedAt", 0) >= held.get("observedAt", 0):
                        found[record["run"]] = record
    return found


def outcome(record):
    """Which way the two readings differ, or agree, for one run."""
    paused, stopped = record["pausedQuiet"], record.get("state") == "Stalled"
    if "error" in paused: return "paused reading failed"
    if not paused.get("reached"): return "monitor stopped it, paused reading did not reach" if stopped else "neither reached"
    if stopped: return "both reached"
    if paused.get("progressedAfterReachAt") is not None: return "paused reading reached, then the lane made progress"
    return "paused reading reached, lane not stopped and not seen to move again"


def summary(records):
    """The lines to print."""
    counts = collections.Counter(outcome(record) for record in records)
    lines = [f"{len(records)} runs with a paused reading"]
    lines += [f"  {count:6d}  {name}" for name, count in counts.most_common()]
    paused = [record["pausedQuiet"] for record in records if "error" not in record["pausedQuiet"]]
    lines.append(f"gaps bridged: {sum(reading.get('resumedGaps', 0) for reading in paused)}")
    for record in sorted(records, key=lambda record: record.get("observedAt", 0)):
        if outcome(record) in ("neither reached", "both reached"): continue
        reading = record["pausedQuiet"]
        lines.append(f"{outcome(record)}: run {record['run']} lane {record.get('lane')} on {record.get('host')}: "
                     f"bound {record.get('thresholdSeconds')}s ({record.get('action')}), ended {record.get('state')}; "
                     f"quiet at most {reading.get('maximumQuietSeconds')}s paused and "
                     f"{record.get('maximumQuietSeconds')}s today"
                     + (f"; {reading['error']}" if "error" in reading else ""))
    return lines


if __name__ == "__main__":
    if len(sys.argv) < 2: sys.exit(__doc__)
    print("\n".join(summary(list(kept(sys.argv[1:]).values()))))
