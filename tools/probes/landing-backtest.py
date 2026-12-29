#!/usr/bin/env python3
"""Backtest the landing estimate's range on a queue's own journal (vocaro/queuekeeper#467; the developer guide's
"Landing estimates").

    python3 -I tools/probes/landing-backtest.py [JOURNAL] [--low 25 --low 10 ...]

For each timed passing round in the journal, takes the range `landing_estimate.round_range` would have given from only
the earlier rounds (a range needs FEWEST earlier rounds of the same workload), and checks whether the round's actual time
fell before the range's low end, inside it or after its high end, once with the round's Mac known and once with it not
yet known. It does this for each low-end percentile given by --low (the median, 50, and the one the estimate uses,
`landing_estimate.LOW_PERCENTILE`, when none is given), so that the low end can be chosen from what share of rounds
beat it. JOURNAL defaults to the repository's own, `<git common dir>/queuekeeper-queue/events.jsonl`. It reads the
journal and writes nothing."""
import argparse
import collections
import json
from pathlib import Path
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "python"))
from queuekeeper import landing_estimate as le, lane_timing  # noqa: E402


def read(path):
    found = []
    for line in Path(path).read_text(errors="replace").splitlines():
        try: found.append(json.loads(line))
        except ValueError: continue
    return found


def rows_at(found, low):
    """[(round, low, high, low if the Mac were unknown, high if unknown)] for each of found's rounds, as the range
    would have been with low as the low end's percentile."""
    le.LOW_PERCENTILE = low
    rows = []
    for index, sample in enumerate(found):
        past = le.history(found[:index], sample["workload"])
        known = le.round_range(past, sample["workload"], sample["mac"])
        unknown = le.round_range(past, sample["workload"], None)
        rows.append((sample, *known[:2], *unknown[:2]))
    return rows


def report(name, pairs, total):
    pairs = [(sample["seconds"], lo, hi) for sample, lo, hi in pairs if lo is not None]
    count = len(pairs)
    if not count:
        print(f"  {name}: no predictions")
        return
    early = sum(actual < lo for actual, lo, hi in pairs)
    late = sum(actual > hi for actual, lo, hi in pairs)
    print(f"  {name}: n={count} of {total}  faster than low {early / count:.0%}  inside {(count - early - late) / count:.0%}"
          f"  slower than high {late / count:.0%}  mean high/low {statistics.mean(hi / lo for _, lo, hi in pairs):.2f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("journal", nargs="?")
    parser.add_argument("--low", type=int, action="append", help="a low-end percentile to try; repeatable")
    args = parser.parse_args()
    path = args.journal
    if path is None:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                                text=True, check=True).stdout.strip()
        path = Path(common) / "queuekeeper-queue" / "events.jsonl"
    found = le.samples(read(path))
    print(f"timed rounds: {len(found)}; workloads: {len({s['workload'] for s in found})}; "
          f"Macs: {dict(collections.Counter(s['mac'] for s in found))}")
    seconds = [s["seconds"] for s in found]
    if seconds:
        print(f"round seconds: min {min(seconds):.0f} median {statistics.median(seconds):.0f} "
              f"p90 {lane_timing.percentile(seconds):.0f} max {max(seconds):.0f}")
    for low in args.low or [50, le.LOW_PERCENTILE]:
        rows = rows_at(found, low)
        print(f"low end = p{low}, high end = p{lane_timing.PERCENTILE}")
        report("Mac known  ", [(r[0], r[1], r[2]) for r in rows], len(rows))
        report("Mac unknown", [(r[0], r[3], r[4]) for r in rows], len(rows))
        half = len(rows) // 2
        for tag, part in (("older half", rows[:half]), ("newer half", rows[half:])):
            part = [r for r in part if r[1] is not None]
            if part:
                print(f"  {tag} (Mac known): n={len(part)} faster than low "
                      f"{sum(r[0]['seconds'] < r[1] for r in part) / len(part):.0%}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
