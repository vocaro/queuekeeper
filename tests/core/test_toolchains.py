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
        with patch.object(remote.git_state, "git", side_effect=["", "a" * 40, json.dumps(declaration)]) as git, \
                patch.object(remote, "ask", return_value={"compiler": {"demo": {"verdict": "ok"}}}) as ask, \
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
            declaration = {"schemaVersion": 1, "name": "Demo", "toolchains": declarations(bin_dir), "lanes": {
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
                refused = json.loads((root / ".build/queuekeeper/unit/source.json").read_text())
                self.assertEqual(refused["outcome"], "not-run")
                self.assertEqual(refused["exitStatus"], 78)
                raw = ["--project", str(root), "admit", "--here", "--label", "compiler", "--", *declaration["lanes"]["unit"]["command"]]
                self.assertEqual(cli.main(raw), remote.MISCONFIGURED, said.getvalue())
                self.assertFalse(marker.exists())
                host_isolation.executable(bin_dir / "demo", "#!/bin/sh\necho 'Demo 2.1'\n")
                self.assertEqual(cli.main(args), 0, said.getvalue())
                marker.unlink()
                self.assertEqual(cli.main(raw), 0, said.getvalue())
            self.assertEqual(Path(marker.read_text()).resolve(), (bin_dir / "demo").resolve())

