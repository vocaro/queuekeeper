"""readings: the Macs', the devices' and doctor's last readings, kept on disk so that any process can answer at once."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- isolates this module's host state as every test module's
from queuekeeper import merge_queue, readings

NOW = 1_800_000_000.0


class Readings(unittest.TestCase):
    def setUp(self):
        # Each test starts with nothing kept, in this process's namespace (host_isolation's HEAVY_SLOT_DIR).
        place = readings.path()
        place.unlink(missing_ok=True)
        self.addCleanup(place.unlink, missing_ok=True)

    def test_parallel_doctor_and_inventory_writes_keep_both_readings(self):
        from concurrent.futures import ThreadPoolExecutor
        hosts = [{"role": "here", "environmentView": {"state": "observed"}}]
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(readings.store_doctor, f"/repo{i}", [], NOW) for i in range(8)]
            jobs.append(pool.submit(readings.store_environments, hosts))
            for job in jobs: job.result()
        found = readings.kept()
        self.assertEqual(found["fleet"]["environmentHosts"], hosts)
        self.assertEqual(len(found["doctor"]), 8)

    def test_what_is_stored_is_kept_for_the_next_process_whole(self):
        self.assertEqual(readings.kept(), {})
        readings.store_fleet({"here": {"memory": "normal"}}, {"devices": []}, at=NOW)
        readings.store_doctor("/a", [{"signal": "held"}], at=NOW - 1)
        readings.store_doctor(Path("/b"), None, at=NOW - 2)
        found = readings.kept()
        self.assertEqual(found["fleet"], {"at": NOW, "detail": {"here": {"memory": "normal"}}, "devices": {"devices": []}})
        self.assertEqual((readings.doctor_of(found, "/a"), readings.doctor_of(found, Path("/b")), readings.doctor_of(found, "/c")),
                         ([{"signal": "held"}], None, None))
        self.assertEqual(list(readings.path().parent.glob("readings.json.*.tmp")), [])
        readings.path().write_text("not json")
        self.assertEqual(readings.kept(), {})

    def test_a_reading_is_started_apart_only_when_what_is_kept_is_old_and_none_runs(self):
        started = []
        self.assertEqual(readings.ask(["/a"], now=NOW, begin=started.append), {})
        self.assertEqual(started, [["/a"]])  # nothing kept
        readings.store_fleet({}, None, at=NOW - 10)
        readings.store_doctor("/a", [], at=NOW - 10)
        started.clear()
        readings.ask(["/a"], now=NOW, begin=started.append)
        self.assertEqual(started, [])  # both fresh
        readings.ask(["/a"], now=NOW + readings.FRESH, begin=started.append)
        self.assertEqual(started, [["/a"]])  # the Macs' old
        started.clear()
        readings.ask(["/a", "/b"], now=NOW, begin=started.append)
        self.assertEqual(started, [["/a", "/b"]])  # /b's doctor never read
        started.clear()
        with readings.lock() as got:
            self.assertTrue(got)
            readings.ask(["/a", "/b"], now=NOW, begin=started.append)
        self.assertEqual(started, [])  # one runs already
        readings.ask([], now=NOW + 10_000, begin=started.append)
        self.assertEqual(started, [])  # nothing to ask for

    def test_a_refresh_reads_what_is_old_keeps_it_and_runs_once_at_a_time(self):
        readings.store_doctor("/fresh", ["kept"], at=NOW - 10)
        with patch.object(readings, "read_detail", return_value={"here": {"memory": "normal"}}) as detail, \
                patch.object(readings, "read_devices", return_value={"devices": ["iPad"]}), \
                patch.object(merge_queue, "diagnose", return_value=([{"signal": "x"}], None)) as diagnose, \
                patch.object(readings.time, "time", return_value=NOW):
            with readings.lock():
                self.assertFalse(readings.refresh(["/old", "/fresh"], now=NOW))
            self.assertFalse(detail.called)
            self.assertTrue(readings.refresh(["/old", "/fresh"], now=NOW))
        found = readings.kept()
        self.assertEqual(found["fleet"], {"at": NOW, "detail": {"here": {"memory": "normal"}}, "devices": {"devices": ["iPad"]}})
        self.assertEqual((readings.doctor_of(found, "/old"), readings.doctor_of(found, "/fresh")), ([{"signal": "x"}], ["kept"]))
        diagnose.assert_called_once_with("/old")

    def test_a_failed_reading_is_kept_as_unread_and_does_not_stop_the_rest(self):
        with patch.object(readings, "read_detail", side_effect=OSError("ioreg")), \
                patch.object(readings, "read_devices", side_effect=RuntimeError("no provider")), \
                patch.object(merge_queue, "diagnose", side_effect=RuntimeError("git")):
            self.assertTrue(readings.refresh(["/a"], now=NOW))
        found = readings.kept()
        self.assertEqual((found["fleet"]["detail"], found["fleet"]["devices"], readings.doctor_of(found, "/a")),
                         (None, {"error": "no provider"}, None))

    def test_the_kept_macs_are_given_as_the_verdict_takes_them(self):
        self.assertIsNone(readings.for_health(None))
        self.assertIsNone(readings.for_health({"at": NOW, "detail": None}))
        with patch.object(readings.farm, "active", return_value=[]):
            self.assertEqual(readings.for_health({"at": NOW, "detail": {"here": {"memory": "normal"}}}),
                             [{"name": "this Mac", "reading": {"memory": "normal"}, "readAt": NOW}])

    def test_the_kept_readings_live_in_the_namespace_admission_uses(self):
        self.assertEqual(readings.path().parent, readings.offload_host.admission_directory())


if __name__ == "__main__":
    unittest.main()
