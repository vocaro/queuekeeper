import host_isolation  # noqa: F401

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from queuekeeper import cli, config, remote, toolchain_install, toolchains


def declarations(directory):
    return {"compiler": {"paths": [str(directory)], "tools": {
        "demo": {"verify": {"command": ["demo", "--version"], "atLeast": "2.1"}}
    }}}


class Toolchains(unittest.TestCase):
    def test_parser_and_schema_include_verification(self):
        source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations("/opt/demo")}
        self.assertEqual(config.parse(json.dumps(source))["toolchains"], source["toolchains"])
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertIn("toolchains", schema["properties"])
        for check in [{"command": "demo --version"}, {"command": ["./demo"]}, {"path": "relative"},
                      {"command": ["demo"], "atLeast": "latest"}, {"command": ["demo"], "version": "4.3.x"},
                      {"command": ["demo"], "version": 26}, {"path": "/opt/demo", "version": "1"},
                      {"command": ["demo"], "atLeast": "1", "version": "1"}, {"command": ["demo"], "precededBy": "x"},
                      {"command": ["demo"], "version": "1", "precededBy": " "}, {"command": ["demo"], "install": ["brew"]}]:
            source["toolchains"]["compiler"]["tools"]["demo"]["verify"] = check
            with self.subTest(check=check), self.assertRaises(ValueError):
                config.parse(json.dumps(source))

    def test_a_version_parses_unless_homebrew_cannot_promise_it(self):
        source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations("/opt/demo")}
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        described = next(choice["properties"] for choice in schema["properties"]["toolchains"]["additionalProperties"][
            "properties"]["tools"]["additionalProperties"]["properties"]["verify"]["oneOf"] if "command" in choice["properties"])
        self.assertEqual(set(described), {"command", "precededBy", *toolchains.RULES})
        formula = lambda package: {"provider": "brew", "package": package}
        for provider, wanted, valid in [
                ({}, "4.3.2", True), ({"provider": "command", "install": ["rustup", "1.95"]}, "1.95", True),
                (formula("node@26"), "26", True), (formula("tap/tools/python@3.12"), "3.12", True), (formula("python@3.12"), "3", True),
                (formula("node@26"), "26.1", False), (formula("node@26"), "2", False), (formula("node"), "26", False),
                (formula("cmake"), "4.3.2", False), ({"provider": "brew-cask", "package": "quarto"}, "1.11", False)]:
            verify = {"command": ["demo", "--version"], "version": wanted, "precededBy": "demo"}
            source["toolchains"]["compiler"]["tools"]["demo"] = {**provider, "verify": verify}
            with self.subTest(provider=provider, wanted=wanted):
                if valid: self.assertEqual(config.parse(json.dumps(source))["toolchains"], source["toolchains"])
                else:
                    with self.assertRaisesRegex(ValueError, "versioned package.*or use the download provider"):
                        config.parse(json.dumps(source))

    def test_a_version_matches_whole_components(self):
        for rule, wanted, yes, no in [
                ("atLeast", "2.1", ["2.1", "2.1.0", "2.10", "3"], ["2.0.9", "2", "1.9"]),
                ("version", "4.3.2", ["4.3.2", "4.3.2.1"], ["4.3.20", "4.3.3", "4.3", "4.5.2"]),
                ("version", "21", ["21", "21.0.13"], ["2", "210", "22", "1.21"]),
                ("version", "3.12", ["3.12", "3.12.4"], ["3.1", "3.120", "3.13.0", "3", "4.3.12"])]:
            for found in yes + no:
                with self.subTest(rule=rule, wanted=wanted, found=found):
                    self.assertEqual(toolchains.meets({rule: wanted}, found), found in yes)

    def test_the_version_is_the_first_number_or_the_first_after_the_named_text(self):
        swift = "swift-driver version: 1.127.14.1 Apple Swift version 6.4.1 (swiftlang-6.4.1.2)"
        for output, preceded_by, version in [
                ("v26.12.1\n", None, "26.12.1"), ("rustc 1.95.0 (59807616e 2026-04-14)", None, "1.95.0"),
                ('openjdk version "21.0.13" 2026-10-20', None, "21.0.13"), ("no number", None, None),
                ("q2 (quarto 2) 2.0.55\n", None, "2"), ("q2 (quarto 2) 2.0.55\n", "(quarto 2)", "2.0.55"),
                (swift, None, "1.127.14.1"), (swift, "Apple Swift version", "6.4.1"), (swift, "Swift 7", None)]:
            with self.subTest(output=output, preceded_by=preceded_by):
                self.assertEqual(toolchains.printed_version(output, preceded_by), version)

    def test_a_version_rule_reports_the_tools_own_path_and_version(self):
        with tempfile.TemporaryDirectory() as folder:
            wanted = declarations(folder)
            settings = wanted["compiler"]["tools"]["demo"]
            host_isolation.executable(Path(folder) / "demo", "#!/bin/sh\necho 'demo 9 version 4.5.2'\n")
            for version, preceded_by, verdict, said in [
                    ("4.5.2", "version", "ok", "(4.5.2, requires 4.5.2)"), ("4", "version", "ok", "(4.5.2, requires 4)"),
                    ("4.3.2", "version", "wrong version", "(4.5.2, requires 4.3.2)"),
                    ("4", "release", "unverified", "(printed no version; requires 4)")]:
                settings["verify"] = {"command": ["demo", "--version"], "version": version, "precededBy": preceded_by}
                with self.subTest(version=version, preceded_by=preceded_by):
                    result = toolchains.verify_each(wanted, {"PATH": "/usr/bin"})
                    reading = result["compiler"]["demo"]
                    self.assertEqual((reading["verdict"], reading["path"]), (verdict, str(Path(folder) / "demo")))
                    self.assertTrue(toolchains.complete(wanted, result))
                    self.assertIn(said, next(toolchains.lines(result)))
                    if verdict == "unverified": continue
                    # A verdict that disagrees with its version, or a reading of another rule, is no reading.
                    flipped = {"ok": "wrong version", "wrong version": "ok"}[verdict]
                    self.assertFalse(toolchains.valid_reading({**reading, "verdict": flipped}, settings["verify"]))
                    self.assertFalse(toolchains.valid_reading(reading, {"command": ["demo"], "atLeast": version}))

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
        judged = lambda wrong: SimpleNamespace(tools=["compiler"], refusal=lambda host, reading: remote.Unfit(
            "missing tool") if host in wrong else None)
        offered.eligible = judged(["first"])
        with patch.object(remote, "reachable"), patch.object(remote, "capacity_there", return_value=reading), \
                patch.object(remote, "farm") as farm:
            farm.named.side_effect = lambda name: name
            self.assertEqual(offered.make(False), 0)
            self.assertIn("first", offered.unfit)
            offered.eligible = judged([])
            def send_again(host, kept):
                if host == "first":
                    raise remote.ToolchainMisconfigured("drift", "repair")
                return 0
            offered.send = send_again
            self.assertEqual(offered.make(False), 0)
            self.assertIn("first", offered.unfit)
            offered.eligible = judged(["first", "third"])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(offered.make(False), remote.MISCONFIGURED)

    def doctor(self, readings, *, check_only=False, excludes=None):
        """toolchain_doctor's warnings with this Mac and `second`, whose checks give readings, by name."""
        settings = {"name": "Demo", "toolchains": declarations("/opt/demo")}
        reading = {"labels": [], "takes": {}, "excludes": excludes or {}}
        with patch.object(remote.git_state, "git", side_effect=["a" * 40, json.dumps(settings)]), \
                patch.object(remote.farm, "destinations", return_value=("second",)), \
                patch.object(remote.farm, "named", side_effect=lambda host: host), \
                patch.object(remote, "settings_here", return_value=reading), \
                patch.object(remote, "capacity_there", return_value=reading), \
                patch.object(toolchains, "verify_each", return_value=readings[0]) as fresh, \
                patch.object(toolchains, "keep"), patch.object(toolchains, "recorded", return_value=readings[0]), \
                patch.object(remote, "ask", return_value=readings[1]) as ask:
            warnings = remote.toolchain_doctor(Path("/project"), settings, check_only=check_only)
        if check_only: fresh.assert_not_called()
        if ask.called: self.assertEqual(ask.call_args.args[1]["recorded"], check_only)
        return warnings

    def test_doctor_warns_of_a_toolchain_no_mac_passes_and_of_versions_that_differ(self):
        reading = lambda version, verdict="ok": {"compiler": {"demo": {
            "verdict": verdict, "path": "/opt/demo/demo", "version": version, "requires": "2.1 or newer"}}}
        wrong = reading("1.0", "wrong version")
        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                self.assertEqual(self.doctor([reading("2.1"), reading("2.1")], check_only=check_only), [])
                # Work goes where the check passes, so one Mac that fails is no fault.
                self.assertEqual(self.doctor([reading("2.1"), wrong], check_only=check_only), [])
                [none] = self.doctor([wrong, wrong], check_only=check_only)
                self.assertIn("no Mac passes the check of the toolchain compiler", none)
                self.assertIn("second: compiler: demo: wrong version /opt/demo/demo (1.0, requires 2.1 or newer)", none)
                [differs] = self.doctor([reading("2.1"), reading("2.4")], check_only=check_only)
                self.assertIn("compiler: demo differs between the Macs that pass its check (this Mac 2.1, second 2.4)", differs)
                self.assertIn("`qk remote setup --upgrade --toolchain compiler`", differs)
        [excluded] = self.doctor([reading("2.1"), reading("2.1")], excludes={"toolchains": {"compiler": "kept free"}})
        self.assertIn("exclude the toolchain compiler: kept free", excluded)

    def test_a_declared_label_becomes_a_toolchain_and_others_stay_labels(self):
        source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations("/opt/demo"), "labels": ["compiler"],
                  "lanes": {"unit": {"command": ["true"], "labels": ["unity-license"]}, "all": {"parallel": ["unit"]}}}
        lanes = config.parse(json.dumps(source))["lanes"]
        for name in ("unit", "all"):
            self.assertEqual(config.needed_labels(lanes, name), ("unity-license",))
            self.assertEqual(config.needed_toolchains(lanes, name), ("compiler",))
        del source["toolchains"]
        lanes = config.parse(json.dumps(source))["lanes"]
        self.assertEqual((config.needed_labels(lanes, "unit"), config.needed_toolchains(lanes, "unit")),
                         (("compiler", "unity-license"), ()))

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
            "group": {"parallel": ["part"]}, "part": {"toolchains": ["compiler"]}}}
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
        verified = {"verdict": "ok", "path": "/opt/demo/demo", "version": "2.2", "requires": "2.1 or newer"}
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

    def setup_here(self, root, *words):
        """(status, stdout, stderr) of `qk remote setup` words in the project at root, with another Mac out of reach."""
        with patch.object(remote, "ask", side_effect=AssertionError("asked another Mac")), \
                patch.object(remote, "ssh", side_effect=AssertionError("reached another Mac")), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            status = cli.main(["--project", str(root), "remote", "setup", *words])
        return status, output.getvalue(), error.getvalue()

    def test_setup_checks_plans_and_installs_for_this_mac(self):
        with tempfile.TemporaryDirectory() as folder:
            root, tools = Path(folder) / "project", Path(folder) / "bin"
            root.mkdir()
            tools.mkdir()
            source = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations(tools)}
            source["toolchains"]["compiler"]["tools"]["demo"].update(provider="command", install=["install-demo"])
            (root / "queuekeeper.json").write_text(json.dumps(source))
            named = ["--toolchain", "compiler", "--host"]
            verified = {"verdict": "ok", "path": str(tools / "demo"), "version": "2.2", "requires": "2.1 or newer"}
            with patch.object(remote.toolchain_plan, "committed", return_value=("Demo", "a" * 40, source["toolchains"])), \
                    patch.object(remote.toolchain_plan, "known", return_value=[]), \
                    patch.object(toolchains, "record_directory", return_value=Path(folder) / "records"), \
                    patch.dict("os.environ", {"QUEUEKEEPER_CHECKOUTS_DIR": folder}):
                status, output, _ = self.setup_here(root, "--check", *named, "here")
                self.assertEqual(status, 1, output)
                self.assertIn("compiler: demo: missing demo", output)
                host_isolation.executable(tools / "demo", "#!/bin/sh\necho 'Demo 2.2'\n")
                for name in ("here", "This"):
                    status, output, _ = self.setup_here(root, "--check", *named, name)
                    self.assertEqual((status, output.splitlines()), (0, [
                        f"setup: Demo at {'a' * 40} (origin/main), host here",
                        f"compiler: demo: ok {tools / 'demo'} (2.2, requires 2.1 or newer)"]))
                status, output, _ = self.setup_here(root, "--check", "--json", *named, "here")
                self.assertEqual((status, json.loads(output)), (0, {
                    "schemaVersion": 1, "project": "Demo", "host": "here", "revision": "a" * 40, "source": "origin/main",
                    "passed": True, "toolchains": {"compiler": {"demo": verified}}}))
                # Kept, as another Mac keeps it, for what reads the last check.
                self.assertEqual(toolchains.recorded("Demo", source["toolchains"]), {"compiler": {"demo": verified}})
                status, output, _ = self.setup_here(root, "--plan", *named, "here")
                self.assertEqual(status, 0, output)
                self.assertIn("run: install-demo", output)
                self.assertEqual(output.splitlines()[-1], "Reviewed revision: qk remote setup --toolchain compiler --host "
                                 f"here --rev {'a' * 40} --allow-shared-changes")
                self.assertEqual(json.loads(self.setup_here(root, "--plan", "--json", *named, "here")[1])["host"], "here")
            with patch.object(toolchain_install, "install", return_value=0) as install:
                self.assertEqual(self.setup_here(root, *named, "here", "--allow-shared-changes")[0], 0)
            self.assertEqual((install.call_args.args[1:], install.call_args.kwargs["approved"]), ((None, ["compiler"], None), True))
            for words, why in (["--host", "here"], "Name the toolchain to install"), \
                    (["cmake", "--host", "here"], "goes with declared toolchains only"), \
                    (["--check", "cmake", "--host", "here"], "goes with declared toolchains only"):
                with self.subTest(words=words):
                    status, _, error = self.setup_here(root, *words)
                    self.assertNotEqual(status, 0)
                    self.assertIn(why, error)

    def test_a_refusal_names_the_command_that_checks_its_mac(self):
        config = {"name": "Demo", "toolchains": {**declarations("/opt/demo"), "other": declarations("/opt/demo")["compiler"]}}
        reading = lambda verdict: {"demo": {"verdict": verdict, "executable": "demo"}}
        passing = {"demo": {"verdict": "ok", "path": "/opt/demo/demo", "version": "2.2", "requires": "2.1 or newer"}}
        for host, name in ((None, "here"), ("user@second.local", "second")):
            with self.subTest(host=host), patch.object(remote.farm, "named", return_value="second"), \
                    patch.object(toolchains, "keep"):
                for checks, labels in (({"compiler": reading("missing"), "other": passing}, ["compiler"]),
                                       ({}, ["compiler", "other"])):
                    with patch.object(remote, "ask", return_value=checks), patch.object(toolchains, "verify", return_value=checks):
                        refusal = remote.toolchain_refusal(host, config, ["compiler", "other"])
                    named = " ".join(f"--toolchain {label}" for label in labels)
                    self.assertIn(f"`qk remote setup --check {named} --host {name}`", refusal)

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
                self.assertIn("`qk remote setup --check --toolchain compiler --host here`", refused["error"])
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

