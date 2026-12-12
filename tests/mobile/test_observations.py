"""The devices' observations the dashboard and the health sign read are the core's own judgments: how the farm's Macs
reach each recorded device, as reach judges every Mac's reading with its declaration, and its reservation's condition,
as `qk devices status` reads it. No second reading of one Mac's listing."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import host_isolation  # noqa: F401
from queuekeeper import health
from queuekeeper_mobile import observations, platforms, reach

PHONE = "00000000-0000000000000001"
PAD = "00000000-0000000000000002"


class Recorded(platforms.Platform):
    """A platform whose physical devices are the tests' own, so that reach surveys them."""
    name = "recorded"

    def physical(self, identifier):
        return identifier in (PHONE, PAD, "00000000-0000000000000003")


def listing(udid, way, transport, kind="iPad", model="iPad Air 13-inch (M3)", **more):
    return {udid: {"way": way, "transport": transport, "kind": kind, "model": model, "name": None, **more}}


def seen(mac, state, way=None, transport=None, **more):
    return {"mac": mac, "state": state, "way": way, "transport": transport, "detail": "", **more}


class Connection(unittest.TestCase):
    def test_a_device_is_connected_when_any_mac_reaches_it_and_says_which(self):
        connection = observations.connection
        self.assertEqual(connection([seen("here", "unlisted"), seen("worker", "reached", "cable", "wired")]),
                         ("connected", "wired", "worker"))
        # This Mac first, when both reach it.
        self.assertEqual(connection([seen("here", "reached", "network", "localNetwork"), seen("worker", "reached", "cable", "wired")]),
                         ("connected", "localNetwork", "here"))
        # A platform's own unusable state, such as adb's unauthorized, makes a reached device unavailable.
        self.assertEqual(connection([seen("here", "reached", "cable", "usb", listed="unauthorized")])[0], "unavailable")
        self.assertEqual(connection([seen("here", "reached", "cable", "usb", listed="device")])[0], "connected")
        # Listed by a way its declaration does not list, or by none, is not reached.
        self.assertEqual(connection([seen("here", "other", "network", "localNetwork")]), ("undeclaredWay", "localNetwork", "here"))
        self.assertEqual(connection([seen("here", "other")])[0], "unavailable")
        # Unlisted by every Mac read is not detected; while a Mac was not read, it is not known.
        self.assertEqual(connection([seen("here", "unlisted"), seen("worker", "unlisted")])[0], "notDetected")
        self.assertEqual(connection([seen("here", "unlisted"), seen("worker", "unread")])[0], "unknown")


class ReadDevices(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "device-handoff.json"
        patcher = patch.object(platforms, "PLATFORMS", [Recorded()])
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, record, *found):
        with patch.object(observations.offload_host, "device_record_whole", return_value=record), \
                patch.object(observations.offload_host, "record_path", return_value=self.path):
            return observations.read_devices([{"readAt": 100.0 + at, **one} for at, one in enumerate(found)])

    def test_a_device_on_another_macs_cable_is_connected_there_as_devices_status_says(self):
        # The iPad was shown disconnected while `qk devices status` said reached: the row read one Mac's devicectl alone.
        record = {"devices": {"iPad": {"device": PAD, "state": "released"}, "iPhone": {"device": PHONE, "state": "released"}}}
        found = self.read(record, {"mac": "here", "devices": {}},
                          {"mac": "worker", "host": "worker", "devices": listing(PAD, "cable", "wired")})
        rows = {row["name"]: row for row in found["devices"]}
        self.assertEqual({key: rows["iPad"][key] for key in ("connection", "transport", "mac", "here", "kind", "model")},
                         {"connection": "connected", "transport": "wired", "mac": "worker", "here": False, "kind": "ipad",
                          "model": "iPad Air 13-inch (M3)"})
        self.assertEqual((rows["iPhone"]["connection"], rows["iPhone"]["kind"]), ("notDetected", "other"))
        self.assertEqual((found["checkedAt"], found["connectionError"], found["declaredError"]), (101.0, None, None))
        self.assertEqual(health.device_standing(rows["iPad"]), "good")

    def test_the_reservation_is_its_condition_as_devices_status_reads_it(self):
        record = {"devices": {
            "ended": {"device": PHONE, "state": "held", "ownerChatID": "session", "activeRun": True},
            "unproven": {"device": PAD, "state": "held", "uncertain": True},
            "free": {"device": "00000000-0000000000000003", "state": "released", "ownerChatID": "earlier"}}}
        rows = {row["name"]: row for row in self.read(record, {"mac": "here", "devices": {}})["devices"]}
        # A run recorded with no process to prove it runs ended holding the device: an orphan, which needs recovery.
        self.assertEqual({key: row["state"] for key, row in rows.items()}, {"ended": "orphan", "unproven": "uncertain", "free": "released"})
        self.assertEqual((rows["ended"]["owner"], rows["free"]["owner"]), ("session", None))
        self.assertEqual(health.device_standing(rows["ended"]), "warning")

    def test_a_declared_device_carries_its_absence_and_the_health_signs_list(self):
        record = {"devices": {"iPad": {"device": PAD, "state": "released"}},
                  reach.DECLARATIONS: {"iPad": {"reach": ["cable", "network"], "absent": "offline"}}}
        found = self.read(record, {"mac": "here", "devices": {}})
        row = found["devices"][0]
        self.assertEqual((row["absence"]["state"], row["absence"]["absent"]), ("settling", "offline"))
        self.assertEqual([(one["name"], one["state"]) for one in found["declared"]], [("iPad", "settling")])
        self.assertEqual(health.device_standing(row), "warning")
        reached = self.read(record, {"mac": "here", "devices": listing(PAD, "network", "localNetwork")})["devices"][0]
        self.assertEqual((reached["absence"]["state"], reached["connection"], reached["here"]), ("reached", "connected", True))

    def test_no_mac_read_leaves_every_connection_unknown_and_says_why(self):
        record = {"devices": {"iPad": {"device": PAD, "state": "held", "ownerChatID": "session"}}}
        found = self.read(record, {"mac": "here", "error": "devicectl exited 1"}, {"mac": "worker", "error": "ssh timed out"})
        self.assertEqual(found["connectionError"], "here: devicectl exited 1; worker: ssh timed out")
        self.assertEqual(found["devices"][0]["connection"], "unknown")
        self.assertEqual(found["devices"][0]["owner"], "session")
        # Not known is not bad: the row stands by its reservation alone.
        self.assertEqual(health.device_standing(found["devices"][0]), "reserved")

    def test_a_deferring_mac_reads_no_mac_and_a_broken_record_is_an_error(self):
        record = {"devices": {"iPad": {"device": PAD, "state": "released"}}, observations.offload_host.DEFERRED: "studio"}
        with patch.object(observations.offload_host, "device_record_whole", return_value=record), \
                patch.object(observations.reach, "readings") as read:
            found = observations.read_devices()
        read.assert_not_called()
        self.assertEqual((found["deferredTo"], found["devices"][0]["connection"]), ("studio", "unknown"))
        with patch.object(observations.offload_host, "device_record_whole", side_effect=ValueError("broken record")):
            self.assertEqual(observations.read_devices()["error"], "broken record")

    def test_only_physical_devices_are_rows(self):
        record = {"devices": {
            "iphone": {"device": PHONE, "state": "held", "ownerChatID": "session", "purpose": "release tests",
                       "expectedReleaseBy": "2026-11-14T10:00:00Z"},
            "AndroidPhone": {"device": "33041FDH2000QK", "physicalDevice": True, "state": "held"},
            "emulator": {"device": "avd:Pool_1", "state": "held"},
            "simulator": {"device": "00000000-0000-0000-0000-000000000003", "state": "held"},
            "mac-foreground": {"state": "held"}}, "queues": {"iphone": [{"owner": "next"}]}}
        rows = {row["name"]: row for row in self.read(record, {"mac": "here", "devices": {}})["devices"]}
        self.assertEqual(set(rows), {"AndroidPhone", "iphone"})
        self.assertEqual((rows["iphone"]["waiting"], rows["iphone"]["purpose"]), (1, "release tests"))
