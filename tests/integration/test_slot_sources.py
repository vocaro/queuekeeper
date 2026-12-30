"""Records and waits say why work takes the whole Mac, and its foreground apart from that (vocaro/queuekeeper#735)."""
import contextlib
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import re
import tempfile
import types
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 - keeps the tests off the real host

from queuekeeper import offload_host, remote, resources, slot_sources

FOREGROUND = "it also takes the Mac's foreground"
# How each request asks for the whole Mac, what its records then say and the words for it. The Mac has three slots.
ASKED = (
    ({"exclusive": True, "slot_source": slot_sources.EXCLUSIVE_OPTION}, "exclusive", ("exclusiveOption", None),
     "asked for with `--exclusive`"),
    ({"exclusive": True, "slot_source": slot_sources.EXCLUSIVE_LANE}, "exclusive", ("exclusiveLane", None),
     "its lane is configured as exclusive"),
    ({"whole_host": True, "slot_source": slot_sources.WHOLE_HOST_LANE}, "whole-host", ("wholeHostLane", None),
     "its lane is configured as whole-host"),
    ({"width": 5}, "whole-host", ("laneWidth", 5), "its configured width of 5 reaches the Mac's slot limit"),
)


class SourceTests(unittest.TestCase):
    """One Mac of two guaranteed slots, three in all."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(root / "slots"), "HEAVY_SLOTS": "2",
            "HEAVY_SLOTS_MAX": "3", "HEAVY_POLL_SECONDS": "0.01", "HEAVY_SETTLE_SECONDS": "0",
            "QUEUEKEEPER_GATE_LOCK_FILE": str(root / "gate")}))
        os.environ.pop(resources.TOKEN, None)
        for patcher in (patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)),
                        patch.object(resources, "memory_level", return_value=1),
                        patch.object(offload_host, "cpu_busy", return_value=10.0),
                        patch.object(offload_host, "cpu_use", side_effect=lambda pids: {pid: 1.5 for pid in pids})):
            self.enterContext(patcher)

    def read(self):
        return offload_host.admissions_now()

    def refused(self, label="later", **options):
        """Why a request that asks once now is refused."""
        with patch.dict(os.environ), contextlib.redirect_stderr(StringIO()):
            os.environ.pop(resources.TOKEN, None)
            with self.assertRaises(TimeoutError) as raised:
                with resources.Admission(label, timeout=0, **options): self.fail("admitted")
        return str(raised.exception)

    def line(self, label):
        """What `qk admissions now` says of label."""
        found, = [line for line in resources.now_lines({"hosts": [{"name": "this Mac", **self.read()}]})
                  if line.startswith(f"    {label}: ")]
        return found

    def logged(self, label, event="admitted"):
        entries, unreadable = resources.read_log()
        self.assertEqual(unreadable, 0)
        return [entry for entry in entries if (entry["label"], entry["event"]) == (label, event)][-1]

    def test_each_source_is_recorded_and_said_apart_from_the_foreground(self):
        for asked, kind, (source, width), words in ASKED:
            for foreground in (False, True):
                with self.subTest(source=source, foreground=foreground), contextlib.redirect_stderr(StringIO()), \
                        patch.dict(os.environ, {"HEAVY_QUIET_SECONDS": "0"}), \
                        resources.Admission("bench", timeout=0, foreground=foreground, **asked):
                    recorded = {"slotSource": source, "askedWidth": width, "foreground": foreground}
                    holder, = self.read()["holders"]
                    self.assertEqual({key: holder[key] for key in recorded}, recorded)
                    entry = self.logged("bench")
                    self.assertEqual({key: entry.get(key) for key in recorded}, recorded)
                    self.assertIn(f"bench: {kind} ({words}){' with the foreground' if foreground else ''}, ",
                                  self.line("bench"))
                    said = f"bench ({words}{', and ' + FOREGROUND if foreground else ''})"
                    self.assertIn(f"holding the host: {said};", self.refused())
                    # What another Mac is told of this one, before it sends work here.
                    self.assertTrue(remote.spare(offload_host.capacity(), "studio").endswith(f": {said}"))

    def test_a_request_that_waits_for_the_whole_mac_says_why_it_needs_it(self):
        with contextlib.redirect_stderr(StringIO()), resources.Admission("build", timeout=0):
            for asked, _kind, (source, width), words in ASKED:
                with self.subTest(source=source):
                    self.assertRegex(self.refused(**asked), f"is busy; {re.escape(words)}[;)]")
                    self.assertIn(f"is busy; {words}; {FOREGROUND};", self.refused("both", foreground=True, **asked) + ";")
                    entry = self.logged("both", "withdrawn")
                    self.assertEqual((entry["slotSource"], entry.get("askedWidth"), entry["foreground"]),
                                     (source, width, True))
            # Nor does placement call a width a lane's own "wholeHost".
            self.assertIn("is busy; its configured width of 5 reaches the Mac's slot limit",
                          remote.spare(offload_host.capacity(), "studio", width=5))
            self.assertNotIn("configured", remote.spare(offload_host.capacity(), "studio", whole_host=True))

    def test_a_request_queued_ahead_is_named_with_its_source(self):
        for asked, kind, _recorded, words in ASKED:
            with self.subTest(words=words), contextlib.redirect_stderr(StringIO()), \
                    resources.Admission("build", timeout=0):
                place = resources.Place()
                try:
                    self.refused("bench", place=place, foreground=True, **asked)
                    said = f"bench ({words}, and {FOREGROUND})"
                    behind = self.refused()
                    self.assertIn(f"queued ahead of it: {said}", behind)
                    waiter, = self.read()["waiters"]
                    self.assertEqual((waiter["slotSource"], waiter["foreground"]), (_recorded[0], True))
                    self.assertIn(f"bench: {kind} ({words}) with ", self.line("bench"))
                    self.assertIn(said, remote.spare(offload_host.capacity(), "studio"))
                    # A list with no room for the whole reason still names what is ahead, without the parenthesis.
                    reason = behind.partition(": ")[2]
                    self.assertTrue(resources.waiting_brief(reason).endswith("queued ahead of it: bench"), reason)
                finally: place.leave()

    def test_foreground_work_alone_shares_the_mac_with_a_background_gate(self):
        for gate in ({}, {"width": 2}):
            with self.subTest(gate=gate), contextlib.redirect_stderr(StringIO()), \
                    resources.Admission("gate", timeout=0, **gate), patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with resources.Admission("voiceover", timeout=0, foreground=True) as admission:
                    self.assertEqual((len(admission.descriptors), admission.ordinary), (1, True))
                    found = {holder["label"]: holder for holder in self.read()["holders"]}
                    self.assertEqual({label: (one["slotSource"], one["foreground"], one["wholeHost"], one["exclusive"])
                                      for label, one in found.items()},
                                     {"gate": (None, False, False, False), "voiceover": (None, True, False, False)})
                    self.assertIn("voiceover: heavy with the foreground, slot ", self.line("voiceover"))
                    self.assertNotIn("foreground", self.line("gate"))
                    self.assertEqual((self.logged("voiceover")["foreground"], "slotSource" in self.logged("voiceover")),
                                     (True, False))

    def test_the_foreground_changes_no_admission(self):
        for held in ({}, {"width": 2}, {"whole_host": True}, {"exclusive": True}):
            for asked in ({}, {"width": 2}, {"width": 3}, {"whole_host": True}, {"exclusive": True}):
                outcomes = []
                for foreground in (False, True):
                    with contextlib.redirect_stderr(StringIO()), patch.dict(os.environ, {"HEAVY_QUIET_SECONDS": "0"}), \
                            resources.Admission("held", timeout=0, **held):
                        os.environ.pop(resources.TOKEN)
                        try:
                            with resources.Admission("asked", timeout=0, foreground=foreground, **asked) as admission:
                                outcomes.append([slot for slot, _fd in admission.descriptors])
                        except TimeoutError: outcomes.append(self.logged("asked", "withdrawn")["wait"]["refusals"])
                with self.subTest(held=held, asked=asked): self.assertEqual(outcomes[0], outcomes[1])

    def test_a_record_that_names_no_known_source_leaves_it_unknown(self):
        """An older toolkit's record has none of the fields; a newer one's, or a damaged one's, may name what this version
        does not know. Each shows what is held, and nothing is guessed or refused."""
        for fields in ({}, {"slotSource": "aLaterReason", "askedWidth": 9}, {"slotSource": 7, "askedWidth": "x", "foreground": "x"},
                       {"slotSource": ["exclusiveOption"], "foreground": None}):
            for kind, asked in (("exclusive", {"exclusive": True}), ("whole-host", {"whole_host": True})):
                with self.subTest(fields=fields, kind=kind), contextlib.redirect_stderr(StringIO()), \
                        patch.dict(os.environ, {"HEAVY_QUIET_SECONDS": "0"}), \
                        resources.Admission("bench", timeout=0, **asked) as admission:
                    # The entry as the other version would have written it.
                    guard = json.loads(admission.guard.read_text())
                    entry = guard["owners"][admission.identity]
                    for name in ("slotSource", "askedWidth", "foreground"): entry.pop(name, None)
                    entry.update(fields)
                    admission.guard.write_text(json.dumps(guard))
                    holder, = self.read()["holders"]
                    self.assertIsNone(holder["foreground"])
                    self.assertIn(f"bench: {kind} (source unknown), ", self.line("bench"))
                    reading = offload_host.capacity()
                    self.assertTrue(remote.spare(reading, "studio").endswith(": bench"))
                    # An older Mac's reading has no sources at all.
                    del reading["sources"]
                    self.assertTrue(remote.spare(reading, "studio").endswith(": bench"))
                    self.assertIn("holding the host: bench;", self.refused())

    def test_a_width_that_a_vms_profile_costs_is_not_called_the_lanes(self):
        for lane, vm, source, width in ((2, 3, "environmentWidth", 3), (3, 1, "laneWidth", 3), (1, 2, None, None)):
            with self.subTest(lane=lane, vm=vm):
                recorded = resources.Admission("guest", width=lane, environment=types.SimpleNamespace(width=vm)).recorded_source
                self.assertEqual((recorded.get("slotSource"), recorded.get("askedWidth")), (source, width))

    def test_an_older_toolkit_reads_past_the_fields(self):
        """Admission refuses a guard whose known fields have a wrong type, so these are in neither list."""
        self.assertFalse({"slotSource", "askedWidth", "foreground"} & {*resources.FIELDS, *resources.LATER})

    def test_the_log_summary_counts_sources_and_the_foreground(self):
        def line(identity, **fields):
            return {"time": datetime.now(timezone.utc), "event": "admitted", "identity": identity, "pid": 1,
                    "label": "bench", "kind": "exclusive", "waited": 0, **fields}
        old = line("a")
        self.assertNotIn("asked for", "\n".join(resources.summarize([old])))
        found = resources.summarize([old, line("b", slotSource="exclusiveOption", foreground=True),
                                     line("c", slotSource="exclusiveLane"), line("d", slotSource="aLaterReason"),
                                     line("e", kind="heavy", wholeHost=True, slotSource="laneWidth", askedWidth=5),
                                     line("f", kind="heavy", foreground=True)])
        self.assertIn("exclusive: 4 admitted; whole Mac asked for by unrecorded 2, `--exclusive` 1, exclusive lane 1; "
                      "1 asked for the foreground; waited", found[0])
        self.assertIn("heavy: 2 admitted; whole Mac asked for by lane width at the slot limit 1; 1 asked for the "
                      "foreground; waited", found[2])


if __name__ == "__main__":
    unittest.main()
