"""Slot guarantees, host limits and the readings that determine spare capacity."""
import contextlib
from io import StringIO
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from host_isolation import stretched
from queuekeeper import config, resources
from test_support.admission import AdmissionCase, mine


class SlotTests(AdmissionCase):
    def test_private_command_tmpdirs_do_not_create_separate_host_budgets(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = dict(os.environ)
            environment.pop("HEAVY_SLOT_DIR", None)
            command = [sys.executable, "-c", "from queuekeeper.resources import slot_directory; print(slot_directory())"]
            environment["PYTHONPATH"] = str(config.TOOLKIT_ROOT / "src/python")
            outputs = []
            for name in ["first", "second"]:
                folder = Path(directory) / name
                folder.mkdir()
                result = subprocess.check_output(command, text=True, env={**environment, "TMPDIR": str(folder)})
                outputs.append(result.strip())
            self.assertEqual(outputs[0], outputs[1])

    def test_spare_capacity_admits_jobs_beyond_the_guaranteed_slots_up_to_the_maximum(self):
        self.hold(0, 1)
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        with patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()):
            with resources.Admission("extra", timeout=0) as admitted:
                self.assertEqual([slot for slot, _fd in admitted.descriptors], [2])
            self.hold(2)
            with self.assertRaisesRegex(TimeoutError, "so is every slot up to HEAVY_SLOTS_MAX=3"):
                with resources.Admission("beyond", timeout=0): pass

    def test_a_whole_host_lane_takes_every_guaranteed_slot_and_no_lighter_lane_shares_it(self):
        """historical issue 168: two whole-host lanes never run on one Mac at once; #196: while one runs, no
        lighter heavy lane is admitted beside it, not even beyond the guaranteed slots while the load shows spare
        capacity, and it is admitted once the lane ends; exclusive work is unchanged."""
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        quiet = lambda: contextlib.ExitStack()
        with contextlib.redirect_stderr(StringIO()), resources.Admission("gate", whole_host=True, timeout=0) as gate:
            self.assertEqual([slot for slot, _fd in gate.descriptors], [0, 1])
            self.assertTrue(gate.whole_host)
            token = json.loads(os.environ[resources.TOKEN])
            self.assertEqual((token["wholeHost"], token["exclusive"], token["model"]), (True, False, False))
            owners = json.loads(gate.guard.read_text())["owners"]
            self.assertEqual((owners[gate.identity]["wholeHost"], owners[gate.identity]["exclusive"]), (True, False))
            # Nested work reuses it, whole-host or not.
            with resources.Admission("nested", timeout=0) as nested: self.assertTrue(nested.reused)
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "a whole-host lane needs every guaranteed slot \\(HEAVY_SLOTS=2\\) "
                                                          "free, and 2 are busy"):
                    with resources.Admission("second gate", whole_host=True, timeout=0): pass
                with self.assertRaisesRegex(TimeoutError, re.escape(f"exclusive work needs every slot up to "
                                                                    f"{mine('HEAVY_SLOTS_MAX=3')} free, and 2 are busy")):
                    with resources.Admission("timed", exclusive=True, timeout=0): pass
                # A lighter heavy lane is refused beside it, even with a slot beyond the guaranteed ones free and the
                # host showing spare capacity: the lane's load dips between its phases (#196).
                with patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), \
                        patch.object(resources, "memory_level", return_value=1):
                    with self.assertRaisesRegex(TimeoutError, "it waits behind a whole-host lane holding the host: gate"):
                        with resources.Admission("tests", timeout=0): self.fail("admitted beside a whole-host lane")
                # And refused alike while the host shows no spare capacity.
                with patch.object(resources, "cpu_busy", return_value=(90.0, 15.0)), \
                        patch.dict(os.environ, {"HEAVY_BUSY_LIMIT": "40"}):
                    with self.assertRaisesRegex(TimeoutError, "it waits behind a whole-host lane holding the host: gate"):
                        with resources.Admission("tests", timeout=0): pass
        # Once the lane ends, the lighter lane is admitted in a guaranteed slot.
        with contextlib.redirect_stderr(StringIO()), patch.dict(os.environ):
            os.environ.pop(resources.TOKEN, None)
            with resources.Admission("tests", timeout=0) as lighter:
                self.assertEqual([slot for slot, _fd in lighter.descriptors], [0])
                self.assertFalse(lighter.whole_host)
        # Its log line says it was whole-host; a heavy line says nothing of it.
        lines = [json.loads(line) for line in resources.log_path().read_text().splitlines()]
        admitted = [line for line in lines if line["event"] == "admitted"]
        self.assertEqual([(line["label"], line["kind"], line.get("wholeHost"), line["slots"]) for line in admitted],
                         [("gate", "heavy", True, [0, 1]), ("tests", "heavy", None, [0])])
        # Exclusive work holds every slot, whole-host or not: the flag adds nothing to it.
        with contextlib.redirect_stderr(StringIO()), resources.Admission("timed", exclusive=True, whole_host=True, timeout=0) \
                as timed:
            self.assertFalse(timed.whole_host)
            self.assertEqual([slot for slot, _fd in timed.descriptors], [0, 1, 2])
            self.assertNotIn("wholeHost", json.loads(timed.guard.read_text())["owners"][timed.identity])
        # One guaranteed slot busy keeps a whole-host lane out, while a lighter lane takes the other.
        self.hold(0)
        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(TimeoutError, "a whole-host lane needs every guaranteed slot \\(HEAVY_SLOTS=2\\) "
                                                      "free, and 1 is busy"):
                with resources.Admission("gate", whole_host=True, timeout=0): pass
            with resources.Admission("tests", timeout=0) as lighter:
                self.assertEqual([slot for slot, _fd in lighter.descriptors], [1])

    def test_the_capacity_reading_shows_the_slots_held_the_busy_limit_and_what_runs(self):
        """offload_host.capacity, which qk run reads on the Macs before it chooses one,
        agrees with admission: the limits admission reads, the slots it holds and the guard entries it writes."""
        from queuekeeper import offload_host
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        read = offload_host.capacity()
        self.assertEqual((read["slots"], read["slotsMax"], read["busy"], read["wholeHost"], read["exclusive"]),
                         (2, 3, [], [], []))
        self.assertEqual((read["busyLimit"], read["cpuBusy"]), (resources.busy_limit(), 10.0))
        self.assertIsInstance(read["load"], float)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("ExampleLibrary gate", whole_host=True, timeout=0):
            read = offload_host.capacity()
            self.assertEqual((read["busy"], read["wholeHost"], read["exclusive"]), ([0, 1], ["ExampleLibrary gate"], []))
            # The reading took no slot: the third is still free, though a heavy request is refused beside the
            # running whole-host lane (#196), as the reading says the Mac has no spare capacity.
            with patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), \
                    patch.object(resources, "memory_level", return_value=1), patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "it waits behind a whole-host lane holding the host: ExampleLibrary gate"):
                    with resources.Admission("tests", timeout=0): pass
                self.assertEqual(offload_host.capacity()["busy"], [0, 1])
        self.assertEqual(offload_host.capacity()["busy"], [])
        with contextlib.redirect_stderr(StringIO()), resources.Admission("timed run", exclusive=True, timeout=0):
            read = offload_host.capacity()
            self.assertEqual((read["busy"], read["wholeHost"], read["exclusive"]), ([0, 1, 2], [], ["timed run"]))
        # An entry whose process has ended is not running, whatever its slots' files say.
        guard = resources.guard_path(os.environ)
        guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"gone": {
            "pid": 2 ** 22 - 1, "start": "Tue Nov  4 00:00:00 2026", "label": "ended gate", "exclusive": False,
            "wholeHost": True}}}))
        self.assertEqual(offload_host.capacity()["wholeHost"], [])
        guard.unlink()
        # The limits come from the environment, the host's limits file or the defaults, as admission's do.
        resources.limits_path().write_text(json.dumps({"slots": 1, "slotsMax": 4, "busyLimit": 60,
                                                       "settleSeconds": 1}))
        for setting in [{}, {"HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "3", "HEAVY_BUSY_LIMIT": "70"}]:
            with self.subTest(setting), patch.dict(os.environ, setting):
                for name in ["HEAVY_SLOTS", "HEAVY_SLOTS_MAX"]:
                    if name not in setting: os.environ.pop(name)
                expected = resources.limits()
                read = offload_host.capacity()
                self.assertEqual((read["slots"], read["slotsMax"], read["busyLimit"], read["settle"]),
                                 (expected["slots"][0], expected["slotsMax"][0], expected["busyLimit"][0],
                                  expected["settleSeconds"][0]))
                self.assertEqual(offload_host.pressure()["busyLimit"], expected["busyLimit"][0])
        resources.limits_path().write_text("{")
        self.assertIn("is not JSON", offload_host.capacity()["error"])
        resources.limits_path().unlink()
        with patch.dict(os.environ, {"HEAVY_BUSY_LIMIT": "x"}):
            self.assertIn("HEAVY_BUSY_LIMIT=x is not a number", offload_host.capacity()["error"])
        # A settle time admission refuses, the reading refuses too.
        with patch.dict(os.environ, {"HEAVY_SETTLE_SECONDS": "-1"}):
            self.assertRaises(ValueError, resources.limits)
            self.assertIn("HEAVY_SETTLE_SECONDS at least 0", offload_host.capacity()["error"])
        # Answered as a request, from the file as a run sends it, not taken for a plan to run.
        done = subprocess.run([sys.executable, str(config.TOOLKIT_ROOT / "src/python/queuekeeper/offload_host.py"),
                               json.dumps({"capacity": True})], capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(json.loads(done.stdout.splitlines()[-1])),
                         {"slots", "slotsMax", "busy", "load", "cpuBusy", "busyLimit", "wholeHost", "wide", "exclusive", "kept", "keptAll",
                          "queuedExclusive", "sources", "sinceAdmission", "settle", "memory", "screen", "limitsFrom", "limitsFile",
                          "takes", "takesSet", "labels", "excludes", "settingsFile", "settingsIgnored"})

    def test_a_busy_cpu_memory_pressure_or_an_unsettled_admission_withholds_extra_slots(self):
        self.hold(0, 1)
        os.environ["HEAVY_BUSY_LIMIT"] = "40"
        cases = [(f"the CPU is 90% busy, at or above {mine('HEAVY_BUSY_LIMIT=40%')}", (90.0, 15.0), 1, "0"),
            ("memory pressure is level 2 (warning), not 1 (normal)", (10.0, 15.0), 2, "0"),
            ("s ago, within HEAVY_SETTLE_SECONDS=3600", (10.0, 15.0), 1, "3600"),
            # Samples that do not span a reading yet withhold it as settling, not as a busy CPU.
            ("the CPU has been read over 2s, short of the 5s a reading spans", (None, 2.0), 1, "0"),
            (f"the CPU's busy share, which {mine('HEAVY_BUSY_LIMIT=40%')} bounds, is unavailable", (None, None), 1, "0")]
        for reason, load, memory, settle in cases:
            with self.subTest(reason):
                os.environ["HEAVY_SETTLE_SECONDS"] = settle
                with patch.object(resources, "cpu_busy", return_value=load), patch.object(resources, "memory_level", return_value=memory), contextlib.redirect_stderr(StringIO()) as error:
                    with self.assertRaisesRegex(TimeoutError, re.escape(reason)):
                        with resources.Admission("blocked", timeout=0): pass
                self.assertIn(reason, error.getvalue())


class LimitTests(AdmissionCase):
    def test_adaptive_limits_default_to_the_host_and_reject_a_maximum_below_the_guarantee(self):
        os.environ.pop("HEAVY_SLOTS_MAX")
        self.assertEqual(resources.Admission("default").maximum, max(2, (os.cpu_count() or 1) // 2))
        os.environ["HEAVY_SLOTS_MAX"] = "1"
        with self.assertRaises(ValueError): resources.Admission("invalid")

    def write_limits(self, value):
        path = resources.limits_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return path

    def test_without_a_limits_file_admission_keeps_the_limits_it_had(self):
        for name in ["HEAVY_SLOTS", "HEAVY_SLOTS_MAX"]: os.environ.pop(name)
        self.assertEqual(resources.limits_path(), resources.slot_directory() / "admission-limits.json")
        self.assertFalse(resources.limits_path().exists())
        for cores in [10, 18, 4]:
            with self.subTest(cores=cores), patch.object(resources.os, "cpu_count", return_value=cores):
                admission = resources.Admission("default")
                self.assertEqual((admission.slots, admission.maximum, admission.busy_limit, admission.settle),
                                 (3, max(3, cores // 2), 90.0, 30.0))
                self.assertTrue(all(source.startswith("default") for _value, source in resources.limits().values()))
                # The reading placement takes of a Mac defaults as that Mac's admission does.
                from queuekeeper import offload_host
                self.assertEqual(offload_host.limits(), {key: value for key, (value, _source) in resources.limits().items()})

    def test_setup_gives_its_mac_a_cpu_limit_below_the_default_and_never_changes_one_that_is_set(self):
        # The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): 70% for the Mac setup runs on, and 90% as the
        # default, which a Mac added to the farm keeps. Until then the default was 75% and no command wrote the file.
        path = resources.limits_path()
        self.assertEqual(resources.busy_limit(), 90.0)
        self.assertEqual(resources.setup_limits(), (True, 70.0))
        self.assertEqual(json.loads(path.read_text()), {"busyLimit": 70})
        self.assertEqual(resources.limits()["busyLimit"], (70.0, str(path)))
        self.assertEqual(resources.setup_limits(), (False, 70.0))
        for text, limit in (('{"busyLimit": 90}', 90.0), ('{"slots": 2, "busyLimit": 12.5}', 12.5), ('{"busyLimit": 0}', 0.0)):
            with self.subTest(text):
                path.write_text(text)
                self.assertEqual(resources.setup_limits(), (False, limit))
                self.assertEqual(path.read_text(), text)
        # A file with other limits gains the one key, and keeps the others as they were written.
        path.write_text('{"slotsMax": {"perCore": 0.5}, "settleSeconds": 5}')
        self.assertEqual(resources.setup_limits(), (True, 70.0))
        self.assertEqual(json.loads(path.read_text()), {"slotsMax": {"perCore": 0.5}, "settleSeconds": 5, "busyLimit": 70})
        self.assertEqual(set(json.loads(path.read_text())) - set(resources.LIMIT_KEYS), set())
        # One admission cannot read is its owner's to fix, and is not replaced.
        for text in ("{", '{"loadLimit": 30}', '{"slots": 2.5}'):
            with self.subTest(text):
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, re.escape(str(path))): resources.setup_limits()
                self.assertEqual(path.read_text(), text)
        self.assertEqual([entry.name for entry in path.parent.iterdir() if entry.name.startswith(".")], [])

    def test_setup_leaves_a_limits_file_that_appears_while_it_writes(self):
        path = resources.limits_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        real_read, real_link = resources.host_limits, os.link

        def read_then_written(*arguments, **options):
            # The file is absent when setup checks it, and its owner writes one before setup reads it to add its key.
            found = real_read(*arguments, **options)
            if not path.exists(): path.write_text('{"busyLimit": 85}')
            return found
        with patch.object(resources, "host_limits", side_effect=read_then_written):
            self.assertEqual(resources.setup_limits(), (False, 85.0))
        self.assertEqual(path.read_text(), '{"busyLimit": 85}')
        path.unlink()

        def written_then_linked(source, target):
            # Or its owner writes one after setup read none, before setup's own is in place: a link never replaces.
            if not path.exists(): path.write_text('{"busyLimit": 80, "slots": 2}')
            return real_link(source, target)
        with patch.object(resources.os, "link", side_effect=written_then_linked):
            self.assertEqual(resources.setup_limits(), (False, 80.0))
        self.assertEqual(path.read_text(), '{"busyLimit": 80, "slots": 2}')
        self.assertEqual([entry.name for entry in path.parent.iterdir() if entry.name.startswith(".")], [])

    def test_a_hosts_limits_file_sets_its_limits_as_numbers_or_shares_of_the_cores(self):
        for name in ["HEAVY_SLOTS", "HEAVY_SLOTS_MAX"]: os.environ.pop(name)
        path = self.write_limits({"slots": {"perCore": 0.4}, "slotsMax": 6, "busyLimit": 90,
                                  "settleSeconds": 5})
        with patch.object(resources.os, "cpu_count", return_value=10):
            admission = resources.Admission("configured")
            self.assertEqual((admission.slots, admission.maximum, admission.busy_limit, admission.settle), (4, 6, 90.0, 5.0))
            self.assertEqual({key: source for key, (_value, source) in resources.limits().items()},
                             dict.fromkeys(resources.LIMIT_KEYS, str(path)))
            self.assertEqual(resources.busy_limit(), 90.0)
            # A share of the cores rounds a slot count down, never below one.
            self.write_limits({"slots": {"perCore": 0.01}, "slotsMax": {"perCore": 0.55}})
            self.assertEqual((resources.Admission("rounded").slots, resources.Admission("rounded").maximum), (1, 5))
            # Unset in the file, slotsMax defaults against the file's guaranteed slots.
            self.write_limits({"slots": 7})
            self.assertEqual(resources.Admission("floor").maximum, 7)

    def test_a_limits_environment_variable_overrides_the_hosts_file_for_its_process_alone(self):
        self.write_limits({"slots": 4, "slotsMax": 8, "busyLimit": 85})
        os.environ["HEAVY_BUSY_LIMIT"] = "60"
        found = resources.limits()
        self.assertEqual(found["slots"], (2, "HEAVY_SLOTS"))
        self.assertEqual(found["slotsMax"], (3, "HEAVY_SLOTS_MAX"))
        self.assertEqual(found["busyLimit"], (60.0, "HEAVY_BUSY_LIMIT"))
        self.assertEqual(found["settleSeconds"][0], 30.0)
        os.environ.pop("HEAVY_BUSY_LIMIT")
        self.assertEqual(resources.limits()["busyLimit"], (85.0, str(resources.limits_path())))

    def test_a_quoted_limit_says_it_is_the_macs_and_where_it_is_set(self):
        # On 2026-11-12 "at or above HEAVY_BUSY_LIMIT=70%" was read as a project's limit, when it was the Mac's, from
        # its limits file (vocaro/queuekeeper#29). Each source by its words, here and in another Mac's reading.
        os.environ.pop("HEAVY_SLOTS_MAX")
        path = self.write_limits({"busyLimit": 70})
        os.environ["HEAVY_BUSY_LIMIT"] = "60"
        said = resources.limits_words()
        self.assertEqual(said["busyLimit"], "HEAVY_BUSY_LIMIT=60% (this Mac's limit, set in the environment)")
        self.assertEqual(said["slotsMax"], f"HEAVY_SLOTS_MAX={resources.limits()['slotsMax'][0]} (this Mac's limit, "
                                           f"the default, since {path} does not set it)")
        os.environ.pop("HEAVY_BUSY_LIMIT")
        self.assertEqual(resources.limits_words()["busyLimit"],
                         f"HEAVY_BUSY_LIMIT=70% (this Mac's limit, set in {path})")
        with patch.object(resources, "cpu_busy", return_value=(76.0, 15.0)):
            self.assertEqual(resources.pressure(), ("cpu", f"the CPU is 76% busy, at or above HEAVY_BUSY_LIMIT=70% "
                                                           f"(this Mac's limit, set in {path})"))
        # Another Mac's reading says where it sets each limit, and the line names that Mac; an older toolkit's
        # reading does not say where, and the line says only whose the limit is.
        from queuekeeper import offload_host, remote
        os.environ.pop("HEAVY_SLOTS")
        reading = offload_host.capacity()
        self.assertEqual((reading["limitsFrom"]["busyLimit"], reading["limitsFrom"]["slots"], reading["limitsFile"]),
                         (str(path), "default", str(path)))
        self.assertEqual(remote.limit_words(reading, "busyLimit", 70.0, "worker"),
                         f"HEAVY_BUSY_LIMIT=70% (worker's limit, set in {path})")
        self.assertEqual(remote.limit_words(reading, "slots", 3, "worker"),
                         f"HEAVY_SLOTS=3 (worker's limit, the default, since {path} does not set it)")
        self.assertEqual(remote.limit_words({}, "slotsMax", 5, "worker"), "HEAVY_SLOTS_MAX=5 (worker's limit)")

    def test_a_limits_file_admission_cannot_read_refuses_admission_and_names_the_file(self):
        cases = {"not JSON": ("{slots: 4", "is not JSON"), "a list": ([4], "holds no JSON object"),
                 "an unknown key": ({"slot": 4}, "names slot, not one of slots"),
                 "a fractional slot count": ({"slots": 2.5}, "sets slots to 2.5"),
                 "a negative limit": ({"busyLimit": -1}, "sets busyLimit to -1"),
                 "a boolean": ({"settleSeconds": True}, "sets settleSeconds to true"),
                 "a text value": ({"busyLimit": "30"}, 'sets busyLimit to "30"'),
                 "a zero share": ({"busyLimit": {"perCore": 0}}, "sets busyLimit to"),
                 # The load average no longer judges, so a limit on it is no longer one admission reads.
                 "the former load limit": ({"loadLimit": 30}, "names loadLimit, not one of"),
                 "a share beside another key": ({"slots": {"perCore": 0.4, "max": 5}}, "sets slots to"),
                 "a maximum below the guarantee": ({"slotsMax": 1}, f"HEAVY_SLOTS_MAX=1 ({resources.limits_path()})")}
        os.environ.pop("HEAVY_SLOTS_MAX")
        os.environ.pop("HEAVY_SLOTS")
        for name, (value, reason) in cases.items():
            with self.subTest(name):
                path = self.write_limits(value)
                with self.assertRaisesRegex(ValueError, re.escape(reason)) as raised:
                    resources.Admission("refused")
                self.assertIn(str(path), str(raised.exception))
                output, error = StringIO(), StringIO()
                with contextlib.redirect_stderr(error):
                    status = resources.limits_main([], out=lambda line: output.write(line + "\n"))
                self.assertEqual((status, output.getvalue()), (2, ""))
                self.assertIn(reason, error.getvalue())
        # Positive control: the same path with a valid file admits.
        self.write_limits({"slots": 2, "slotsMax": 3})
        with resources.Admission("valid", timeout=0) as admitted: self.assertEqual(len(admitted.descriptors), 1)

    def test_the_files_busy_limit_opens_or_withholds_extra_slots_and_the_message_names_it(self):
        self.hold(0, 1)
        for limit, admitted in [(95, True), (40, False)]:
            with self.subTest(limit=limit):
                self.write_limits({"busyLimit": limit, "settleSeconds": 0})
                with patch.object(resources, "cpu_busy", return_value=(90.0, 15.0)), \
                        patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()):
                    if admitted:
                        with resources.Admission("extra", timeout=0) as admission:
                            self.assertEqual([slot for slot, _fd in admission.descriptors], [2])
                        self.assertIsNone(resources.pressure())
                    else:
                        with self.assertRaisesRegex(TimeoutError, re.escape(
                                "all 2 guaranteed slots are busy and the CPU is 90% busy, at or above "
                                + mine("HEAVY_BUSY_LIMIT=40%", f"set in {resources.limits_path()}"))):
                            with resources.Admission("blocked", timeout=0): pass
                        # The merge queue's settle test reads the same limit, quoted as this Mac's.
                        self.assertEqual(resources.pressure(), ("cpu", "the CPU is 90% busy, at or above HEAVY_BUSY_LIMIT=40% "
                                                                       f"(this Mac's limit, set in {resources.limits_path()})"))

    def test_the_files_guaranteed_slots_admit_under_the_cpu_limit_and_no_more(self):
        for name in ["HEAVY_SLOTS", "HEAVY_SLOTS_MAX"]: os.environ.pop(name)
        self.hold(0, 1)
        self.write_limits({"slots": 3, "slotsMax": 3})
        with patch.object(resources, "cpu_busy", return_value=(89.9, 15.0)), contextlib.redirect_stderr(StringIO()):
            with resources.Admission("third", timeout=0) as admission:
                self.assertEqual([slot for slot, _fd in admission.descriptors], [2])
            self.write_limits({"slots": 2, "slotsMax": 2})
            with self.assertRaisesRegex(TimeoutError, re.escape(
                    "all 2 guaranteed slots are busy and "
                    f"{mine('HEAVY_SLOTS_MAX=2', f'set in {resources.limits_path()}')} allows none")):
                with resources.Admission("refused", timeout=0): pass

    def test_over_its_cpu_limit_a_mac_admits_only_its_first_job(self):
        """The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): a Mac's CPU limit bounds every admission but the
        first. It reversed 2026-11-07's rule that a guaranteed slot admits at any reading."""
        path = self.write_limits({"busyLimit": 70, "settleSeconds": 0})
        over = ("the CPU is 92% busy, at or above " + mine("HEAVY_BUSY_LIMIT=70%", f"set in {path}")
                + ", and admitted work runs here: over its CPU limit a Mac admits only its first job")
        busy = lambda share: patch.object(resources, "cpu_busy", return_value=(share, 15.0))
        with busy(92.0), patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()):
            # Nothing admitted runs here, so one job is admitted whatever the CPU reads: load that never asks
            # admission can delay work, and never stop all of it.
            with resources.Admission("first", timeout=0) as first, patch.dict(os.environ):
                self.assertEqual([slot for slot, _fd in first.descriptors], [0])
                os.environ.pop(resources.TOKEN)
                # A second finds a guaranteed slot free, and the Mac over its limit with work running.
                with self.assertRaisesRegex(TimeoutError, re.escape(over)) as refused:
                    with resources.Admission("second", timeout=0): self.fail("admitted over the limit beside work")
                self.assertIn("Resource queue busy on", str(refused.exception))
                waited = resources.Admission("second", timeout=0)
                self.assertFalse(waited._attempt())
                self.assertEqual((waited.refusal, waited.waiting), ("cpu", over))
                self.assertEqual(waited.descriptors, [])
                waited._withdraw(TimeoutError())
                # A model run is held back the same way, and keeps neither a slot nor the model.
                with self.assertRaisesRegex(TimeoutError, re.escape(over)):
                    with resources.Admission("generate", model=True, timeout=0): pass
                with busy(10.0), resources.Admission("generate", model=True, timeout=0) as model:
                    self.assertIsNotNone(model.held_model)
                # At the limit is over it; under it, the slot opens; and a share that cannot be read, or spans too
                # little yet, refuses nothing, as before.
                with busy(70.0), self.assertRaisesRegex(TimeoutError, "the CPU is 70% busy, at or above "):
                    with resources.Admission("second", timeout=0): pass
                for share in ((69.9, 15.0), (None, None), (None, 2.0)):
                    with self.subTest(share=share), patch.object(resources, "cpu_busy", return_value=share):
                        with resources.Admission("second", timeout=0) as second:
                            self.assertEqual([slot for slot, _fd in second.descriptors], [1])
                        os.environ.pop(resources.TOKEN, None)
            os.environ.pop(resources.TOKEN, None)
            # A slot held with no guard entry, as by a caller of the old slot API, is work that runs here too.
            self.hold(1)
            with self.assertRaisesRegex(TimeoutError, re.escape(over)):
                with resources.Admission("beside an old holder", timeout=0): pass

    def test_a_whole_host_lane_waits_out_a_mac_over_its_limit_and_starts_on_one_with_nothing_admitted(self):
        self.write_limits({"busyLimit": 70, "settleSeconds": 0})
        with patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()):
            # Work beyond the guaranteed slots leaves them all free, but a whole-host lane runs alone, so it waits for
            # that work at any reading (vocaro/queuekeeper#536); until 2026-12-13 it waited only for the CPU here.
            directory = resources.slot_directory()
            directory.mkdir(parents=True, exist_ok=True)
            beyond = resources.take_slot(directory, 3, start=2)[1]
            for busy in (92.0, 50.0):
                with patch.object(resources, "cpu_busy", return_value=(busy, 15.0)):
                    with self.assertRaisesRegex(TimeoutError, "a whole-host lane runs alone"):
                        with resources.Admission("gate", whole_host=True, timeout=0): pass
            # Once it ends nothing admitted runs here, and the lane starts at any reading.
            os.close(beyond)
            with patch.object(resources, "cpu_busy", return_value=(92.0, 15.0)), patch.dict(os.environ):
                with resources.Admission("gate", whole_host=True, timeout=0) as gate:
                    self.assertEqual([slot for slot, _fd in gate.descriptors], [0, 1])

    def test_a_mac_with_nothing_admitted_starts_a_whole_host_lane_or_exclusive_work_at_any_reading(self):
        self.write_limits({"busyLimit": 70, "settleSeconds": 0})
        with patch.object(resources, "cpu_busy", return_value=(100.0, 15.0)), \
                patch.object(resources, "memory_level", return_value=4), contextlib.redirect_stderr(StringIO()):
            for need in ({"whole_host": True}, {"exclusive": True}, {}):
                with self.subTest(need=need), patch.dict(os.environ):
                    with resources.Admission("alone", timeout=0, **need) as alone:
                        self.assertTrue(alone.descriptors)

    def test_an_entry_recovery_left_whose_owner_ended_is_not_work_that_keeps_an_over_limit_mac_shut(self):
        # Counted as the slot it held, it must not also count as running work: over the limit it would then hold
        # every request back until someone removed it.
        self.write_limits({"busyLimit": 70, "settleSeconds": 0})
        request = resources.Admission("beside a stranded entry", timeout=0)
        state = {"vocaroEngineering": 1, "owners": {"dead": {"pid": 1, "start": "never", "label": "gone"}}}
        with patch.object(resources, "cpu_busy", return_value=(95.0, 15.0)):
            request.busy = resources.cpu_busy(request.directory)
            request.stranded = {"dead": (state["owners"]["dead"], "its processes could not be checked")}
            self.assertIsNone(request._over_limit(state))
            request.stranded = {}
            self.assertIn("admitted work runs here", request._over_limit(state))

    def test_eng_admissions_limits_prints_each_limit_and_its_source(self):
        path = self.write_limits({"busyLimit": 80})
        lines = []
        with patch.object(resources.os, "cpu_count", return_value=10):
            self.assertEqual(resources.limits_main([], out=lines.append), 0)
        self.assertEqual(lines, [f"10 cores; limits file {path}", "HEAVY_SLOTS=2  (slots; HEAVY_SLOTS)",
                                 "HEAVY_SLOTS_MAX=3  (slotsMax; HEAVY_SLOTS_MAX)", f"HEAVY_BUSY_LIMIT=80  (busyLimit; {path})",
                                 "HEAVY_SETTLE_SECONDS=30  (settleSeconds; default: 30)",
                                 # What the Mac takes, beside how much (vocaro/queuekeeper#211): every default here.
                                 "takes: whole-host gates yes (default), exclusive work yes (default), model runs yes "
                                 "(default), foreground work no (default); settings file "
                                 f"{Path(path).with_name('mac-settings.json')}", "labels: none"])


class MacSettingsTests(unittest.TestCase):
    """offload_host.mac_settings: a Mac's own settings for the work it takes, mac-settings.json beside its limits file
    (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): kinds of work and labels, and no lane's name."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.record = root / "device-handoff.json"
        self.env = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(root / "slots"), "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "2",
                                           "QUEUEKEEPER_GATE_LOCK_FILE": str(root / "gate"),
                                           "QUEUEKEEPER_DEVICE_RECORD": str(self.record)})
        self.env.start()
        self.addCleanup(self.env.stop)
        (root / "slots").mkdir()
        self.file = root / "slots" / "mac-settings.json"

    def test_a_mac_with_no_settings_takes_every_kind_but_foreground_work_and_has_no_label(self):
        from queuekeeper import offload_host
        self.assertEqual(offload_host.mac_settings(),
                         {"takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False}, "set": [],
                          "labels": [], "excludes": {"projects": {}, "toolchains": {}, "lanes": {}},
                          "keepRuntimes": {}, "file": str(self.file), "ignored": []})
        # The file is beside the limits file, and is another file: an older toolkit refuses a limits key it does not know.
        self.assertEqual(self.file.parent, resources.limits_path().parent)
        self.assertNotEqual(self.file, resources.limits_path())
        # Foreground work it takes only when its settings say so: a device record that defers physical devices to
        # another Mac's, which told such a Mac until 2026-11-17, says nothing of it.
        self.record.write_text(json.dumps({"devices": {}, offload_host.DEFERRED: "studio"}))
        self.assertIs(offload_host.mac_settings()["takes"]["foreground"], False)
        self.assertIs(offload_host.capacity()["takes"]["foreground"], False)

    def test_its_settings_say_the_kinds_it_takes_and_its_labels(self):
        from queuekeeper import offload_host
        self.file.write_text(json.dumps({"takes": {"wholeHost": False, "foreground": True},
                                         "labels": ["unity-license", "apple-m5-max", "unity-license"]}))
        found = offload_host.mac_settings()
        self.assertEqual(found["takes"], {"wholeHost": False, "exclusive": True, "model": True, "foreground": True})
        self.assertEqual((found["set"], found["labels"]), (["foreground", "wholeHost"], ["apple-m5-max", "unity-license"]))
        self.file.write_text(json.dumps({"takes": {"foreground": False}}))
        self.assertEqual(offload_host.mac_settings()["takes"]["foreground"], False)
        # The reading placement takes says the same, with where it is set.
        reading = offload_host.capacity()
        self.assertEqual((reading["takes"], reading["takesSet"], reading["labels"], reading["settingsFile"]),
                         ({"wholeHost": True, "exclusive": True, "model": True, "foreground": False}, ["foreground"], [],
                          str(self.file)))

    def test_a_key_this_toolkit_does_not_know_is_passed_over_and_named(self):
        from queuekeeper import offload_host
        self.file.write_text(json.dumps({"takes": {"model": False, "gpuWork": True}, "labels": ["a"], "devices": {}}))
        found = offload_host.mac_settings()
        self.assertEqual((found["takes"]["model"], found["ignored"]), (False, ["devices", "takes.gpuWork"]))
        # The reading another Mac takes of this one names them too, which `qk admissions usage` prints there
        # (vocaro/queuekeeper#224).
        reading = offload_host.capacity()
        self.assertNotIn("error", reading)
        self.assertEqual(reading["settingsIgnored"], ["devices", "takes.gpuWork"])

    def test_settings_that_cannot_be_read_stop_the_reading_rather_than_guess_what_the_mac_takes(self):
        from queuekeeper import offload_host
        for text, wrong in (("{", "is not JSON"), ("[]", "holds no JSON object"),
                            (json.dumps({"takes": ["wholeHost"]}), "gives takes as something other than an object"),
                            (json.dumps({"takes": {"wholeHost": "no"}}), 'sets takes.wholeHost to "no", not true or false'),
                            (json.dumps({"takes": {"model": 0}}), "sets takes.model to 0, not true or false"),
                            (json.dumps({"keepRuntimes": ["24B5110a"]}), "gives keepRuntimes as something other than"),
                            (json.dumps({"keepRuntimes": {"iOS 27.2": "why"}}), "gives keepRuntimes as something other"),
                            (json.dumps({"keepRuntimes": {"24B5110a": " "}}), "gives keepRuntimes as something other"),
                            (json.dumps({"labels": "gpu"}), "gives labels as something other than a list of labels"),
                            (json.dumps({"labels": ["Unity License"]}), "gives labels as something other than a list")):
            with self.subTest(text=text):
                self.file.write_text(text)
                with self.assertRaisesRegex(ValueError, f"Invalid Mac settings: {re.escape(str(self.file))} {re.escape(wrong)}"):
                    offload_host.mac_settings()
                self.assertIn(f"Invalid Mac settings: {self.file}", offload_host.capacity()["error"])

    def test_a_lane_says_the_labels_it_needs_and_names_no_mac(self):
        base = {"schemaVersion": 1, "name": "Project"}
        parse = lambda lanes: config.parse(json.dumps({**base, "lanes": lanes}))["lanes"]
        lanes = parse({"suite": {"command": ["true"], "resource": "heavy", "labels": ["unity-license", "gpu"]},
                       "docs": {"command": ["true"], "labels": ["gpu", "display"]},
                       "gate": {"parallel": ["suite", "docs"], "resource": "heavy", "labels": ["license"]}})
        self.assertEqual(config.needed_labels(lanes, "suite"), ("unity-license", "gpu"))
        # A group runs its lanes on one Mac, which needs what each of them needs.
        self.assertEqual(config.needed_labels(lanes, "gate"), ("license", "unity-license", "gpu", "display"))
        self.assertEqual(config.needed_labels(parse({"plain": {"command": ["true"]}}), "plain"), ())
        for wrong, said in (("gpu", "must be a non-empty list of labels"), ([], "must be a non-empty list of labels"),
                            (["Unity License"], "each lowercase words joined by hyphens"), (["gpu", "gpu"], "named once"),
                            ([7], "must be a non-empty list of labels")):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, f"suite.labels.*{said}"):
                parse({"suite": {"command": ["true"], "labels": wrong}})
        with self.assertRaisesRegex(ValueError, "suite.labels needs an admitted lane"):
            parse({"suite": {"command": ["true"], "resource": "self", "labels": ["gpu"]}})
        # A lane's label and a Mac's are spelled by one rule.
        from queuekeeper import offload_host
        self.assertEqual(config.LABEL.pattern, offload_host.LABEL.pattern)

    def test_the_projects_labels_are_the_default_of_each_admitted_lane_and_lanes_add_their_own(self):
        base = {"schemaVersion": 1, "name": "Project"}
        parse = lambda labels, lanes: config.parse(json.dumps({**base, **({} if labels is None else {"labels": labels}),
                                                               "lanes": lanes}))
        lanes = {"suite": {"command": ["true"], "resource": "heavy", "labels": ["gpu", "quarto"]},
                 "docs": {"command": ["true"]},
                 "script": {"command": ["true"], "resource": "self"},
                 "gate": {"parallel": ["suite", "docs"], "resource": "heavy"}}
        found = parse(["quarto", "tex"], lanes)
        self.assertEqual(found["labels"], ["quarto", "tex"])
        self.assertEqual(config.needed_labels(found["lanes"], "suite"), ("quarto", "tex", "gpu"))
        self.assertEqual(config.needed_labels(found["lanes"], "docs"), ("quarto", "tex"))
        self.assertEqual(config.needed_labels(found["lanes"], "gate"), ("quarto", "tex", "gpu"))
        # A self lane is not placed, so it takes none.
        self.assertEqual(config.needed_labels(found["lanes"], "script"), ())
        # A project without the key places as before.
        plain = parse(None, lanes)
        self.assertEqual(config.needed_labels(plain["lanes"], "docs"), ())
        self.assertEqual(config.needed_labels(plain["lanes"], "suite"), ("gpu", "quarto"))
        for wrong, said in (("gpu", "non-empty list of labels"), ([], "non-empty list of labels"),
                            (["Quarto"], "each lowercase words joined by hyphens"), (["tex", "tex"], "named once")):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, f"^labels must be.*{said}"):
                parse(wrong, lanes)

    def test_admissions_limits_prints_what_the_mac_takes_beside_how_much(self):
        self.file.write_text(json.dumps({"takes": {"wholeHost": False}, "labels": ["gpu"], "later": 1}))
        said = []
        self.assertEqual(resources.limits_main([], out=said.append), 0)
        self.assertIn(f"takes: whole-host gates no (set), exclusive work yes (default), model runs yes (default), "
                      f"foreground work no (default); settings file {self.file}", said)
        self.assertIn("labels: gpu", said)
        self.assertIn("ignored: later, which this toolkit does not know", said)
        self.file.write_text("{")
        with contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(resources.limits_main([], out=said.append), 2)
        self.assertIn("Invalid Mac settings", error.getvalue())


class CpuBusyTests(unittest.TestCase):
    """The CPU's busy share, which judges the slots beyond the guaranteed ones in place of the load average
    (historical issue 200): read from the kernel's ticks against samples every process keeps in the slot directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.clock, self.slept = [1000.0], []
        # user, system, idle, nice; each step adds the ticks of one second at the busy share it names.
        self.counters = [0, 0, 0, 0]

    def run_for(self, seconds, busy):
        """Let seconds pass at busy percent, a hundred ticks a second."""
        ticks = 100 * seconds
        self.counters[0] += round(ticks * busy / 100)
        self.counters[2] += ticks - round(ticks * busy / 100)
        self.clock[0] += seconds

    def read(self, wait=False, ticks=None):
        def sleep(seconds):
            self.slept.append(seconds)
            self.run_for(seconds, 50)
        return resources.cpu_busy(self.directory, wait=wait, ticks=ticks or (lambda: list(self.counters)),
                                  now=lambda: self.clock[0], sleep=sleep)

    def test_a_reading_spans_the_window_from_samples_other_readings_kept(self):
        # The first reading has nothing to read against, and says how long the samples span: none yet.
        self.assertEqual(self.read(), (None, 0.0))
        self.run_for(3, 90)
        # Short of BUSY_MINIMUM it still has none, and says how long it has read.
        self.assertEqual(self.read(), (None, 3.0))
        self.run_for(3, 30)
        # Past BUSY_MINIMUM, the oldest sample: 90% for 3s and 30% for 3s.
        self.assertEqual(self.read(), (60.0, 6.0))
        # Past BUSY_WINDOW, the youngest sample at least that old: the 30s at 20% alone, not the early 90%.
        for _ in range(30):
            self.run_for(1, 20)
            self.read()
        busy, seconds = self.read()
        self.assertEqual((busy, seconds), (20.0, 15.0))
        self.assertEqual(self.slept, [])
        # Samples beyond BUSY_KEEP are dropped, so the file stays small.
        self.run_for(int(resources.BUSY_KEEP) + 1, 0)
        self.assertEqual(self.read(), (None, 0.0))
        self.assertEqual(len(json.loads((self.directory / resources.CPU_SAMPLES).read_text())), 1)

    def test_a_one_off_reading_waits_for_its_own_only_when_no_sample_spans_one(self):
        self.assertEqual(self.read(wait=True), (50.0, resources.BUSY_QUICK))
        self.assertEqual(self.slept, [resources.BUSY_QUICK])
        # Negative control: with a sample old enough it waits for nothing, and reads from that sample: 2s at 50%
        # and 10s at 80%.
        self.run_for(10, 80)
        self.assertEqual(self.read(wait=True), (75.0, 12.0))
        self.assertEqual(self.slept, [resources.BUSY_QUICK])

    def test_ticks_that_cannot_be_read_and_a_file_that_cannot_be_read(self):
        self.assertEqual(self.read(ticks=lambda: None), (None, None))
        self.assertEqual(self.read(wait=True, ticks=lambda: None), (None, None))
        # A damaged samples file is set aside, not trusted, and the next readings rebuild it.
        (self.directory / resources.CPU_SAMPLES).write_text("{")
        self.assertEqual(self.read(), (None, 0.0))
        (self.directory / resources.CPU_SAMPLES).write_text(json.dumps([["x", 1, 2, 3, 4], [999.0, 1, 2], True]))
        self.assertEqual(self.read(), (None, 0.0))
        self.run_for(6, 70)
        self.assertEqual(self.read()[0], 70.0)

    def test_the_share_counts_every_state_but_idle_and_survives_a_counter_wrapping(self):
        self.assertEqual(resources.busy_share([0, 0, 0, 0], [25, 25, 40, 10]), 60.0)
        self.assertIsNone(resources.busy_share([5, 5, 5, 5], [5, 5, 5, 5]))
        top = 1 << 32
        self.assertEqual(resources.busy_share([top - 10, 0, top - 10, 0], [10, 0, 10, 0]), 50.0)

    def test_offload_host_reads_the_samples_as_admission_does(self):
        from queuekeeper import offload_host
        self.assertEqual((offload_host.CPU_SAMPLES, offload_host.BUSY_WINDOW, offload_host.BUSY_MINIMUM,
                          offload_host.BUSY_QUICK, offload_host.BUSY_KEEP),
                         (resources.CPU_SAMPLES, resources.BUSY_WINDOW, resources.BUSY_MINIMUM, resources.BUSY_QUICK,
                          resources.BUSY_KEEP))
        self.read()
        self.run_for(10, 40)
        with patch.object(offload_host, "cpu_ticks", return_value=list(self.counters)), \
                patch.object(offload_host.time, "time", return_value=self.clock[0]), \
                patch.object(offload_host, "time", wraps=time,
                             **{"sleep.side_effect": AssertionError("waited with a sample to read")}):
            self.assertEqual(offload_host.cpu_busy(self.directory), 40.0)
        self.assertEqual(offload_host.busy_share([0, 0, 0, 0], [25, 25, 40, 10]), 60.0)

    @unittest.skipUnless(sys.platform == "darwin", "the kernel's ticks are read on macOS")
    def test_this_macs_ticks_are_read_and_rise(self):
        self.assert_ticks_rise(stretched(resources.BUSY_MINIMUM))
        # Negative control: ticks that never change fail it, at its bound, and do not wait past it.
        stuck = resources.cpu_ticks()
        began = time.monotonic()
        with patch.object(resources, "cpu_ticks", lambda: list(stuck)), self.assertRaises(AssertionError):
            self.assert_ticks_rise(0.2)
        self.assertLess(time.monotonic() - began, stretched(5))
        from queuekeeper import offload_host
        self.assertEqual(len(offload_host.cpu_ticks()), offload_host.CPU_STATES)

    def assert_ticks_rise(self, seconds):
        """The summed ticks rise within seconds. The kernel adds to them in steps, and at loads of 385 to 440 on
        18 cores two reads 0.2 s apart were equal (#237), so it polls until they rise, and fails at the bound."""
        first = resources.cpu_ticks()
        self.assertEqual(len(first), resources.CPU_STATES)
        deadline = time.monotonic() + seconds
        while sum(resources.cpu_ticks()) == sum(first) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreater(sum(resources.cpu_ticks()), sum(first))
