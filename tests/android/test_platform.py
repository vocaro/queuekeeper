"""How the Android platform names, lists, silences and watches a device (queuekeeper_android.android_platform, adb,
device_notifications), read from recorded adb output with no device attached."""
import contextlib
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import remote
from queuekeeper_android import adb, android_platform, device_notifications, sdk, settings
from queuekeeper_mobile import devices, observations, platforms, reach

PIXEL = "33041FDH2000QK"
LISTING = """List of devices attached
33041FDH2000QK         device usb:1-1 product:shiba model:Pixel_8 device:shiba transport_id:3
emulator-5554          device product:sdk_gphone64_arm64 model:sdk_gphone64_arm64 device:emu64a transport_id:1
192.168.1.20:5555      device product:tangorpro model:Pixel_Tablet device:tangorpro transport_id:4
adb-R58M12ABCDE-x7Yz1Q._adb-tls-connect._tcp device product:a54 model:SM_A546E device:a54x transport_id:5
R3CT40ABCDE            unauthorized usb:1-2 transport_id:6
"""


# What a Xiaomi 14T (HyperOS 1.0, Android 14) on a cable printed on 2026-12-09, and the lines its event log gave
# for a notification posted by `adb shell cmd notification post` with Do Not Disturb off and then on
# (vocaro/queuekeeper#243). Neither is rewritten: the serial is 16 letters and digits, the model is a number, and an
# alert's key is userid|package|id|tag|uid.
XIAOMI = "497PMREUA6IJKFJ7"
XIAOMI_LISTING = """List of devices attached
497PMREUA6IJKFJ7       device usb:17825792X product:degas_eea model:2406APNFAG device:degas transport_id:1

"""
XIAOMI_EVENTS = """--------- beginning of events
1796802430.980  2111  2111 I notification_enqueue: [2000,17112,com.android.shell,2020,qk243alertA,0,Notification(channel=shell_cmd shortcut=null contentView=null vibrate=null sound=null defaults=0x0 flags=0x0 color=0x00000000 vis=PRIVATE),0]
1796802431.214  2111  2111 I notification_autogrouped: 0|com.android.shell|2020|qk243alertA|2000
1796802431.216  2111  2581 I notification_adjusted: [0|com.android.shell|2020|qk243alertA|2000,key_group_key,ranker_group]
1796802431.327  2111  3405 I notification_alert: [0|com.android.shell|2020|qk243alertA|2000,1,0,0]
1796802314.072  2111  2111 I notification_cancel_all: [1000,2111,com.miui.analytics,0,0,0,5,NULL]
1796802310.565  2111  6586 I notification_panel_hidden: 
"""
# What a Redmi 14C (HyperOS 3.0, Android 16) on a cable logged on 2026-12-09 for one `adb shell cmd notification post`
# with Do Not Disturb on (priority only) and the phone showing no banner: the notification's enqueue, the enqueue of
# the summary the system posts over an automatic group, and an alert for each with every flag 0.
REDMI = "4X49XSTCP75L7LSK"
REDMI_LISTING = """List of devices attached
4X49XSTCP75L7LSK       device usb:17825792X product:lake_eea model:2409BRN2CY device:lake transport_id:2

"""
REDMI_EVENTS = """--------- beginning of events
1796877591.520  1669  1669 I notification_enqueue: [2000,14860,com.android.shell,2020,qk243e,0,Notification(channel=shell_cmd shortcut=null contentView=null vibrate=null sound=null defaults=0 flags=0 color=0x00000000 vis=PRIVATE focusType=null),0,1]
1796877591.748  1669  1669 I notification_enqueue: [2000,14251,com.android.shell,0,0|com.android.shell|g:Aggregate_AlertingSection,0,Notification(channel=shell_cmd shortcut=null contentView=null vibrate=null sound=null defaults=0 flags=LOCAL_ONLY|GROUP_SUMMARY|AUTOGROUP_SUMMARY|SILENT color=0x00000000 groupKey=0|com.android.shell|g:Aggregate_AlertingSection vis=PRIVATE focusType=null),1,0]
1796877592.110  1669  2355 I notification_alert: [0|com.android.shell|2020|qk243e|2000,0,0,0,0,512]
1796877592.273  1669  3875 I notification_alert: [0|com.android.shell|0|0|com.android.shell|g:Aggregate_AlertingSection|2000|0|com.android.shell|g:Aggregate_AlertingSection,0,0,0,0,512]
"""


def later(minutes=30):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


class AdbServer(unittest.TestCase):
    def test_the_shared_server_starts_outside_the_callers_worktree_in_its_own_session(self):
        with patch.object(sdk, "tool", return_value="/sdk/platform-tools/adb"), patch.object(sdk, "environment", return_value={}), \
                patch.object(subprocess, "Popen") as spawn:
            spawn.return_value.wait.return_value = 0
            self.assertTrue(adb.start_server())
        self.assertEqual(spawn.call_args.args[0], ["/sdk/platform-tools/adb", "start-server"])
        self.assertEqual(spawn.call_args.kwargs["cwd"], "/")
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])


class Names(unittest.TestCase):
    def test_a_serial_says_whether_it_is_a_cable_s_the_network_s_or_an_emulator_s(self):
        listed = adb.listed(LISTING)
        self.assertEqual({serial: device["way"] for serial, device in listed.items()}, {
            PIXEL: "cable", "emulator-5554": "emulator", "192.168.1.20:5555": "network",
            "adb-R58M12ABCDE-x7Yz1Q._adb-tls-connect._tcp": "network", "R3CT40ABCDE": "cable"})
        self.assertEqual(listed[PIXEL]["model"], "Pixel_8")
        self.assertEqual(adb.emulator_port("emulator-5556"), 5556)
        self.assertEqual(adb.hardware_serial("adb-R58M12ABCDE-x7Yz1Q._adb-tls-connect._tcp"), "R58M12ABCDE")
        self.assertIsNone(adb.hardware_serial("192.168.1.20:5555"))

    def test_a_physical_device_is_never_an_emulator_a_word_or_an_iphone_s_udid(self):
        physical = android_platform.physical
        for serial in (PIXEL, "192.168.1.20:5555", "adb-R58M12ABCDE-x7Yz1Q._adb-tls-connect._tcp", "ce0317131a4c1c1f05"):
            self.assertTrue(physical(serial), serial)
        for word in ("emulator-5554", "iPhone", "AndroidPhone", "a" * 40, "00008130-001A2C3E0C38001C", "", None):
            self.assertFalse(physical(word), word)
        self.assertTrue(android_platform.PLATFORM.virtual("avd:Pool_Pixel_8_API_36_1"))
        self.assertIs(platforms.of(PIXEL), android_platform.PLATFORM)

    def test_a_xiaomi_phone_s_serial_listing_and_model_are_read_as_a_cable_device(self):
        self.assertTrue(android_platform.physical(XIAOMI))
        found = android_platform.reached(XIAOMI_LISTING)
        self.assertEqual(found, {XIAOMI: {"way": "cable", "transport": "usb", "kind": "android",
                                          "model": "2406APNFAG", "name": "degas", "state": "device"}})
        self.assertEqual(adb.hardware_serial(XIAOMI), XIAOMI)
        with patch.object(adb, "devices", return_value=adb.listed(XIAOMI_LISTING)):
            self.assertIsNone(android_platform.PLATFORM.health(XIAOMI, "AndroidPhone"))
            self.assertIn("does not list", android_platform.PLATFORM.health("ZZZ9ABSENT0017", "AndroidTablet"))

    def test_a_phone_whose_serial_has_one_digit_is_physical_and_listed(self):
        # What a Redmi 13 (24040RN64Y, Android 16) on a cable printed on 2026-12-10: sixteen letters and one digit.
        # It was refused as a name, so it could not be reserved and no listing showed it.
        listing = ("List of devices attached\n"
                   "hawkbypjlvaev8oj       device usb:17825792X product:moon_eea model:24040RN64Y device:moon "
                   "transport_id:4\n")
        self.assertTrue(android_platform.physical("hawkbypjlvaev8oj"))
        self.assertEqual(list(android_platform.reached(listing)), ["hawkbypjlvaev8oj"])
        self.assertEqual(devices.canonical("hawkbypjlvaev8oj"), "hawkbypjlvaev8oj")
        # A name with one digit is written in two cases, and one with none is still no serial.
        for name in ("Pixel8Pro", "GalaxyS9Plus", "androidphone", "myoldphone"):
            self.assertFalse(android_platform.physical(name), name)

    def test_two_phones_on_cables_are_told_apart_by_their_serials(self):
        listing = XIAOMI_LISTING.rstrip("\n") + "\n" + REDMI_LISTING.split("\n", 1)[1]
        found = android_platform.reached(listing)
        self.assertEqual({serial: device["model"] for serial, device in found.items()},
                         {XIAOMI: "2406APNFAG", REDMI: "2409BRN2CY"})
        self.assertEqual(adb.hardware_serial(REDMI), REDMI)
        with patch.object(adb, "devices", return_value=adb.listed(listing)):
            self.assertIsNone(android_platform.PLATFORM.health(REDMI, "AndroidPhone"))

    def test_a_serial_keeps_its_case_in_the_record(self):
        self.assertEqual(devices.canonical("ce0317131a4c1c1f05"), "ce0317131a4c1c1f05")

    def test_the_listing_leaves_out_emulators_and_says_how_each_device_is_reached(self):
        found = android_platform.reached(LISTING)
        self.assertEqual(set(found), {PIXEL, "192.168.1.20:5555", "adb-R58M12ABCDE-x7Yz1Q._adb-tls-connect._tcp",
                                      "R3CT40ABCDE"})
        self.assertEqual((found[PIXEL]["way"], found[PIXEL]["model"]), ("cable", "Pixel 8"))
        self.assertEqual(found["R3CT40ABCDE"]["state"], "unauthorized")

    def test_this_mac_s_listing_is_read_from_the_tests_file_and_reaches_nothing_by_default(self):
        self.assertEqual(android_platform.PLATFORM.listing_here(), {})
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as listing:
            listing.write(LISTING)
            listing.flush()
            with patch.dict(os.environ, {android_platform.LISTING: listing.name}):
                self.assertIn(PIXEL, android_platform.PLATFORM.listing_here())
                # Reach takes an unauthorized device as reached, by the way adb lists it, and the Farm tab's row
                # (queuekeeper_mobile.observations) says it is unavailable from adb's own state.
                reading = {"mac": "here", "devices": android_platform.PLATFORM.listing_here()}
                seen = reach.seen_on("R3CT40ABCDE", reading)
                self.assertEqual((seen["state"], seen["listed"]), ("reached", "unauthorized"))
                self.assertEqual(observations.connection([seen])[0], "unavailable")

    def test_a_farm_mac_lists_devices_using_its_sdk_root_or_intel_homebrew_sdk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tool = root / "platform-tools/adb"
            tool.parent.mkdir()
            (root / "listing.txt").write_text(LISTING)
            host_isolation.executable(tool, '#!/bin/sh\n[ "$*" = "devices -l" ] && exec /bin/cat "${0%/*}/../listing.txt"\n')

            for intel_sdk in (False, True):
                with self.subTest(intel_sdk=intel_sdk):
                    empty = str(root / "absent")
                    defaults = {"$HOME/Library/Android/sdk": empty, sdk.DEFAULTS[1]: empty,
                                sdk.DEFAULTS[2]: folder if intel_sdk else empty}
                    environment = {"PATH": ""}
                    if not intel_sdk:
                        environment["ANDROID_SDK_ROOT"] = folder

                    def ssh(host, command, **options):
                        self.assertEqual(host, "farm-mac")
                        for default, path in defaults.items():
                            command = command.replace(default, path)
                        return subprocess.run(["/bin/sh", "-c", command], env=environment, **options)

                    with patch.object(remote, "ssh", side_effect=ssh):
                        self.assertEqual(android_platform.PLATFORM.listing_there("farm-mac"),
                                         android_platform.reached(LISTING))

    def test_health_names_a_device_adb_does_not_list_or_that_has_not_authorized_the_mac(self):
        health = android_platform.PLATFORM.health
        with patch.object(adb, "devices", return_value=adb.listed(LISTING)):
            self.assertIsNone(health(PIXEL, "AndroidPhone"))
            self.assertIn("not authorized", health("R3CT40ABCDE", "AndroidTablet"))
            self.assertIn("does not list", health("ZY2245ABCD", "AndroidPhone"))
        with patch.object(adb, "devices", side_effect=adb.Failed("no server")):
            self.assertIn("could not list", health(PIXEL, "AndroidPhone"))

    def test_the_owner_s_setup_is_refused_since_android_needs_none(self):
        with self.assertRaisesRegex(ValueError, "needs no setup"):
            android_platform.PLATFORM.setup("AndroidPhone", {})


class Failures(unittest.TestCase):
    # What a Xiaomi 14T answered to `settings put secure ...` before its owner allowed USB debugging (Security
    # settings): the cause on the first line, then the frames (2026-12-09).
    TRACE = ("Exception occurred while executing 'put':\n"
             "java.lang.SecurityException: Permission denial, must have one of: [android.permission.WRITE_SECURE_SETTINGS]\n"
             + "".join(f"\tat com.android.server.Frame{number}.method(Frame{number}.java:{number})\n" for number in range(40)))

    def test_a_failed_command_says_its_cause_which_a_trace_prints_first_and_how_it_ended(self):
        with tempfile.TemporaryDirectory() as folder:
            fake_adb = Path(folder) / "adb"
            host_isolation.executable(fake_adb, "#!/bin/sh\ncat >&2 <<'TRACE'\n" + self.TRACE + "TRACE\nexit 255\n")
            with patch.object(sdk, "tool", return_value=str(fake_adb)), self.assertRaises(adb.Failed) as raised:
                adb.shell(XIAOMI, "settings", "put", "secure", "enabled_accessibility_services", "x")
        message = str(raised.exception)
        self.assertIn("exited 255", message)
        self.assertIn("WRITE_SECURE_SETTINGS", message)
        self.assertIn("Frame39", message)
        self.assertLess(len(message), 700)

    def test_a_short_answer_is_kept_whole(self):
        self.assertEqual(adb.excerpt("  device offline \n"), "device offline")
        text = "x" * 500
        self.assertEqual(adb.excerpt(text), text)


class UnranRuns(unittest.TestCase):
    """`devices run` of a Gradle command whose connected tests could not be installed on the phone."""

    # What Android Gradle Plugin 9.5.3 printed on a Xiaomi 14T that refused the app's install, before `BUILD
    # SUCCESSFUL` and exit status 0 (2026-12-09).
    REFUSED = """> Task :app:connectedDebugAndroidTest
Running tests on devices: 2406APNFAG - 14

Failed to uninstall package com.queuekeeper.sample243. Output: Failure [DELETE_FAILED_INTERNAL_ERROR]
AndroidTestRunner failed on 497PMREUA6IJKFJ7
java.lang.RuntimeException: Failed to install APK app-debug.apk: Performing Streamed Install
 adb: failed to install app-debug.apk: Failure [INSTALL_FAILED_USER_RESTRICTED: Install canceled by user]
BUILD SUCCESSFUL in 27s
"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["QUEUEKEEPER_DEVICE_RECORD"].rsplit("/devices/", 1)[0])
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "record.json"
        self.record = devices.Record(path)
        quiet = type("Quiet", (), {"stop": lambda self: {"watched": True, "presented": 0, "transport": "adb"}})
        for patcher in (patch.dict(os.environ, {devices.OVERRIDE: str(path)}),
                        patch.object(device_notifications, "watch", lambda serial, own=(): quiet())):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.record.reserve("AndroidPhone", owner="a", revision=0, purpose="p", release_by=later(), device=PIXEL)

    def run_printing(self, text, status=0):
        script = f"import sys; sys.stdout.write({text!r}); raise SystemExit({status})"
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            code = devices.main(["run", "AndroidPhone", "--owner", "a", "--", sys.executable, "-c", script])
        return code, output.getvalue(), error.getvalue()

    def test_a_runner_that_could_not_install_the_tests_is_unmeasured_though_gradle_ends_in_success(self):
        code, output, error = self.run_printing(self.REFUSED)
        self.assertEqual(code, devices.UNMEASURED)
        self.assertIn("INSTALL_FAILED_USER_RESTRICTED", output)
        self.assertIn("devices: unmeasured: Gradle's AndroidTestRunner failed on 497PMREUA6IJKFJ7 before it ran a test",
                      error)

    def test_a_run_whose_runner_did_not_fail_keeps_its_status(self):
        self.assertEqual(self.run_printing("> Task :app:connectedDebugAndroidTest\nBUILD SUCCESSFUL in 41s\n")[0], 0)
        # A failure stays a failure, whatever else it printed.
        self.assertEqual(self.run_printing(self.REFUSED, status=1)[0], 1)

    def test_another_platform_reads_no_such_failure(self):
        self.assertIsNone(platforms.Platform().unran(self.REFUSED))
        self.assertIsNone(android_platform.PLATFORM.unran("AndroidTestRunner is fine\n"))


class DoNotDisturb(unittest.TestCase):
    """Do Not Disturb set and read back over adb, against a device that answers as Android 16's shell does."""

    def setUp(self):
        self.zen, self.commands = "0", []

        def shell(serial, *words, timeout=None, check=True):
            self.commands.append(words)
            if words[:3] == ("settings", "get", "global"): return self.zen
            if words[:3] == ("cmd", "notification", "set_dnd"):
                self.zen = {"off": "0", "priority": "1", "none": "2", "alarms": "3"}[words[3]]
                return ""
            raise AssertionError(words)
        patcher = patch.object(adb, "shell", shell)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["QUEUEKEEPER_DEVICE_RECORD"].rsplit("/devices/", 1)[0])
        self.addCleanup(self.temp.cleanup)
        self.record = devices.Record(Path(self.temp.name) / "record.json")

    def test_silencing_reads_the_mode_back_and_release_puts_back_the_one_found(self):
        entry = self.record.reserve("AndroidPhone", owner="a", revision=0, purpose="p", release_by=later(),
                                    device=PIXEL)
        said = []
        entry = devices.silence_notifications(self.record, "AndroidPhone", owner="a", revision=entry["revision"],
                                              said=said.append)
        self.assertEqual(self.zen, "1")
        notifications = entry["notifications"]
        self.assertEqual((notifications["silence"], notifications["confirmed"], notifications["before"]),
                         ("requested", True, "off"))
        self.assertIn("Do Not Disturb on, read back", devices._notification_state("AndroidPhone", entry))
        entry = devices.restore_notifications(self.record, "AndroidPhone", owner="a", revision=entry["revision"],
                                              said=said.append)
        self.assertEqual((self.zen, entry["notifications"]["restore"]), ("0", "done"))

    def test_retry_after_a_lost_silence_reply_keeps_the_original_restore_pending(self):
        entry = self.record.reserve("AndroidPhone", owner="a", revision=0, purpose="p", release_by=later(),
                                    device=PIXEL)
        shell = adb.shell

        def lose_silence_reply(serial, *words, **options):
            result = shell(serial, *words, **options)
            if words == ("cmd", "notification", "set_dnd", "priority"):
                raise adb.Failed("the adb reply was lost")
            return result

        with patch.object(adb, "shell", side_effect=lose_silence_reply):
            entry = devices.silence_notifications(self.record, "AndroidPhone", owner="a",
                                                  revision=entry["revision"], said=lambda text: None)
        self.assertEqual(self.zen, "1")
        self.assertEqual(entry["notifications"]["silence"], "failed")
        entry = devices.silence_notifications(self.record, "AndroidPhone", owner="a",
                                              revision=entry["revision"], said=lambda text: None)
        notifications = entry["notifications"]
        self.assertEqual((notifications["silence"], notifications["before"], notifications["restore"]),
                         ("requested", "off", "pending"))
        self.assertEqual(self.commands.count(("cmd", "notification", "set_dnd", "priority")), 1)
        entry = devices.restore_notifications(self.record, "AndroidPhone", owner="a",
                                              revision=entry["revision"], said=lambda text: None)
        self.assertEqual((self.zen, entry["notifications"]["restore"]), ("0", "done"))

    def test_a_device_already_in_do_not_disturb_is_left_as_the_owner_s(self):
        self.zen = "3"
        entry = self.record.reserve("AndroidPhone", owner="a", revision=0, purpose="p", release_by=later(),
                                    device=PIXEL)
        entry = devices.silence_notifications(self.record, "AndroidPhone", owner="a", revision=entry["revision"],
                                              said=lambda text: None)
        self.assertEqual(entry["notifications"]["silence"], "owner")
        self.assertIsNone(devices.restore_for_recovery("AndroidPhone", entry, said=lambda text: None))
        self.assertEqual(self.zen, "3")

    def test_an_unreadable_mode_changes_nothing_and_leaves_nothing_to_put_back(self):
        with patch.object(device_notifications, "mode", return_value=None):
            outcome = device_notifications.silence(PIXEL)
        self.assertEqual((outcome["silence"], outcome["restore"]), ("failed", "not needed"))


class Watch(unittest.TestCase):
    EVENTS = """1763490000.123  1000  1234 I notification_enqueue: [10123,4321,com.example.reader,1,NULL,0,Notification(),0]
1763490001.456  1000  1234 I notification_enqueue: [10200,4400,com.chat.app,7,NULL,0,Notification(),0]
1763490001.789  1000  1234 I notification_alert: [0|com.chat.app|7|null|10200,1,1,0]
1763490002.000  1000  1234 I am_proc_start: [0,999,10123,com.example.reader,activity,{}]
"""

    def test_the_run_s_own_notifications_are_left_out_and_another_app_s_counts(self):
        found = device_notifications.events(self.EVENTS, own=("com.example.reader",))
        self.assertEqual([(event["tag"], event["package"]) for event in found],
                         [("notification_enqueue", "com.chat.app"), ("notification_alert", "com.chat.app")])

    def test_a_xiaomi_phone_s_enqueue_and_alert_lines_name_their_package_and_its_other_tags_count_nothing(self):
        found = device_notifications.events(XIAOMI_EVENTS)
        self.assertEqual([(event["tag"], event["package"]) for event in found],
                         [("notification_enqueue", "com.android.shell"), ("notification_alert", "com.android.shell")])
        # The run's own package is left out of an enqueue, as on any phone; a system app's is not.
        self.assertEqual(len(device_notifications.events(XIAOMI_EVENTS, own=("com.android.shell",))), 1)

    def test_a_redmi_phone_s_silent_alerts_and_automatic_group_summary_count_nothing(self):
        # Android 16 logs an alert with every flag 0 for a notification Do Not Disturb kept silent, and the summary of
        # an automatic group is flagged AUTOGROUP_SUMMARY: of the four lines only the notification's own enqueue counts.
        found = device_notifications.events(REDMI_EVENTS)
        self.assertEqual([(event["tag"], event["package"]) for event in found],
                         [("notification_enqueue", "com.android.shell")])
        # The run's own app posting it leaves nothing, where its alert counted before.
        self.assertEqual(device_notifications.events(REDMI_EVENTS, own=("com.android.shell",)), [])

    def test_an_alert_with_a_flag_set_counts_even_from_the_run_s_own_package(self):
        alert = "1796877592.110  1669  2355 I notification_alert: [0|com.chat.app|7|t|10200,0,1,0,0,512]"
        self.assertEqual(len(device_notifications.events(alert, own=("com.chat.app",))), 1)
        self.assertEqual(device_notifications.events(alert.replace(",0,1,0,0,512", ",0,0,0,0,512")), [])

    def test_a_group_summary_is_told_from_the_notification_whether_its_flags_are_named_or_hex(self):
        # Synthetic: the Xiaomi 14T printed flags as hex, which carries AUTOGROUP_SUMMARY as 0x400.
        line = ("1796877591.748  1669  1669 I notification_enqueue: [2000,1,com.chat.app,0,g,0,Notification(channel=c "
                "defaults=0x0 flags=%s color=0x0),0]")
        self.assertEqual(len(device_notifications.events(line % "0x6c0")), 0)
        self.assertEqual(len(device_notifications.events(line % "0x2c0")), 1)
        self.assertEqual(len(device_notifications.events(line % "GROUP_SUMMARY")), 1)

    def test_a_watch_switched_off_says_so_and_reads_nothing(self):
        seen = device_notifications.watch(PIXEL).stop()
        self.assertEqual((seen["watched"], seen["presented"]), (False, 0))
        self.assertIn("off", seen["detail"])

    def test_an_adb_log_watch_uses_the_device_s_serial_and_cleans_up_its_relay(self):
        with tempfile.TemporaryDirectory() as folder:
            fake_adb = Path(folder) / "adb"
            alert = self.EVENTS.splitlines()[2]
            host_isolation.executable(fake_adb, "#!/bin/sh\n"
                                      f'[ "$*" = "-s {PIXEL} logcat -b events -v epoch -T 1" ] || exit 2\n'
                                      f"printf '%s\\n' '{alert}'\n"
                                      "exec /bin/sleep 60\n")
            with patch.dict(os.environ, {device_notifications.WATCH: "on"}), \
                    patch.object(sdk, "tool", return_value=str(fake_adb)):
                watch = android_platform.PLATFORM.watch(PIXEL)
                seen = watch.stop()
            self.assertEqual(seen, {"watched": True, "transport": "adb", "presented": 1,
                                    "first": "notification_alert from com.chat.app"})
            self.assertIsNotNone(watch.process.poll())
            self.assertFalse(Path(watch.path).exists())


class Settings(unittest.TestCase):
    def test_the_android_key_takes_a_gradle_project_inside_the_checkout(self):
        settings.android({"directory": "android", "module": "feature:reader", "variant": "freeDebug",
                          "gradleArguments": ["--offline"]})
        for wrong in ({"directory": "../x"}, {"module": ":app"}, {"variant": "Debug"}, {"gradleArguments": "x"},
                      {"other": 1}, []):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError): settings.android(wrong)
        self.assertEqual(settings.configured({"android": {"module": "x"}})["variant"], "debug")

    def test_the_pool_s_name_is_a_plain_name(self):
        settings.emulator_pool("ExampleProject")
        for wrong in ("", " x", "a/b", 3):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError): settings.emulator_pool(wrong)


if __name__ == "__main__":
    unittest.main()
