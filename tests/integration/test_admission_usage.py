"""Reports of how much work used each Mac and which work it could take."""
import contextlib
from datetime import datetime, timedelta
from io import StringIO
import json
import unittest

import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper import resources


class UsageCase(unittest.TestCase):
    UNTIL = datetime.fromisoformat("2026-11-06T12:00:00+00:00")
    SINCE = UNTIL - timedelta(hours=3)
    IDLE = {"slots": 3, "slotsMax": 9, "busy": [], "load": 1.0, "cpuBusy": 5.0, "busyLimit": 75.0, "wholeHost": [],
            "exclusive": [], "kept": None, "queuedExclusive": None, "memory": 1}

    def report(self, here, there, here_log, there_log):
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(resources.usage(("this Mac (Here)", "this Mac", here, here_log),
                                             ("worker", "worker", there, there_log),
                                             self.SINCE, self.UNTIL), 0)
        return output.getvalue().splitlines()


class UsageTests(UsageCase):
    """qk admissions usage: whether another Mac is used and why work is on this Mac, from fake readings and logs."""

    def job(self, identity, start, end=None, label="Alpha gate", whole=False, placement=None, ended="ended"):
        """An admission's lines, start and end being minutes after SINCE; with no end, none is logged."""
        moment = lambda minutes: (self.SINCE + timedelta(minutes=minutes)).isoformat()
        lines = [{"time": moment(start), "event": "admitted", "identity": identity, "pid": 1, "kind": "heavy",
                  "label": label, "slots": [0], "waited": 0, "holders": 0, "load": 1.0, "busy": None,
                  **({"wholeHost": True} if whole else {}), **({"placement": placement} if placement else {})}]
        if end is not None:
            lines.append({"time": moment(end), "event": ended, "identity": identity, "pid": 1, "kind": "heavy",
                          "label": label, **({"outcome": "released", "held": (end - start) * 60} if ended == "ended" else {})})
        return [resources.read_entry(json.dumps(line)) for line in lines]

    def test_a_busy_farm_mac_and_the_work_never_offered_to_it_are_shown_apart(self):
        # The positive control, as on 2026-11-06: this Mac ran one job most of the period, a whole-host gate queuekeeper
        # never offered among them, while another Mac ran three or four.
        busy = {**self.IDLE, "busy": [0, 1, 2, 3], "cpuBusy": 97.0, "memory": 2}
        here_log = (self.job("g", 0, 150, whole=True, placement={"offered": False, "because": "--here"})
                    + self.job("a", 150, 160, label="swift build --jobs 4",
                               placement={"offered": False, "because": "qk admit runs here without --verify"})
                    + self.job("d", 170, 180, label="Beta suite", placement={"offered": True,
                               "because": "worker is busy (CPU 97% busy, at or above its HEAVY_BUSY_LIMIT=75%)"})
                    + self.job("e", 175, 178, label="Beta suite", placement={"offered": True,
                               "because": "worker is busy (CPU 91% busy, at or above its HEAVY_BUSY_LIMIT=75%)"})
                    + self.job("o", 10, 20, label="Gamma gate"))
        # Work placed here because this Mac had the most headroom is no decline by another Mac (vocaro/queuekeeper#211).
        chosen = [resources.placed(entry) for headroom in ("41.5", "38")
                  for entry in self.job("c", 0, 1, placement={"offered": True, "because":
                      f"this Mac has the most headroom of the Macs with spare capacity, {headroom} points under its CPU "
                      "limit: worker 12 points under its CPU limit"})[:1]]
        self.assertEqual(set(chosen), {("chosen", "this Mac has the most headroom of the Macs with spare capacity, N "
                                                  "points under its CPU limit: worker N points under its CPU limit")})
        self.assertEqual(resources.placed(self.job("d", 0, 1, placement={"offered": True, "because": "worker is busy"})[0]),
                         ("declined", "worker is busy"))
        there_log = [entry for index in range(4) for entry in self.job(f"t{index}", 0, 180 if index < 3 else 90,
                     placement={"dispatchedFrom": "Here"})]
        lines = self.report(self.IDLE, busy, here_log, there_log)
        self.assertEqual(lines[1].split(), ["this", "Mac", "(Here)", "|", "worker"])
        rows = {line.split()[0]: line for line in lines[2:11]}
        self.assertEqual(rows["slots"].split("  ")[-1].strip(),
                         "0 of 3 guaranteed, 9 at most | 4 of 3 guaranteed, 9 at most (slots 0, 1, 2, 3)")
        self.assertIn("5% (limit 75%) | 97% (limit 75%)", rows["CPU"])
        self.assertIn("normal | warning", rows["memory"])
        # Over its CPU limit with admitted work running, that Mac takes no more (vocaro/queuekeeper#211).
        self.assertIn("spare capacity | worker is busy (CPU 97% busy, at or above its HEAVY_BUSY_LIMIT=75%) and "
                      "admitted work runs there, so it takes no more", rows["heavy"])
        self.assertIn("spare capacity | a whole-host lane needs every guaranteed slot of worker (HEAVY_SLOTS=3) "
                      "free, and 3 are busy", lines[9])
        self.assertIn("  this Mac (Here): 5 admitted; time at N heavy jobs: 0 6%, 1 87%, 2 7%; mean 1.0; "
                      "a whole-host lane held it 83%", lines)
        self.assertIn("  worker: 4 admitted; time at N heavy jobs: 3 50%, 4 50%; mean 3.5; "
                      "a whole-host lane held it 0%", lines)
        placements = lines[lines.index("Why this Mac's admissions made in the period ran here:") + 1:]
        self.assertEqual(placements, [
            "  never offered to another Mac: 2, held 2h40m",
            "    qk run --here: 1, held 2h30m",
            "    qk admit without --verify: 1, held 10m00s",
            "  offered to another Mac and declined: 2, held 13m00s",
            "    worker is busy (CPU N% busy, at or above its HEAVY_BUSY_LIMIT=N%): 2, held 13m00s",
            "  placement unrecorded (an older toolkit's line, or a caller's own admission, such as qk admit's "
            "before it logged placement): 1, held 10m00s",
            "    a lane: 1, held 10m00s",
            "      Gamma gate: held 10m00s",
            "  Light lanes take no admission and are not logged: each runs where it starts, never offered."])

    def test_usage_counts_historical_local_path_exclusions_as_never_offered(self):
        reasons = [
            "it names /tmp/task-1234, a path outside the checkout, which another Mac does not have",
            "it names ~/task-1234, under this Mac's home, which another Mac's checkout does not hold",
            "it names this checkout's path /tmp/project-1234, which another Mac's checkout is not",
        ]
        log = [entry for index, reason in enumerate(reasons)
               for entry in self.job(str(index), 0, 1, placement={"offered": True, "because": reason})]
        log += self.job("declined", 1, 2, placement={"offered": True, "because": "another Mac is busy"})
        lines = self.report(self.IDLE, self.IDLE, log, [])
        self.assertIn("  never offered to another Mac: 3, held 3m00s", lines)
        for reason in reasons:
            self.assertIn(f"    {reason}: 1, held 1m00s", lines)
        self.assertIn("  offered to another Mac and declined: 1, held 1m00s", lines)
        self.assertIn("    another Mac is busy: 1, held 1m00s", lines)

    def test_idle_macs_old_and_unended_admissions_and_unreadable_capacity_count_nothing_busy(self):
        # The negative controls: an admission wholly before the period, one with no end logged begun a day before,
        # whose process died unrecorded, and a recovered one that ended before the period count no time; nor does
        # a log with nothing in it. A Mac whose capacity cannot be read says why, never that it has room.
        here_log = (self.job("before", -120, -60) + self.job("dead", -24 * 60)
                    + self.job("recovered", -100, -30, ended="recovered"))
        lines = self.report(self.IDLE, "worker did not report its capacity: it answered None", here_log, [])
        self.assertIn("  this Mac (Here): 0 admitted; time at N heavy jobs: 0 100%; mean 0.0; a whole-host lane held "
                      "it 0%; 1 admission(s) with no end logged, begun over 12 h before, not counted", lines)
        self.assertIn("  worker: 0 admitted; time at N heavy jobs: 0 100%; mean 0.0; a whole-host "
                      "lane held it 0%", lines)
        self.assertIn("unavailable: worker did not report its capacity: it answered None", lines[2])
        self.assertEqual(lines[9], "  whole-host lane  spare capacity | -")
        self.assertEqual(lines[-2:], ["  none", "  Light lanes take no admission and are not logged: each runs where "
                                      "it starts, never offered."])
        # An admission still running at the period's end, begun within it, counts until then; one the period
        # holds only part of counts only that part.
        seconds, whole, dead = resources.occupancy(self.job("now", 120) + self.job("early", -60, 30), self.SINCE, self.UNTIL)
        self.assertEqual((seconds, whole, dead), ({0: 90 * 60, 1: 90 * 60}, 0.0, 0))
        # Another Mac whose log cannot be fetched says why.
        lines = self.report(self.IDLE, self.IDLE, [], "worker did not send its admission log")
        self.assertIn("  worker: log unavailable: worker did not send its admission log", lines)


class UsageSettingsTests(UsageCase):
    """qk admissions usage prints what each Mac takes and its labels beside its capacity, from the reading it takes
    already, and where foreground lanes go (vocaro/queuekeeper#224)."""

    def settings(self, file, takes=None, labels=(), ignored=()):
        return {**self.IDLE, "takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False,
                                       **(takes or {})},
                "takesSet": sorted(takes or {}), "labels": list(labels), "settingsFile": file,
                "settingsIgnored": list(ignored)}

    def rows(self, lines):
        return {line.split("  ")[1].strip(): line for line in lines[2:] if line.startswith("  ") and " | " in line}

    def test_each_macs_kinds_labels_and_settings_are_shown_and_where_foreground_lanes_go(self):
        here = self.settings("/here/mac-settings.json", {"wholeHost": False})
        there = self.settings("/there/mac-settings.json", {"foreground": True}, ["unity-license", "apple-m5-max"],
                              ["takes.gpuWork"])
        lines = self.report(here, there, [], [])
        rows = self.rows(lines)
        self.assertEqual(rows["takes"].split("  ", 2)[-1].strip(),
                         "exclusive work, model runs; not whole-host gates, foreground work (wholeHost set, the rest by "
                         "default) | whole-host gates, exclusive work, model runs, foreground work (foreground set, the "
                         "rest by default)")
        self.assertTrue(rows["labels"].endswith("none | unity-license, apple-m5-max"), rows["labels"])
        self.assertTrue(rows["settings"].endswith("/here/mac-settings.json | /there/mac-settings.json (ignored: "
                                                  "takes.gpuWork)"), rows["settings"])
        self.assertIn("Foreground lanes go to: worker", lines)
        # This Mac too, after the farm's Macs, as `qk farm foreground` says; and no Mac when none takes them.
        here["takes"]["foreground"] = True
        self.assertIn("Foreground lanes go to: worker, this Mac", self.report(here, there, [], []))
        here["takes"]["foreground"] = there["takes"]["foreground"] = False
        self.assertIn("Foreground lanes go to: no Mac", self.report(here, there, [], []))

    def test_a_mac_whose_settings_are_not_read_is_unknown_never_lacking(self):
        # A reading from an older toolkit carries no settings, and one that could not be taken says why.
        for there in (self.IDLE, "worker did not report its capacity: it answered None"):
            with self.subTest(there=there):
                lines = self.report(self.settings("/here/mac-settings.json"), there, [], [])
                rows = self.rows(lines)
                self.assertNotIn("none", rows["labels"].split("|")[-1])
                self.assertIn("Foreground lanes go to: no Mac; unknown whether worker takes them, whose settings "
                              "could not be read", lines)
        lines = self.report(self.settings("/here/mac-settings.json"), self.IDLE, [], [])
        self.assertTrue(self.rows(lines)["takes"].endswith("| unknown: its toolkit does not report its settings"))
        # A farm with no other Mac names none as unknown.
        with contextlib.redirect_stdout(StringIO()) as output:
            resources.usage(("this Mac (Here)", "this Mac", self.settings("/here/mac-settings.json"), []),
                            ("the farm's other Macs", "another Mac", "none", "none"), self.SINCE, self.UNTIL, farm=False)
        self.assertIn("Foreground lanes go to: no Mac\n", output.getvalue())
