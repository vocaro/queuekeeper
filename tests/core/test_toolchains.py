import host_isolation  # noqa: F401

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from queuekeeper import cli, config, remote, toolchains


def declarations(directory):
    return {"compiler": {"paths": [str(directory)], "tools": {
        "demo": {"verify": {"command": ["demo", "--version"], "atLeast": "2.1"}}
    }}}


class Toolchains(unittest.TestCase):
    def test_parser_and_schema_include_verification(self):
        source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations("/opt/demo")}
        self.assertEqual(config.parse(json.dumps(source))["toolchains"], source["toolchains"])
        schema = json.loads((config.TOOLKIT_ROOT / "schemas/queuekeeper.schema.json").read_text())
        self.assertIn("toolchains", schema["properties"])
        for check in [{"command": "demo --version"}, {"command": ["./demo"]}, {"path": "relative"},
                      {"command": ["demo"], "atLeast": "latest"}, {"command": ["demo"], "install": ["brew"]}]:
            source["toolchains"]["compiler"]["tools"]["demo"]["verify"] = check
            with self.subTest(check=check), self.assertRaises(ValueError):
                config.parse(json.dumps(source))

    def test_python_import_configuration(self):
        source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations("/opt/demo")}
        settings = source["toolchains"]["compiler"]["tools"]["demo"]
        settings["verify"] = {"python": "python3", "imports": ["json", "xml.etree"]}
        self.assertEqual(config.parse(json.dumps(source))["toolchains"], source["toolchains"])
        for modules in ([], "json", ["a..b"], ["a."], [".a"], ["a; import b"], [1], ["a.1b"]):
            settings["verify"]["imports"] = modules
            with self.subTest(modules=modules), self.assertRaises(ValueError):
                config.parse(json.dumps(source))
        settings["verify"] = {"python": "./python3", "imports": ["json"]}
        with self.assertRaises(ValueError):
            config.parse(json.dumps(source))

    def test_python_imports_use_selected_interpreter(self):
        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder)
            interpreter = bin_dir / "python3"
            interpreter.symlink_to(sys.executable)
            wanted = declarations(bin_dir)
            settings = wanted["compiler"]["tools"]["demo"]
            settings["verify"] = {"python": "python3", "imports": ["json", "xml.etree"]}
            base = {"PATH": "/usr/bin"}
            env = toolchains.environment(wanted, base)
            setup = toolchains.verify_each(wanted, base)
            self.assertEqual(setup, toolchains.verify(wanted, env))
            self.assertTrue(toolchains.passed(setup))
            self.assertEqual(setup["compiler"]["demo"]["path"], str(interpreter))
            settings["verify"]["imports"].append("queuekeeper_test_missing_module")
            failed = toolchains.verify(wanted, env)
            self.assertFalse(toolchains.passed(failed))
            self.assertEqual(failed, toolchains.verify_each(wanted, base))
            reading = failed["compiler"]["demo"]
            self.assertEqual(reading["path"], str(interpreter))
            self.assertEqual(reading["failedModule"], "queuekeeper_test_missing_module")
            line = next(toolchains.lines(failed))
            self.assertIn(str(interpreter), line)
            self.assertIn("failed import queuekeeper_test_missing_module", line)
            self.assertIn("repeat the check", line)

    def test_verification_and_path_and_latest_record(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            wanted = declarations(path)
            env = toolchains.environment(wanted, {"PATH": "/usr/bin"})
            self.assertEqual(env["PATH"], f"{path}:/usr/bin")
            self.assertEqual(toolchains.verify(wanted, env)["compiler"]["demo"]["verdict"], "missing")
            for version, verdict in [("2.0", "wrong version"), ("2.1.0", "ok")]:
                host_isolation.executable(path / "demo", f"#!/bin/sh\necho 'Demo {version}' >&2\n")
                result = toolchains.verify(wanted, env)
                self.assertEqual(result["compiler"]["demo"]["verdict"], verdict)
                toolchains.keep("Demo", "revision", result, path / "records")
            files = list((path / "records").iterdir())
            self.assertEqual(len(files), 1)
            last = json.loads(files[0].read_text())
            self.assertTrue(last["passed"])
            self.assertEqual(last["tools"]["demo"]["version"], "2.1.0")

    def test_off_path_and_broken_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            executable = path / ".local/bin/demo"
            executable.parent.mkdir(parents=True)
            host_isolation.executable(executable, "#!/bin/sh\nexit 7\n")
            check = {"command": ["demo"]}
            with patch.object(toolchains.Path, "home", return_value=path):
                result = toolchains.check_tool(check, {"PATH": "/usr/bin"})
                self.assertEqual(result["verdict"], "off PATH")
                self.assertEqual(result["path"], str(executable))
                imports = {"python": "demo", "imports": ["json"]}
                result = toolchains.check_tool(imports, {"PATH": "/usr/bin"})
                self.assertEqual(result["verdict"], "off PATH")
                self.assertTrue(toolchains.valid_reading(result, imports))
                self.assertFalse(toolchains.valid_reading({"verdict": "ok", "path": str(executable)}, imports))
            broken = toolchains.check_tool(check, {"PATH": str(executable.parent)})
            self.assertEqual(broken["verdict"], "unverified")
            self.assertEqual(broken["exitStatus"], 7)

    def test_placement_inspects_records_without_running_verification(self):
        config = {"name": "Demo", "toolchains": declarations("/opt/demo")}
        with patch.object(toolchains, "recorded", return_value={}), \
                patch.object(toolchains, "verify", side_effect=AssertionError("inspection executed a command")):
            self.assertIn("unverified", remote.toolchain_refusal(None, config, ["compiler"], recorded=True))
            self.assertIsNone(remote.toolchain_refusal(None, config, ["other"], recorded=True))

    def test_offer_passes_over_failure_and_retries_after_receiver_drift(self):
        reading = {"slots": 3, "slotsMax": 3, "busy": [], "busyLimit": 80, "cpuBusy": 10,
                   "labels": ["compiler"], "takes": {}}
        send = lambda host, kept: 0 if host == "third" else self.fail(f"sent to {host}")
        offered = remote.Offer("unit", "qk run unit", send, hosts=("first", "third"), labels=["compiler"])
        offered.toolchain_check = lambda host: "missing tool" if host == "first" else None
        with patch.object(remote, "reachable"), patch.object(remote, "capacity_there", return_value=reading), \
                patch.object(remote, "farm") as farm:
            farm.named.side_effect = lambda name: name
            self.assertEqual(offered.make(False), 0)
            self.assertIn("first", offered.unfit)
            offered.toolchain_check = lambda host: None
            def send_again(host, kept):
                if host == "first":
                    raise remote.ToolchainMisconfigured("drift", "repair")
                return 0
            offered.send = send_again
            self.assertEqual(offered.make(False), 0)
            self.assertIn("first", offered.unfit)
            offered.toolchain_check = lambda host: "missing tool"
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(offered.make(False), remote.MISCONFIGURED)

    def test_doctor_checks_only_labeled_macs_and_reports_actual_failure(self):
        config = {"name": "Demo", "toolchains": declarations("/opt/demo")}
        labels = {"labels": ["compiler"], "takes": {}}
        ok = {"compiler": {"demo": {"verdict": "ok", "path": "/opt/demo/demo", "version": "2.1", "atLeast": "2.1"}}}
        wrong = {"compiler": {"demo": {"verdict": "wrong version", "path": "/opt/demo/demo",
                                        "version": "1.0", "atLeast": "2.1"}}}
        with patch.object(remote.git_state, "git", side_effect=["a" * 40, json.dumps(config)] * 3), \
                patch.object(remote.farm, "destinations", return_value=("second", "unlabeled")), \
                patch.object(remote.farm, "named", side_effect=lambda host: host), \
                patch.object(remote, "settings_here", return_value=labels), \
                patch.object(remote, "capacity_there", side_effect=lambda host: labels if host == "second" else {"labels": [], "takes": {}}), \
                patch.object(toolchains, "verify_each", return_value=ok), patch.object(toolchains, "keep"), \
                patch.object(remote, "ask", side_effect=[ok, wrong, {}]) as ask, \
                patch.object(toolchains, "recorded", return_value=ok):
            self.assertEqual(remote.toolchain_doctor(Path("/project"), config), [])
            warnings = remote.toolchain_doctor(Path("/project"), config)
            self.assertEqual(len(warnings), 1)
            self.assertIn("second: compiler: demo: wrong version /opt/demo/demo (1.0, requires 2.1 or newer)", warnings[0])
            self.assertIn("qk remote setup --check", warnings[0])
            self.assertTrue(remote.toolchain_doctor(Path("/project"), config, check_only=True))
            self.assertTrue(ask.call_args.args[1]["recorded"])
            self.assertEqual(ask.call_count, 3)

    def test_incomplete_and_malformed_readings_are_unverified(self):
        config = {"name": "Demo", "toolchains": declarations("/opt/demo")}
        for result in [None, [], {"compiler": []}, {"compiler": {"demo": {"verdict": {}}}},
                       {"compiler": {"demo": {"verdict": "ok", "path": []}}},
                       {"compiler": {"demo": {"verdict": "ok", "path": "/opt/demo/demo"}}},
                       {"compiler": {"demo": {"verdict": "wrong version", "version": "1.0"}}}]:
            with self.subTest(result=result), patch.object(remote, "ask", return_value=result):
                self.assertIn("unverified", remote.toolchain_refusal("fake", config, ["compiler"]))
        with tempfile.TemporaryDirectory() as folder, patch.object(toolchains, "record_directory", return_value=Path(folder)):
            wanted = config["toolchains"]
            toolchains.keep("Demo", "revision", {"compiler": {"demo": {"verdict": "ok", "path": []}}}, declarations=wanted)
            self.assertEqual(toolchains.recorded("Demo", wanted), {})
            record = next(Path(folder).iterdir())
            record.write_text("[]")
            self.assertEqual(toolchains.recorded("Demo", wanted), {})

    def test_dispatch_checks_group_and_raw_requirements_before_snapshot(self):
        config = {"name": "Demo", "toolchains": declarations("/opt/demo"), "lanes": {
            "group": {"parallel": ["part"]}, "part": {"labels": ["compiler"]}}}
        with patch.object(remote, "toolchain_refusal", return_value="missing tool") as check, \
                patch.object(remote, "snapshot", side_effect=AssertionError("dispatch started")):
            for work, lane in [(["run", "group"], "group"), (["admit", "--label", "compiler", "--", "true"], None)]:
                with self.subTest(lane=lane), self.assertRaises(remote.ToolchainMisconfigured):
                    remote.execute(Path("/project"), config, "fake", work, lane=lane)
                self.assertEqual(tuple(check.call_args.args[2]), ("compiler",))

    def test_setup_checks_side_by_side_tools_independently(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(folder) / "old"
            second = Path(folder) / "new"
            first.mkdir()
            second.mkdir()
            host_isolation.executable(first / "demo", "#!/bin/sh\necho 'Demo 2.1'\n")
            host_isolation.executable(second / "demo", "#!/bin/sh\necho 'Demo 3.0'\n")
            old = declarations(first)["compiler"]
            new = declarations(second)["compiler"]
            new["tools"]["demo"]["verify"]["atLeast"] = "3.0"
            results = toolchains.verify_each({"old": old, "new": new}, {"PATH": "/usr/bin"})
            self.assertTrue(toolchains.passed(results))
            self.assertEqual(results["old"]["demo"]["path"], str(first / "demo"))
            self.assertEqual(results["new"]["demo"]["path"], str(second / "demo"))
            joined = {"old": old, "new": new}
            self.assertFalse(toolchains.passed(toolchains.verify(joined, toolchains.environment(joined, {"PATH": "/usr/bin"}))))

    def test_remote_check_pins_commit_and_requires_complete_answer(self):
        declaration = {"name": "Demo", "toolchains": declarations("/opt/demo")}
        verified = {"verdict": "ok", "path": "/opt/demo/demo", "version": "2.2", "atLeast": "2.1"}
        with patch.object(remote.git_state, "git", side_effect=["", "a" * 40, json.dumps(declaration)]) as git, \
                patch.object(remote, "ask", return_value={"compiler": {"demo": verified}}) as ask, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(remote.check_declared_toolchains(Path("/project"), "second", ["compiler"]), 0)
            self.assertEqual(git.call_args_list[1].args[-1], "origin/main^{commit}")
            request = ask.call_args.args[1]
            self.assertEqual(request["revision"], "a" * 40)
        with patch.object(remote.git_state, "git", side_effect=["b" * 40, json.dumps(declaration)]), \
                patch.object(remote, "ask", return_value={}), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(remote.check_declared_toolchains(Path("/project"), "second", ["compiler"], "branch"), 1)

    def test_lane_uses_declared_paths_and_refuses_missing_tool(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            marker = root / "ran"
            provisioned = root / "provisioned"
            declaration = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations(bin_dir), "lanes": {
                "provision": {"command": [sys.executable, "-c", f"import pathlib; pathlib.Path({str(provisioned)!r}).touch()"]},
                "unit": {"command": [sys.executable, "-c", f"import pathlib, shutil; pathlib.Path({str(marker)!r}).write_text(shutil.which('demo'))"],
                         "labels": ["compiler"]}
            }}
            (root / "queuekeeper.json").write_text(json.dumps(declaration))
            # The label is independently controlled by the Mac's settings.
            with patch.object(cli.remote, "here_unfit", return_value=None), \
                    patch.object(cli, "refresh_policy", return_value="policy"), \
                    patch.object(cli, "source_identity", return_value={}), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
                args = ["--project", str(root), "run", "--here", "unit"]
                self.assertEqual(cli.main(args), remote.MISCONFIGURED, said.getvalue())
                self.assertFalse(marker.exists())
                self.assertFalse(provisioned.exists())
                refused = json.loads((root / ".build/queuekeeper/unit/source.json").read_text())
                self.assertEqual(refused["outcome"], "not-run")
                self.assertEqual(refused["exitStatus"], 78)
                raw = ["--project", str(root), "admit", "--here", "--label", "compiler", "--", *declaration["lanes"]["unit"]["command"]]
                self.assertEqual(cli.main(raw), remote.MISCONFIGURED, said.getvalue())
                self.assertFalse(marker.exists())
                host_isolation.executable(bin_dir / "demo", "#!/bin/sh\necho 'Demo 2.1'\n")
                self.assertEqual(cli.main(args), 0, said.getvalue())
                self.assertTrue(provisioned.exists())
                marker.unlink()
                self.assertEqual(cli.main(raw), 0, said.getvalue())
            self.assertEqual(Path(marker.read_text()).resolve(), (bin_dir / "demo").resolve())

