"""Backfill accounting from admission journals (vocaro/queuekeeper#600)."""
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - private host state
from queuekeeper import cli, farm, remote, resources


BASE = datetime(2026, 12, 21, 0, 40, 20, tzinfo=timezone.utc)


def line(second, event, identity, **values):
    record = {"time": BASE + timedelta(seconds=second), "event": event, "kind": "heavy",
              "identity": identity, "pid": 42, "label": identity, **values}
    if event in ("admitted", "withdrawn"):
        record.setdefault("waited", 0)
        record.setdefault("holders", 1)
    if event == "ended":
        record.setdefault("outcome", "released")
        record.setdefault("held", second)
    return record


def gate(second, key="gate-1", event="admitted", **values):
    return line(second, event, "attempt", label="queuekeeper gate", gateId=key,
                wholeHost=True, waited=second + 150, **values)


def run(start=0, end=100, name="quick", key="gate-1", owners=("original",), slot=0):
    info = {"beside": "queuekeeper gate", "expectedSeconds": 180.2, "marginSeconds": 60}
    if key: info.update(gateId=key, otherHolders=list(owners))
    return [line(start, "admitted", name, slots=[slot], backfill=info),
            line(end, "ended", name, slots=[slot], held=end - start,
                 backfill={**info, "overrunSeconds": max(0, end - start - 180.2)})]


def original():
    return [line(-157, "admitted", "original", slots=[1]), line(42, "ended", "original", slots=[1], held=199.6)]


def report(entries, **options):
    return next(text for text in resources.summarize(entries, wait_breakdown=True, **options)
                if text.startswith("one-slot:"))


class GateBlocking(unittest.TestCase):
    def test_december_21_early_release_blocks_for_58_seconds_without_an_overrun(self):
        for key in ("gate-1", None):
            with self.subTest(key=key):
                entries = original() + run(key=key) + [gate(101, key)]
                result = report(entries, since=BASE, until=BASE + timedelta(seconds=60))
                self.assertIn("none overran its usual time", result)
                self.assertIn("gates blocked by backfill alone 1 (58s in all, max 58s per gate), unknown 0", result)

    def test_overlapping_backfills_count_once_and_another_holder_interrupts_the_interval(self):
        entries = original() + run() + run(30, 130, "second", owners=("quick", "original"), slot=2)
        entries += [line(70, "admitted", "other", slots=[3]), line(80, "ended", "other", slots=[3], held=10), gate(131)]
        self.assertIn("1 (1m18s in all, max 1m18s per gate), unknown 0", report(entries))

    def test_each_gate_gets_one_total_even_when_labels_repeat(self):
        entries = original() + run() + [gate(101)]
        entries += [line(200, "admitted", "later", slots=[2]), line(240, "ended", "later", slots=[2], held=40)]
        entries += run(210, 260, "last", "gate-2", ("later",))
        entries.append({**gate(265, "gate-2"), "identity": "attempt2"})
        self.assertIn("2 (1m18s in all, max 58s per gate), unknown 0", report(entries))

    def test_a_withdrawal_stops_the_interval_even_if_the_backfill_keeps_running(self):
        self.assertIn("1 (8s in all", report(original() + run() + [gate(50, event="withdrawn", outcome="withdrawn")]))
        self.assertIn("alone 0 (0s in all", report(original() + run() + [gate(20, event="withdrawn", outcome="stopped")]))
        entries = original() + run() + [gate(10, event="withdrawn", outcome="timed-out", retained=True)]
        self.assertIn("1 (8s in all", report(entries + [gate(50, event="gate-expired")]))

    def test_a_slice_timeout_is_not_the_end_and_a_remote_admission_counts_only_as_an_endpoint(self):
        entries = original() + run() + [gate(10, event="withdrawn", outcome="timed-out", retained=True)]
        peers = [gate(80), line(0, "admitted", "remote", slots=[0])]
        self.assertIn("unknown 1", report(entries))
        self.assertIn("1 (38s in all", report(entries, peers=peers))
        with patch.object(farm, "read", return_value=[{"ssh": "worker", "name": "worker"}]), \
                patch.object(remote, "admission_log_there", return_value=peers) as read:
            self.assertEqual(resources.gate_endpoints(entries, None, True, print), peers[:1])
            read.assert_called_once_with("worker", BASE)
        with tempfile.TemporaryDirectory() as folder:
            here, there = Path(folder, "here"), Path(folder, "there")
            for path, lines in [(here, entries), (there, peers)]:
                path.write_text("".join(json.dumps(r, default=datetime.isoformat) + "\n" for r in lines))
            with patch("sys.stdout", new_callable=StringIO) as output:
                self.assertEqual(cli.main(["admissions", "log", "--wait-breakdown", "--there", str(there), str(here)]), 0)
            self.assertIn("1 (38s in all", output.getvalue())

    def test_live_report_asks_only_about_gates_in_the_period_without_a_local_endpoint(self):
        entries = original() + run()
        with patch.object(farm, "read") as read:
            self.assertEqual(resources.gate_endpoints(entries, None, True, print, until=BASE), [])
            self.assertEqual(resources.gate_endpoints(entries + [gate(101)], None, True, print), [])
            self.assertEqual(resources.gate_endpoints(entries, None, False, print), [])
            read.assert_not_called()

    def test_missing_and_ambiguous_evidence_is_unknown(self):
        damaged = run()
        damaged[0]["backfill"]["gateId"] = []
        for entries in [original() + run(), original() + run()[:1] + [gate(101)],
                        original() + damaged + [gate(101)],
                        original()[:1] + run() + [gate(101)], run() + [gate(101)],
                        original()[1:] + run(key=None) + [gate(101, None)],
                        original() + run() + [gate(101, "other")],
                        original() + run(key=None) + [gate(101), gate(102, "other")],
                        original() + run() + [gate(101), gate(102)]]:
            with self.subTest(entries=entries):
                self.assertIn("alone 0 (0s in all, max 0s per gate), unknown 1", report(entries))
        self.assertIn("overrun unknown for 1", report(original() + run()[:1] + [gate(101)]))

    def test_slice_identity_separates_simultaneous_gates_and_joins_long_offers(self):
        waits = [gate(10, event="withdrawn", outcome="timed-out", retained=True),
                 gate(20, "gate-2", event="withdrawn", outcome="timed-out", retained=True),
                 {**gate(200), "waited": 5}]
        joined = resources.join_slices(waits)
        self.assertEqual([(r["gateId"], r["waited"]) for r in joined], [("gate-1", 165), ("gate-2", 170)])


class RefusalAccounting(unittest.TestCase):
    def test_legacy_exclusive_overcount_is_bounded_on_each_slice_before_joining(self):
        def request(name, second, ahead, exclusive, causes):
            total = ahead + exclusive
            blockers = {key: n for key, n in [("wholeHostAhead", ahead), ("exclusiveHolding", exclusive)] if n}
            wait = {"refusals": {"wholeHost": total}, "first": "wholeHost", "last": "wholeHost",
                    "blockers": blockers, "load": {"max": 2}, "backfillRefusals": causes}
            return line(second, "withdrawn", name, wholeHost=False, outcome="timed-out", waited=total,
                        label="short", wait=wait, load=1)
        first = request("x", 5, 0, 5, {"noTimingLane": 5})
        second = request("y", 10, 2, 3, {"holderEndUnknown": 5})
        third = request("z", 15, 5, 0, {"holderPastEstimate": 5})
        result = report([first, second, third])
        self.assertNotIn("with timing history", result)
        self.assertIn("a running job whose end cannot be estimated 1 (2s)", result)
        self.assertIn("a running lane past its usual time 1 (5s)", result)
        self.assertNotIn("refused backfill", report([request("x", 5, 2, 3, {"noTimingLane": 2, "runsPastFree": 3})]))
