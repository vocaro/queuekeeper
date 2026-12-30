"""Project settings, lane groups and the problems qk doctor reports."""
import contextlib
from io import StringIO
import json
import re
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper import cli, config, processes
from test_support.doctor import without_agent_host


class ConfigurationTests(unittest.TestCase):
    def test_environment_inputs_accept_distinct_shell_variable_names_on_a_lane(self):
        def settings(names, group=False):
            lanes = {"purchases": {"command": ["./wrapper"]}}
            target = lanes.setdefault("group", {"parallel": ["purchases"]}) if group else lanes["purchases"]
            target["environmentInputs"] = names
            return config.parse(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": lanes}))

        names = ["PROJECT_SIM_RUNTIME", "_wrapperFlag2"]
        self.assertEqual(settings(names)["lanes"]["purchases"]["environmentInputs"], names)
        invalid = (None, [], "SETTING", ["SETTING", "SETTING"], ["SETTING", {}], ["SETTING=value"],
                   ["SETTING*"], ["3SETTING"], ["SETTING\n"])
        for names in invalid:
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, r"purchases\.environmentInputs"):
                settings(names)
        with self.assertRaisesRegex(ValueError, "Lane group group takes only"):
            settings(["PROJECT_SIM_RUNTIME"], group=True)

    def test_a_lane_s_unmoved_bound_is_a_positive_number_of_minutes(self):
        """vocaro/queuekeeper#70: a project declares how long a quiet lane's files may go unchanged before queue doctor
        notes its holder, and only on a lane, not a group."""
        def settings(minutes, group=False):
            lanes = {"ui": {"command": ["./ui-tests"]}}
            target = lanes.setdefault("all", {"parallel": ["ui"]}) if group else lanes["ui"]
            target["unmovedMinutes"] = minutes
            return config.parse(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": lanes}))

        self.assertEqual(settings(90)["lanes"]["ui"]["unmovedMinutes"], 90)
        self.assertEqual(settings(0.5)["lanes"]["ui"]["unmovedMinutes"], 0.5)
        for wrong in (0, -5, 0.001, True, "90", None):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, r"ui\.unmovedMinutes must be a positive number"):
                settings(wrong)
        with self.assertRaisesRegex(ValueError, "Lane group all takes only"):
            settings(90, group=True)

    def test_the_schema_lists_the_lane_and_group_keys_config_accepts(self):
        # historical issue 248: config took unlockedScreen, and lane groups, while the schema refused them.
        def drift(schema):
            entry = schema["properties"]["lanes"]["additionalProperties"]
            forms = {tuple(form["required"]): set(form["propertyNames"]["enum"]) for form in entry["oneOf"]}
            found = {"lane": (forms.get(("command",), set()), config.LANE_KEYS),
                     "group": (forms.get(("parallel",), set()), config.GROUP_KEYS),
                     "properties": (set(entry["properties"]), config.LANE_KEYS | config.GROUP_KEYS)}
            return {f"{where}: {sorted(listed - accepted)} extra, {sorted(accepted - listed)} missing"
                    for where, (listed, accepted) in found.items() if listed != accepted}
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertEqual(drift(schema), set())
        entry = schema["properties"]["lanes"]["additionalProperties"]
        self.assertFalse(entry["additionalProperties"])
        self.assertEqual(entry["properties"]["unlockedScreen"]["type"], "boolean")
        # The negative controls: a key missing from the schema, or extra in it, is drift.
        for form in entry["oneOf"]:
            form["propertyNames"]["enum"].remove("unlockedScreen")
        del entry["properties"]["unlockedScreen"]
        self.assertEqual(drift(schema), {"lane: [] extra, ['unlockedScreen'] missing",
                                         "group: [] extra, ['unlockedScreen'] missing",
                                         "properties: [] extra, ['unlockedScreen'] missing"})
        entry["oneOf"][0]["propertyNames"]["enum"].append("jobs")
        self.assertIn("lane: ['jobs'] extra, ['unlockedScreen'] missing", drift(schema))
        # Config validates with the same sets: each form takes its keys and refuses the other's.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def load(lanes):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                   "lanes": lanes}))
                return config.load(root)
            lane = {"command": ["true"], "unlockedScreen": True}
            self.assertTrue(load({"one": lane, "group": {"parallel": ["one"], "jobs": 1, "unlockedScreen": True}})
                            ["lanes"]["group"]["unlockedScreen"])
            with self.assertRaisesRegex(ValueError, "Invalid lane one"): load({"one": {**lane, "jobs": 1}})
            with self.assertRaisesRegex(ValueError, "Lane group group takes only"):
                load({"one": lane, "group": {"parallel": ["one"], "command": ["true"], "unlockedScreen": True}})

    def test_lane_commands_are_argv_not_shell_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                "lanes": {"bad": {"command": "printf success"}}}))
            with self.assertRaises(ValueError): config.load(root)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                "lanes": {"ui": {"command": ["xcodebuild", "test"], "foreground": "yes"}}}))
            with self.assertRaisesRegex(ValueError, "foreground must be true or false"): config.load(root)

    def test_a_model_lane_is_heavy_and_a_group_that_runs_one_holds_the_model(self):
        command = {"command": ["true"]}
        generate = {**command, "resource": "heavy", "model": True}
        invalid = [({"generate": {**generate, "model": "yes"}}, "generate.model must be true or false"),
                   ({"generate": {**command, "resource": "self", "model": True}}, "generate.model needs a heavy lane"),
                   ({"generate": {**generate, "resource": "exclusive"}}, "generate.model needs a heavy lane"),
                   ({"group": {"parallel": ["generate", "one"], "resource": "heavy"}},
                    "group runs generate under its own admission, so it needs \"model\": true"),
                   ({"group": {"parallel": ["generate"], "resource": "heavy", "model": 1}}, "group.model must be true or false"),
                   ({"group": {"parallel": ["generate"], "resource": "exclusive", "model": True}}, "group.model needs a heavy lane")]
        valid = [{}, {"group": {"parallel": ["generate", "one"], "resource": "heavy", "model": True}},
                 {"group": {"parallel": ["generate", "one"], "resource": "exclusive"}},
                 {"group": {"parallel": ["one"], "resource": "heavy", "model": True}},
                 {"build": {**command, "resource": "heavy", "model": False}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def configure(lanes):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "lanes": {"one": command, "generate": generate, **lanes}}))
            for lanes, reason in invalid:
                with self.subTest(lanes):
                    configure(lanes)
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for lanes in valid:
                with self.subTest(lanes):
                    configure(lanes)
                    config.load(root)

    def test_a_whole_host_lane_is_heavy_and_a_group_that_runs_one_takes_the_host_too(self):
        # historical issue 168: a gate that runs the project's suites side by side takes every guaranteed slot.
        command = {"command": ["true"]}
        gate = {**command, "resource": "heavy", "wholeHost": True}
        invalid = [({"gate": {**gate, "wholeHost": "yes"}}, "gate.wholeHost must be true or false"),
                   ({"gate": {**command, "resource": "self", "wholeHost": True}}, "gate.wholeHost needs a heavy lane"),
                   ({"gate": {**gate, "resource": "exclusive"}}, "gate.wholeHost needs a heavy lane"),
                   ({"group": {"parallel": ["gate", "one"], "resource": "heavy"}},
                    "group runs gate under its own admission, so it needs \"wholeHost\": true"),
                   ({"group": {"parallel": ["gate"], "resource": "heavy", "wholeHost": 1}}, "group.wholeHost must be true or false"),
                   ({"group": {"parallel": ["gate"], "resource": "exclusive", "wholeHost": True}}, "group.wholeHost needs a heavy lane")]
        valid = [{}, {"group": {"parallel": ["gate", "one"], "resource": "heavy", "wholeHost": True}},
                 {"group": {"parallel": ["gate", "one"], "resource": "exclusive"}},
                 {"group": {"parallel": ["one"], "resource": "heavy", "wholeHost": True}},
                 {"build": {**command, "resource": "heavy", "wholeHost": False}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def configure(lanes):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "lanes": {"one": command, "gate": gate, **lanes}}))
            for lanes, reason in invalid:
                with self.subTest(lanes):
                    configure(lanes)
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for lanes in valid:
                with self.subTest(lanes):
                    configure(lanes)
                    loaded = config.load(root)
                    self.assertTrue(config.whole_host_lane(loaded["lanes"], "gate"))
                    self.assertFalse(config.whole_host_lane(loaded["lanes"], "one"))
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertEqual(schema["properties"]["lanes"]["additionalProperties"]["properties"]["wholeHost"]["type"], "boolean")

    def test_every_resource_but_self_is_admitted_and_light_means_heavy(self):
        # The owner's decision, 2026-11-07: light and no resource load, as heavy work.
        command = {"command": ["true"]}
        for lane, admission in [({**command}, "heavy"), ({**command, "resource": "light"}, "heavy"),
                                ({**command, "resource": "heavy"}, "heavy"),
                                ({**command, "resource": "exclusive"}, "exclusive"),
                                ({**command, "resource": "self"}, "self")]:
            with self.subTest(lane=lane):
                self.assertEqual(config.admission(lane), admission)
                self.assertEqual(config.unadmitted(lane), admission == "self")
        invalid = [({"one": {**command, "resource": "medium"}}, "Invalid resource for one: 'medium'"),
                   ({"one": {**command, "resource": "self"}, "group": {"parallel": ["one"], "resource": "heavy"}},
                    "group runs one under its own admission, inside which one's script could not"),
                   ({"one": command, "group": {"parallel": ["one"], "resource": "self"}},
                    "group runs its lanes under its one admission, so it cannot be a self lane"),
                   ({"one": {**command, "resource": "exclusive"}, "group": {"parallel": ["one"], "resource": "light"}},
                    "group runs one under its own admission, so it needs a resource of at least exclusive"),
                   ({"one": {**command, "resource": "self", "wholeHost": True}}, "one.wholeHost needs a heavy lane")]
        # A light group runs heavy lanes under its admission, a light one being heavy; a light lane may say wholeHost.
        valid = [{"one": {**command, "resource": "heavy"}, "group": {"parallel": ["one"], "resource": "light"}},
                 {"one": {**command, "resource": "light", "wholeHost": True, "here": "a device"}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for lanes, reason in invalid:
                with self.subTest(reason):
                    (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                       "lanes": lanes}))
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for lanes in valid:
                with self.subTest(lanes):
                    (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                       "lanes": lanes}))
                    config.load(root)

    def test_a_group_that_runs_several_model_lanes_runs_them_one_at_a_time(self):
        # Its one model lock cannot keep its own lanes from driving the model at once (#28).
        generate = {"command": ["true"], "resource": "heavy", "model": True}
        lanes = {"one": {"command": ["true"]}, "generate": generate, "again": generate}
        reason = "group runs the model lanes generate, again, which would drive the model at once, so it needs \"jobs\": 1"
        invalid = [{"parallel": ["generate", "again", "one"], "resource": "heavy", "model": True},
                   {"parallel": ["generate", "again", "one"], "resource": "exclusive", "jobs": 2}]
        valid = [{"parallel": ["generate", "again", "one"], "resource": "heavy", "model": True, "jobs": 1},
                 {"parallel": ["generate", "one"], "resource": "heavy", "model": True}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def configure(group):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "lanes": {**lanes, "group": group}}))
            for group in invalid:
                with self.subTest(group):
                    configure(group)
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for group in valid:
                with self.subTest(group):
                    configure(group)
                    config.load(root)

    def test_release_settings_are_checked(self):
        invalid = [({"lanes": "device"}, "release.lanes must list"), ({"lanes": ["device", "device"]}, "release.lanes"),
                   ({"lanes": [""]}, "release.lanes"), ({"lanes": ["gate"]}, "never gate"),
                   ({"maxCommits": 0}, "maxCommits"), ({"maxCommits": True}, "maxCommits"),
                   ({"maxDays": 0}, "release.maxDays"), ({"maxDays": "14"}, "release.maxDays"),
                   ({"limits": []}, "release.limits must map"),
                   ({"lanes": ["device"], "limits": {"corpus": {"maxDays": 30}}}, "names corpus, which is not in"),
                   ({"lanes": ["device"], "limits": {"device": {"budget": 1}}}, "release.limits.device supports only"),
                   ({"lanes": ["device"], "limits": {"device": 30}}, "release.limits.device supports only"),
                   ({"lanes": ["device"], "limits": {"device": {"maxDays": 0}}}, "release.limits.device.maxDays"),
                   ({"lanes": ["device"], "limits": {"device": {"maxCommits": True}}},
                    "release.limits.device.maxCommits"),
                   ({"lanes": ["device"], "limits": {"device": True}}, "release.limits.device supports only"),
                   ({"limits": True}, "release.limits must map"), ({"limits": None}, "release.limits must map"),
                   *(({"dueAtOnce": wrong}, "release.dueAtOnce supports only") for wrong in (
                       False, ["project.yml"], {"defaults": False}, {"paths": ["project.yml"]},
                       {"paths": {"project.yml": ""}}, {"exclude": {" ": "why"}}, {"exclude": {"probes/": True}})),
                   ({"budget": 1}, "release supports only"), ([], "release supports only")]
        valid = [{}, {"lanes": []}, {"lanes": ["device", "corpus"], "maxCommits": 50},
                 {"lanes": ["device", "corpus"], "maxCommits": 50, "maxDays": 14,
                  "limits": {"device": {"maxCommits": 200, "maxDays": 30}, "corpus": {"maxDays": 7}}},
                 {"lanes": ["device"], "limits": {}},
                 {"lanes": ["device"], "maxCommits": False, "maxDays": False, "limits": False},
                 {"lanes": ["device", "corpus"], "limits": {"device": False, "corpus": {"maxDays": False}}},
                 {"lanes": ["device"], "dueAtOnce": {"paths": {"project.yml": "why"}, "exclude": {"probes/": "why"}}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for declared, reason in invalid:
                with self.subTest(declared=declared):
                    (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                       "release": declared}))
                    with self.assertRaisesRegex(ValueError, re.escape(reason)): config.load(root)
            for declared in valid:
                with self.subTest(declared=declared):
                    (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                       "release": declared}))
                    self.assertEqual(config.load(root)["release"], declared)
            # A limit left out stays out: release_due gives its default.
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                               "release": {"lanes": ["device"]}}))
            self.assertNotIn("maxCommits", config.load(root)["release"])
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        release = schema["properties"]["release"]
        self.assertEqual(set(release["properties"]), {"lanes", "maxCommits", "maxDays", "limits", "dueAtOnce"})
        self.assertNotIn("default", release["properties"]["maxCommits"])
        self.assertEqual(set(release["properties"]["limits"]["oneOf"][0]["additionalProperties"]["oneOf"][0]["properties"]),
                         {"maxCommits", "maxDays"})

    def test_a_release_lane_is_no_lane_a_landing_runs(self):
        lane = {"command": ["true"], "timeout": 60}
        heavy = {"command": ["true"], "timeout": 60, "resource": "heavy"}
        # Each a release lane that a landing would run too, and what the error says runs it.
        landing = [
            ({"lanes": {"gate": lane, "lint": lane}}, {"preflight": ["lint"]}, "lint", "before the gate"),
            ({"lanes": {"gate": lane, "provision": lane}}, {}, "provision", "before the gate"),
            ({"lanes": {"gate": lane, "app-gate": lane}}, {"lanes": ["gate", "app-gate"]}, "app-gate",
             "one of queue.lanes"),
            ({"lanes": {"gate": lane, "docs": lane}}, {"unread": {"paths": {"guides/": "prose"}}},
             "docs", "docs-only batch"),
            ({"lanes": {"tests": lane, "device": heavy, "gate": {"parallel": ["tests", "device"], "resource": "heavy"}}},
             {}, "device", "lane group gate"),
            ({"lanes": {"gate": lane, "device": heavy, "tier": {"parallel": ["device"], "resource": "heavy"}}},
             {"lanes": ["gate", "tier"]}, "device", "lane group tier"),
        ]
        # The negative controls: the same lanes with the release lane outside what a landing runs.
        apart = [
            ({"lanes": {"gate": lane, "device": heavy}}, {}, "device"),
            ({"lanes": {"gate": lane, "app-gate": lane, "device": heavy}}, {"lanes": ["gate", "app-gate"]}, "device"),
            ({"lanes": {"gate": lane, "docs": lane, "device": heavy}},
             {"unread": {"paths": {"guides/": "prose"}}}, "device"),
            # A group that no landing runs may hold a release lane, and gate may stand beside it.
            ({"lanes": {"gate": lane, "device": heavy, "corpus": heavy,
                        "release-pass": {"parallel": ["device", "corpus"], "resource": "heavy"}}}, {}, "release-pass"),
            ({"lanes": {"gate": lane, "device": heavy, "corpus": heavy,
                        "release-pass": {"parallel": ["device", "corpus"], "resource": "heavy"}}}, {}, "corpus"),
            # Queue lanes replace gate, so a project whose queue runs others may name gate's old lane.
            ({"lanes": {"gate": lane, "fast": lane, "device": heavy}}, {"lanes": ["fast"]}, "device"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def write(lanes, queue, named):
                (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", **lanes,
                    **({"queue": queue} if queue else {}), "release": {"lanes": [named]}}))
            for lanes, queue, named, why in landing:
                with self.subTest(lanes=lanes, queue=queue, named=named):
                    write(lanes, queue, named)
                    with self.assertRaisesRegex(ValueError, f"release.lanes names {named}, which a landing runs too: "
                                                f".*{re.escape(why)}.*out of release.lanes$"):
                        config.load(root)
            for lanes, queue, named in apart:
                with self.subTest(lanes=lanes, queue=queue, named=named):
                    write(lanes, queue, named)
                    self.assertEqual(config.load(root)["release"], {"lanes": [named]})

    def test_landing_lanes_accounts_for_provision_even_when_the_gate_runs_it(self):
        from queuekeeper import merge_queue
        lanes = {name: {"command": ["true"], "timeout": 60} for name in ("lint", "format", "provision", "gate")}
        for queue in ({"preflight": ["format", "lint"]}, {"preflight": []}):
            with self.subTest(queue=queue):
                project = {"name": "p", "lanes": lanes, "queue": queue}
                landing = list(config.landing_lanes(lanes, queue))
                # Validation counts every lane a landing can run. A normal gate provisions its own checkout.
                before_docs = landing[:landing.index("gate") + 1]
                self.assertEqual([lane for lane in before_docs if lane != "provision"],
                                 merge_queue.lanes_of(project, ["src/app.py"]))
                self.assertEqual(before_docs, merge_queue.lanes_of(project, ["queuekeeper.json"]))


class DoctorTests(unittest.TestCase):
    def setUp(self):
        without_agent_host(self)

    def test_missing_prerequisites_are_reported_without_starting_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
            with patch.object(cli.shutil, "which", return_value=None), patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stdout(StringIO()):
                self.assertEqual(cli.main(["--project", directory, "doctor"]), 1)

    def test_doctor_lists_the_lanes_that_rely_on_the_default_time_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            lanes = {"tests": {"command": ["true"]}, "docs": {"command": ["true"]},
                     "gate": {"command": ["true"], "timeout": 14400}, "all": {"parallel": ["tests", "gate"]}}
            (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                "integration": "direct-main", "lanes": lanes}))
            with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                    patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(cli.main(["--project", directory, "doctor"]), 0)
            warnings = [w for w in json.loads(output.getvalue())["warnings"] if "timeout" in w]
            self.assertEqual(len(warnings), 1, warnings)
            self.assertIn(f"2 lane(s) declare no timeout and are stopped, unmeasured, after queuekeeper's default "
                          f"{processes.DEFAULT_LIMIT}s: docs, tests;", warnings[0])

    def test_doctor_warns_when_a_direct_main_project_names_no_gate(self):
        lane = {"command": ["true"], "timeout": 60}
        cases = [({"integration": "direct-main", "lanes": {"check": lane}}, True),
                 ({"integration": "direct-main", "lanes": {"gate": lane}}, False),
                 ({"integration": "direct-main", "lanes": {"check": lane}, "queue": {"lanes": ["check"]}}, False),
                 ({"integration": "pull-request", "lanes": {"check": lane}}, False),
                 ({"integration": "direct-main"}, False)]
        with tempfile.TemporaryDirectory() as directory:
            for declared, warned in cases:
                with self.subTest(declared=declared):
                    (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                        **declared}))
                    # What a pull-request project needs of gh is test_pull_requests's, against a stand-in: here gh
                    # is never asked (vocaro/queuekeeper#404).
                    from queuekeeper import pull_requests
                    with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), patch.object(cli, "source_identity", return_value={}), \
                            patch.object(pull_requests, "doctor_errors", return_value=[]), contextlib.redirect_stdout(StringIO()) as output:
                        self.assertEqual(cli.main(["--project", directory, "doctor"]), 0)
                    found = [w for w in json.loads(output.getvalue())["warnings"] if "named gate" in w]
                    self.assertEqual(bool(found), warned, found)

    def test_doctor_warns_of_a_self_lane_that_calls_eng_admit_nowhere(self):
        # ExampleApp's script and ExamplePDF's calibration admit their parts as these do (#200).
        shell = "#!/bin/bash\n# runs unadmitted\npython3 scripts/qk admit --exclusive -- xcodebuild test\n"
        python = 'queuekeeper = [sys.executable, "scripts/qk"]\nrun([*queuekeeper, "admit", "--", "swiftc", "probe.swift"])\n'
        bare = "#!/bin/bash\n# qk run starts this lane unadmitted\nxcodebuild test\n"
        cases = [(["bash", "scripts/step.sh"], shell, False), (["python3", "scripts/step.sh"], python, False),
                 (["sh", "-c", "python3 scripts/qk admit -- swift test"], None, False),
                 (["bash", "scripts/step.sh"], bare, True), (["xcodebuild", "test"], None, True),
                 # An interpreter named by its absolute path is no file of the checkout to read (test_remote_admit's probe).
                 ([sys.executable, "scripts/step.sh"], shell, False), ([sys.executable, "-c", "pass"], None, True)]
        for command, text, warned in cases:
            with self.subTest(command=command, text=text), tempfile.TemporaryDirectory() as directory:
                if text is not None:
                    (Path(directory) / "scripts").mkdir()
                    (Path(directory) / "scripts/step.sh").write_text(text)
                (Path(directory) / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                    "integration": "direct-main", "lanes": {
                        "gate": {"command": ["true"], "timeout": 60},
                        "step": {"command": command, "resource": "self", "timeout": 60},
                        # A heavy lane that admits nothing is admitted by qk run, and is no self lane's concern.
                        "plain": {"command": ["xcodebuild", "test"], "resource": "heavy", "timeout": 60}}}))
                with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                        patch.object(cli, "source_identity", return_value={}), \
                        contextlib.redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli.main(["--project", directory, "doctor"]), 0)
                found = [warning for warning in json.loads(output.getvalue())["warnings"] if "self lane" in warning]
                self.assertEqual(len(found), int(warned), found)
                if warned:
                    self.assertIn("step is a self lane", found[0])
                    self.assertIn("scripts/step.sh" if text else "any file of the checkout", found[0])
