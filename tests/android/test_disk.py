"""Android disk inventory against a private home, project and reservation record."""
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
import queuekeeper_android
from queuekeeper import disk
from queuekeeper_android import disk as android_disk
from queuekeeper_android.emulators import avd, pool
from queuekeeper_mobile import devices


class Inventory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.development = self.home / "Development"
        self.project = self.development / "Example"
        (self.project / ".git").mkdir(parents=True)
        (self.project / "queuekeeper.json").write_text('{"emulatorPool": "Example"}')
        self.folder = self.home / ".android/avd"
        self.enterContext(patch.dict(os.environ, {name: "" for name in
                                                  ("ANDROID_AVD_HOME", "ANDROID_USER_HOME", "GRADLE_USER_HOME")}))
        self.records = {}
        self.enterContext(patch.object(devices.Record, "load", side_effect=lambda: {"devices": self.records}))
        self.now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc).timestamp()
        self.host = disk.Host(self.home, self.development, self.now, 24 * 3600, [])

    def avd(self, name, folder=None):
        path = (folder or self.folder) / f"{name}.avd"
        path.mkdir(parents=True)
        avd.write_ini(path / "config.ini", {"image.sysdir.1": "system-images/android-36/google_apis/arm64-v8a/",
                                            "hw.device.name": "pixel_8"})
        return path

    def collect(self, *categories):
        def measure(command, **options):
            self.assertEqual(command[:2], ["du", "-skx"])
            return subprocess.CompletedProcess(command, 0, f"12\t{command[-1]}\n", "")

        return {Path(item.path): item for item in disk.inventory(self.host, disk.Sizes(run=measure), categories)}

    def test_pool_inventory_uses_the_project_or_a_named_reservation(self):
        queuekeeper_android.register()
        idle = self.avd("Example_Pixel_8_API_36_1")
        held = self.avd("OldPool_Pixel_8_API_36_2")
        template = self.avd("Example_Pixel_8_API_36_template")
        (template / pool.WARMED).touch()
        self.avd("Personal_Pixel_8_API_36_1")
        self.avd("Example_Mismatched_kind_3")
        self.records[idle.stem] = {"device": f"avd:{idle.stem}", "state": "released",
                                   "releasedAt": "2026-11-20T10:00:00Z"}
        self.records[held.stem] = {"device": f"avd:{held.stem}", "state": "reserved"}
        self.host.processes = [disk.Process(42, "emulator", paths=(str(held / "userdata-qemu.img"),))]

        rows = self.collect("android-avds")
        self.assertEqual(set(rows), {idle, held, template})
        self.assertEqual(rows[idle].idle, 7200)
        self.assertIn("reservation released 2 h ago", rows[idle].reason)
        self.assertIn("held reservation", rows[held].reason)
        self.assertIn("PID 42", rows[held].reason)
        self.assertIn("warmed pool template", rows[template].reason)
        self.assertTrue(all(item.status == disk.KEPT and item.command is None and item.size == 12 * 1024
                            for item in rows.values()))

    def test_custom_roots_and_logs_are_measured_without_following_links(self):
        queuekeeper_android.register()
        custom_avds = self.home / "AVDs"
        gradle = self.home / "Gradle cache"
        member = self.avd("Example_Pixel_8_API_36_1", custom_avds)
        (custom_avds / "Example_Pixel_8_API_36_2.avd").symlink_to(member, target_is_directory=True)
        log = self.project / ".build/queuekeeper/emulator-tests"
        folders = (log, gradle / "caches", gradle / "wrapper/dists")
        for folder in folders:
            folder.mkdir(parents=True)
        with patch.dict(os.environ, {"ANDROID_AVD_HOME": str(custom_avds), "GRADLE_USER_HOME": str(gradle)}), \
                patch.object(devices.Record, "load", side_effect=devices.Refused("unreadable")):
            rows = self.collect(*android_disk.CATEGORIES)
        self.assertEqual(set(rows), {member, *folders})
        self.assertIn("device record could not be read", rows[member].reason)
        self.assertEqual(rows[log].category, "android-logs")
        self.assertTrue(all(item.status == disk.KEPT and item.command is None for item in rows.values()))


class DisposableAVDs(unittest.TestCase):
    def setUp(self):
        queuekeeper_android.register()
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tmp = self.home / "tmp"
        self.tmp.mkdir()
        records = self.enterContext(tempfile.TemporaryDirectory(dir=host_isolation.RECORDS))
        self.record = Path(records) / "device-handoff.json"
        self.record.touch()
        self.entries = {}
        self.enterContext(patch.object(devices, "default_path", return_value=self.record))
        self.enterContext(patch.object(devices, "record_path", return_value=self.record))
        self.enterContext(patch.object(devices.Record, "load", side_effect=lambda: {"devices": self.entries}))
        self.kill = self.enterContext(patch.object(os, "kill", side_effect=ProcessLookupError))
        self.ports = self.enterContext(patch.object(avd, "ports_stopped", return_value=True))
        self.host = disk.Host(self.home, self.home / "Development", self.tmp.stat().st_mtime + 7200, 86400, [],
                              temp_roots=[(self.tmp, 6)])
        self.ledger = self.home / "ledger"

    def create(self, parent="agents/issue-51/css-sampling/android-avd", client="donner"):
        name = f"staticsvg-{client}-api35"
        home = self.tmp / parent
        folder = home / (name + ".avd")
        folder.mkdir(parents=True)
        (home / "user").mkdir()
        (home / "user/evidence").write_text("keep")
        (home / "emulator.log").write_text(f"androidboot.qemu.avd_name={name}\nBoot completed in 100 ms\n"
                                            "Wait for emulator (pid 98765) 20 seconds to shutdown gracefully\n"
                                            "Snapshots have been disabled by the user\nSaving snapshot 'default_boot' took 1 ms\n")
        avd.write_ini(folder.with_suffix(".ini"), {"path": str(folder), "target": "android-35"})
        avd.write_ini(folder / "config.ini", {"image.sysdir.1": "system-images/android-35/default/arm64-v8a/",
                                              "abi.type": "arm64-v8a"})
        avd.write_ini(folder / "hardware-qemu.ini", {"avd.name": name, "avd.id": name, "android.avd.home": str(home),
                      "disk.dataPartition.path": str(folder / "userdata-qemu.img"),
                      "disk.cachePartition.path": str(folder / "cache.img"),
                      "disk.encryptionKeyPartition.path": str(folder / "encryptionkey.img")})
        sdk = self.home / "Library/Android/sdk/emulator/emulator"
        (folder / "emu-launch-params.txt").write_text(
            f"{self.home}/.codex/worktrees/abcd/StaticSVG\n{sdk}\n11\n{sdk}\n-avd\n{name}\n-port\n5580\n"
            "-no-window\n-no-audio\n-no-snapshot\n-no-metrics\n-gpu\nswiftshader_indirect\n")
        for key in ("bootcompleted.ini", "userdata-qemu.img.qcow2", "multiinstance.lock"):
            (folder / key).touch()
        return folder

    def collect(self, category="android-test-avds"):
        return disk.inventory(self.host, disk.Sizes(measure=False), [category])

    def test_only_verified_runner_homes_and_their_pointers_go(self):
        folders = [self.create(), self.create("agents/issue-79/clients/avd-r2", "animation-client"),
                   self.create("staticsvg-01a29931/agents/issue-49/smil/android-avd")]
        personal = self.create("personal")
        linked = self.tmp / "agents/issue-80"
        linked.symlink_to(self.tmp / "agents/issue-79")
        rows = self.collect()
        self.assertEqual({row.path for row in rows}, set(map(str, folders)))
        self.assertEqual(disk.delete(rows, self.collect, self.ledger, out=lambda line: None), 3)
        for folder in folders:
            self.assertFalse(folder.exists())
            self.assertFalse(folder.with_suffix(".ini").exists())
            self.assertTrue((folder.parent / "emulator.log").is_file())
            self.assertTrue((folder.parent / "user/evidence").is_file())
        self.assertTrue(personal.exists())

    def test_unknown_files_links_wrong_identity_or_missing_shutdown_keep_the_avd(self):
        folder = self.create()
        for file, change in ((folder.with_suffix(".ini"), "path=/elsewhere"),
                             (folder / "hardware-qemu.ini", "avd.name=another"),
                             (folder / "config.ini", "image.sysdir.1=other"),
                             (folder / "emu-launch-params.txt", "unknown"),
                             (folder.parent / "emulator.log", "Boot completed in 100 ms")):
            original = file.read_text()
            file.write_text(change)
            self.assertEqual(self.collect()[0].status, disk.KEPT)
            file.write_text(original)
        for key in ("evidence.txt", "hardware-qemu.ini.lock", ".git"):
            (folder / key).touch()
            self.assertEqual(self.collect()[0].status, disk.KEPT)
            (folder / key).unlink()
        (folder / "initrd").symlink_to(self.home / "elsewhere")
        self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.assertEqual(disk.delete(self.collect(), self.collect, self.ledger), 0)

    def test_process_port_and_device_record_must_all_show_no_use(self):
        folder = self.create()
        self.assertEqual(self.collect()[0].status, disk.CANDIDATE)
        self.kill.assert_called_once_with(98765, 0)
        self.ports.assert_called_once_with(5580)
        for process in (disk.Process(2, args="qemu -avd " + folder.stem),
                        disk.Process(3, args="adb -s emulator-5580"), disk.Process(4, cwd=str(folder))):
            self.host.processes = [process]
            self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.host.processes = []
        self.ports.return_value = False
        self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.ports.return_value = True
        self.kill.side_effect = None
        self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.kill.side_effect = ProcessLookupError
        for entry in ({"device": f"avd:{folder.stem}"}, {"port": 5580}, {"serial": "emulator-5580"}):
            self.entries["device"] = entry
            self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.entries.clear()
        with patch.object(devices.Record, "load", return_value={"devices": {}, "queues": {folder.stem: [{}]}}):
            self.assertEqual(self.collect()[0].status, disk.KEPT)
        with patch.object(devices.Record, "load", side_effect=devices.Refused("unreadable")):
            self.assertEqual(self.collect()[0].status, disk.KEPT)

    def test_revalidation_keeps_new_writes_replacements_and_busy_homes(self):
        folder = self.create()
        rows = self.collect()
        image = folder / "userdata-qemu.img.qcow2"
        image.unlink()
        image.touch()
        self.assertEqual(self.collect()[0].status, disk.CANDIDATE)
        self.assertEqual(disk.delete(rows, self.collect, self.ledger), 0)
        os.utime(image, (self.host.now, self.host.now))
        self.assertEqual(self.collect()[0].status, disk.KEPT)
        self.host.cutoff = 0
        self.host.critical = True
        self.assertEqual(self.collect()[0].status, disk.CANDIDATE)
        os.utime(image, (self.host.now - 4000, self.host.now - 4000))
        self.host.scoped = True
        with patch.object(disk, "scoped_use", side_effect=[None, "in use"]) as check:
            self.assertEqual(disk.delete(self.collect(), self.collect, self.ledger), 0)
            self.assertEqual(check.call_args.args[1], folder.parent)
        self.assertTrue(folder.exists())
        with patch.object(disk, "scoped_use", side_effect=lambda *args: image.touch()):
            self.assertEqual(self.collect()[0].status, disk.KEPT)
