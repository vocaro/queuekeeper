"""Display requirements in the project, doctor warnings and the command a lane runs."""
import contextlib
from io import StringIO
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from test_support import desktop_host  # noqa: F401 -- registers Mac desktop
from queuekeeper import cli, config
from queuekeeper_mac_desktop import display
from test_support.admission import AdmissionCase
from test_support.doctor import without_agent_host


class DisplaySettingsTests(unittest.TestCase):
    def test_a_display_lane_is_admitted_and_a_group_takes_the_display_from_its_lanes(self):
        command = {"command": ["true"]}
        mac = {**command, "resource": "heavy", "display": True}
        invalid = [({"mac": {**mac, "display": "yes"}}, "mac.display must be true or false"),
                   ({"mac": {**mac, "resource": "self"}}, "mac.display needs an admitted lane"),
                   ({"group": {"parallel": ["one"], "resource": "heavy", "display": True}},
                    "Lane group group takes only parallel")]
        # A light lane, and one that gives no resource, are admitted as heavy work (the owner, 2026-11-07).
        valid = [{"mac": mac}, {"mac": {**mac, "resource": "exclusive"}}, {"mac": {**mac, "display": False}},
                 {"mac": {**command, "display": True}}, {"mac": {**mac, "resource": "light"}},
                 {"mac": {**command, "display": False}},
                 {"mac": mac, "group": {"parallel": ["mac", "one"], "resource": "heavy"}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def configure(lanes):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "lanes": {"one": command, **lanes}}))
            for lanes, reason in invalid:
                with self.subTest(lanes):
                    configure(lanes)
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for lanes in valid:
                with self.subTest(lanes):
                    configure(lanes)
                    config.load(root)
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertEqual(schema["properties"]["lanes"]["additionalProperties"]["properties"]["display"]["type"], "boolean")

    def test_doctor_warns_of_a_display_lane_that_does_not_say_whether_it_needs_an_unlocked_screen(self):
        without_agent_host(self)
        # ExampleLibrary's swift-tests said "display": true alone, and the queue sent its gate to a locked Mac three times,
        # each run unmeasured (#293). An explicit false says its tests measure behind a lock.
        suite = {"command": ["swift", "test"], "timeout": 60}
        cases = [({"display": True}, {}, ["suite"]),
                 ({"display": True}, {"gate": {"parallel": ["suite", "docs"]}}, ["suite", "group gate"]),
                 ({"display": True, "unlockedScreen": True}, {"gate": {"parallel": ["suite", "docs"],
                                                                       "unlockedScreen": True}}, []),
                 ({"display": True, "unlockedScreen": False}, {"gate": {"parallel": ["suite", "docs"]}}, []),
                 ({"display": False}, {}, []), ({}, {"gate": {"parallel": ["suite", "docs"]}}, []),
                 ({"unlockedScreen": True}, {}, [])]
        for keys, groups, warned in cases:
            with self.subTest(keys=keys, groups=sorted(groups)), tempfile.TemporaryDirectory() as directory:
                lanes = {"suite": {**suite, **keys}, "docs": {"command": ["true"], "timeout": 60}, **groups}
                lanes.setdefault("gate", {"command": ["true"], "timeout": 60})
                (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "integration": "direct-main", "lanes": lanes}))
                with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                        patch.object(cli, "source_identity", return_value={}), \
                        contextlib.redirect_stdout(StringIO()) as output:
                    # A warning is not a missing prerequisite.
                    self.assertEqual(cli.main(["--project", directory, "doctor"]), 0)
                found = [w for w in json.loads(output.getvalue())["warnings"] if "unlockedScreen" in w]
                self.assertEqual(len(found), int(bool(warned)), found)
                if warned:
                    self.assertTrue(found[0].startswith('suite says "display": true'), found[0])
                    self.assertIn('it needs "unlockedScreen": true', found[0])
                    self.assertIn('say "unlockedScreen": false', found[0])
                    self.assertEqual("group that runs it, gate," in found[0], "group gate" in warned, found[0])


class DisplayLaneTests(AdmissionCase):
    def test_a_display_lane_runs_under_a_wake_and_then_the_display_assertion_and_its_receipt_shows_them(self):
        # A caffeinate on PATH that records each call and, for -d, runs the command in its own process, as
        # the real one does, so that no test wakes or holds this Mac's display.
        root = Path(self.temp.name)
        tools, record = root / "tools", root / "record"
        tools.mkdir()
        (tools / "caffeinate").write_text('#!/bin/sh\necho "caffeinate $*" >> "$RECORD"\n'
                                        'if [ "$1" = -d ] && [ "$2" = -- ]; then shift 2; exec "$@"; fi\n')
        host_isolation.executable(tools / "caffeinate")
        def lane(name, status=0, **options):
            return {"command": ["sh", "-c", f'echo {name} >> "$RECORD"; exit {status}'], "resource": "heavy", **options}
        lanes = {"mac": lane("mac", display=True), "ios": lane("ios"), "failing": lane("failing", 4, display=True),
                 "suites": {"parallel": ["mac", "ios"], "resource": "heavy", "jobs": 1}}
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Display", "lanes": lanes}))
        held = lambda name: f"caffeinate -d -- sh -c {lanes[name]['command'][2]}"
        receipts = root / ".build/queuekeeper"
        with patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "RECORD": str(record)}), \
                patch.object(cli, "refresh_policy", return_value="policy"), patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            for name, status, calls in [
                    ("mac", 0, ["caffeinate -u -t 1", held("mac"), "mac"]),
                    # Without display, nothing calls caffeinate.
                    ("ios", 0, ["ios"]),
                    # The command's own status passes through both assertions.
                    ("failing", 4, ["caffeinate -u -t 1", held("failing"), "failing"]),
                    # A group wakes the display for, and holds it during, only its lanes that say display.
                    ("suites", 0, ["caffeinate -u -t 1", held("mac"), "mac", "ios"])]:
                with self.subTest(name):
                    record.unlink(missing_ok=True)
                    self.assertEqual(cli.main(["--project", str(root), "run", name]), status)
                    self.assertEqual(record.read_text().splitlines(), calls)
            for path, name in [("mac/source.json", "mac"), ("ios/source.json", "ios"), ("failing/source.json", "failing"),
                               ("suites/lanes/mac.json", "mac"), ("suites/lanes/ios.json", "ios")]:
                with self.subTest(path):
                    command = lanes[name]["command"]
                    expected = [*display.AWAKE, *command] if lanes[name].get("display") else command
                    self.assertEqual(json.loads((receipts / path).read_text())["command"], expected)
            # Arguments go to the command, not to either assertion.
            record.unlink()
            self.assertEqual(cli.main(["--project", str(root), "run", "mac", "--", "extra"]), 0)
            self.assertEqual(json.loads((receipts / "mac/source.json").read_text())["command"],
                             [*display.AWAKE, *lanes["mac"]["command"], "extra"])
            self.assertEqual(record.read_text().splitlines(), ["caffeinate -u -t 1", f"{held('mac')} extra", "mac"])
