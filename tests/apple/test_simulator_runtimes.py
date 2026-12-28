"""The Apple plugin's plan for giving two Macs the same simulator runtimes (queuekeeper_apple.simulators.runtimes).
tests/integration/test_remote.py's RemoteRuntimeTests run it end to end through `qk remote setup --runtimes`."""
import ast
import base64
import contextlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import host_isolation  # first, as every test module
from queuekeeper import cli, offload_host, parameters, plugins, processes, remote
from queuekeeper_apple import command_options
from queuekeeper_mobile import command_options as mobile_options
from queuekeeper_apple.simulators import runtime_host, runtimes


def image(build, **record):
    return {"build": build, "file": f"/images/{build}.dmg", "sizeBytes": 1 << 30, "architectures": ["arm64"],
            "unreadable": None, "users": ["Example iPhone 1"], "state": "Ready", **record}


class PlanTests(unittest.TestCase):
    def plan(self, here, there, here_images, there_images):
        found = {runtimes.HERE: {"runtimes": here}, "fake": {"runtimes": there}}
        stores = {runtimes.HERE: {"images": here_images}, "fake": {"images": there_images}}
        return runtimes.runtime_plan(found, stores, "fake")

    def test_each_runtime_one_mac_lacks_is_copied_deleted_downloaded_or_named(self):
        plan = self.plan(["iOS 27.0 (A)", "iOS 27.1 (B)", "iOS 27.2 (C)", "xrOS 3.0 (D)", "Oddly named"], [],
                         [image("A"), image("B", users=[]),
                          image("C", file=None, unreadable="its image is not where simctl says"),
                          image("D", file=None, unreadable="no image")], [])
        how = {step["runtime"]: step["how"] for step in plan}
        self.assertEqual(how, {"iOS 27.0 (A)": "copy", "iOS 27.1 (B)": "delete", "iOS 27.2 (C)": "download",
                               "xrOS 3.0 (D)": None, "Oddly named": None})
        download = next(step for step in plan if step["how"] == "download")
        self.assertEqual(download["command"], ["xcodebuild", "-downloadPlatform", "iOS", "-buildVersion", "C",
                                               "-architectureVariant", "arm64"])
        self.assertEqual(download["command"], runtimes.download_command(download))
        self.assertIn("xcodebuild downloads no xrOS runtime", next(s for s in plan if s["build"] == "D")["why"])

    def test_the_download_command_follows_the_images_architectures(self):
        step = {"platform": "iOS", "build": "C"}
        for architectures, variant in [(["arm64"], ["-architectureVariant", "arm64"]),
                                       (["arm64", "x86_64"], ["-architectureVariant", "universal"]),
                                       ([], [])]:
            with self.subTest(architectures):
                self.assertEqual(runtimes.download_command({**step, "architectures": architectures}),
                                 ["xcodebuild", "-downloadPlatform", "iOS", "-buildVersion", "C", *variant])

    def test_differences_name_what_only_each_mac_lists(self):
        self.assertEqual(runtimes.runtime_differences(["a", "b"], ["b", "c"], "fake"),
                         ["only this Mac has a", "only fake has c"])
        self.assertEqual(runtimes.runtime_differences(["a"], ["a"], "fake"), [])


class DownloadTests(unittest.TestCase):
    developer = "/Xcode's Tools/Contents/Developer"
    arguments = ["xcodebuild", "-downloadPlatform", "iOS", "-buildVersion", "C"]

    def test_a_local_download_uses_the_selected_xcode_and_reports_the_status(self):
        step = {"target": runtimes.HERE, "runtime": "iOS 27.2 (C)", "command": self.arguments}
        with patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stdout(StringIO()) as output:
            running = spawn.return_value.__enter__.return_value
            running.stdout = ["xcodebuild: no such runtime is offered\n"]
            running.returncode = 70
            self.assertEqual(runtimes.download_runtime("fake", step, self.developer), 70)
        spawn.assert_called_once_with(["xcrun", *self.arguments], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, errors="replace",
                                      env={**os.environ, "DEVELOPER_DIR": self.developer})
        running.terminate.assert_not_called()
        self.assertEqual(output.getvalue(), "runtimes: this Mac: xcodebuild: no such runtime is offered\n")

    def test_a_stop_ends_a_remote_download_and_names_the_runtime(self):
        step = {"target": "fake", "runtime": "iOS 27.2 (C)", "command": self.arguments}
        options = ["-o", "HostName=fake-2.local", "-o", "HostKeyAlias=fake"]
        with patch.object(remote, "moved", return_value=options) as moved, \
                patch.object(remote, "environment", return_value={"EXAMPLE": "transport"}), \
                patch.object(processes, "requested", return_value=signal.SIGTERM), \
                patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stdout(StringIO()) as output:
            running = spawn.return_value.__enter__.return_value
            running.stdout = ["downloading\n"]
            with self.assertRaisesRegex(processes.Interrupted, r"Stopped by SIGTERM while downloading iOS 27.2 \(C\)"):
                runtimes.download_runtime("fake", step, self.developer)
        moved.assert_called_once_with("fake")
        command = remote.login(f"DEVELOPER_DIR={shlex.quote(self.developer)} "
                               f"{shlex.join(['xcrun', *self.arguments])}")
        spawn.assert_called_once_with([*remote.SSH, *options, "fake", command], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                      env={"EXAMPLE": "transport"})
        running.terminate.assert_called_once_with()
        self.assertEqual(output.getvalue(), "runtimes: fake: downloading\n")


class LeftOutTests(unittest.TestCase):
    def test_no_macs_runtimes_change_while_a_plugin_that_may_pin_one_is_left_out(self):
        with patch.object(plugins, "LEFT_OUT", ["example_kit"]), patch.object(runtimes, "bring_runtimes") as bring, \
                patch.object(runtimes, "runtime_lock") as lock, contextlib.redirect_stdout(StringIO()) as said:
            self.assertEqual(runtimes.match_runtimes("fake", check=False), 1)
        bring.assert_not_called()
        lock.assert_not_called()
        self.assertIn("example_kit", said.getvalue())


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        for registry in (plugins.COMMAND_OPTIONS, plugins.OPERATIONS):
            patcher = patch.dict(registry, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        mobile_options.register()
        for _ in range(2): command_options.register()

    def read(self, *words):
        return parameters.read(*cli.command_parser(True), list(words), Path.cwd())

    def test_remote_setup_runtimes_evens_out_the_runtimes_in_place_of_the_setup(self):
        with patch.object(remote, "chosen", side_effect=lambda host: f"chosen {host}"), \
                patch.object(runtimes, "match_runtimes", return_value=3) as match:
            self.assertIsNone(plugins.answer(None, {}, self.read("remote", "setup", "--check")))
            for words in (["numpy"], ["--import", "numpy"], ["--plan"], ["--toolchain", "tool"], ["--rev", "HEAD"], ["--json"]):
                with self.subTest(words), self.assertRaisesRegex(ValueError, "evens out only the simulator runtimes"):
                    plugins.answer(None, {}, self.read("remote", "setup", "--runtimes", *words))
            match.assert_not_called()
            self.assertEqual(plugins.answer(None, {}, self.read("remote", "setup", "--runtimes", "--check", "--host", "fake")), 3)
        match.assert_called_once_with("chosen fake", True)

    def test_a_series_becomes_the_lanes_own_arguments(self):
        words = lambda *given: plugins.lane_arguments(self.read("run", "tests", *given))
        self.assertEqual(words(), [])
        self.assertEqual(words("--repeat", "3", "--erase", "--only", "A/a", "--only", "B/b"),
                         ["--repeat", "3", "--erase", "--only", "A/a", "--only", "B/b"])
        self.assertEqual(words("--repeat", "1", "--template"), ["--repeat", "1", "--template"])
        with self.assertRaisesRegex(ValueError, "at least 1 run"): words("--repeat", "0")
        for given in (["--erase"], ["--template"], ["--only", "A/a"]):
            with self.subTest(given), self.assertRaisesRegex(ValueError, "give --repeat N too"): words(*given)


class ReceivedNameTests(unittest.TestCase):
    def test_a_build_that_is_no_file_name_of_its_own_is_refused_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            staging = Path(folder) / "staging"
            for build in ("../elsewhere", "/tmp/x", "a/b", "", "22A1.."):
                with self.subTest(build=build):
                    self.assertIn("is no runtime build", runtime_host.receive(BytesIO(b"x"), staging, build, 1, "/X.app"))
            self.assertFalse(staging.exists())


class HostProgramTests(unittest.TestCase):
    """The runtime inventory and images' host program, which core remote.ask sends whole to another Mac."""

    def test_the_selected_xcodes_runtime_listing(self):
        with tempfile.TemporaryDirectory() as developer:
            listing = json.dumps({"runtimes": [
                {"name": "iOS 27", "buildversion": "B", "isAvailable": True},
                {"name": "iOS 26", "buildversion": "P", "isAvailable": False},
                {"name": "iOS 27", "buildversion": "A", "isAvailable": True},
            ]})
            for version, listed, expected in [("Xcode 27", listing, ["iOS 27 (A)", "iOS 27 (B)"]),
                                              ("Xcode 27", '{"runtimes": [null]}', None), (None, None, None)]:
                with self.subTest(version=version, listed=listed), \
                        patch.object(runtime_host, "output", side_effect=[version, listed]) as output:
                    self.assertEqual(runtime_host.answer({"toolchain": developer}),
                                     {"xcode": version, "runtimes": expected})
                    environment = {**os.environ, "DEVELOPER_DIR": developer}
                    self.assertEqual(output.call_args_list[0].args, (["xcrun", "xcodebuild", "-version"], environment))
                    self.assertEqual(output.call_count, 2 if version else 1)
                    if version:
                        self.assertEqual(output.call_args.args,
                                         (["xcrun", "simctl", "list", "runtimes", "-j"], environment))

    def test_the_default_xcode_and_selected_runtimes_inventory(self):
        listing = json.dumps({"runtimes": [{"name": "iOS 27", "buildversion": "B", "isAvailable": True},
                                           {"name": "iOS 26", "buildversion": "P", "isAvailable": False}]})
        with patch.object(runtime_host, "output", side_effect=["/Default.app", listing, "Xcode 26"]) as output:
            self.assertEqual(runtime_host.inventory("/X.app", "Xcode 27"),
                             {"xcode": "Xcode 27", "defaultDeveloperDir": "/Default.app", "defaultXcode": "Xcode 26",
                              "runtimes": ["iOS 27 (B)"]})
        self.assertEqual(output.call_args_list[0].args, (["xcode-select", "-p"],))
        # With no Xcode selected there are no runtimes to list, and with no default, no default Xcode.
        with patch.object(runtime_host, "output", side_effect=[None]) as output:
            self.assertEqual(runtime_host.inventory(None, None),
                             {"xcode": None, "defaultDeveloperDir": None, "defaultXcode": None, "runtimes": None})
        self.assertEqual(output.call_count, 1)

    def test_the_inventory_request_reads_the_selected_xcode_first(self):
        with patch.object(runtime_host, "xcode_version", return_value="Xcode 27") as version, \
                patch.object(runtime_host, "inventory", return_value={"runtimes": []}) as inventory:
            self.assertEqual(runtime_host.answer({"inventory": "/X.app"}), {"runtimes": []})
        version.assert_called_once_with("/X.app")
        inventory.assert_called_once_with("/X.app", "Xcode 27")

    def test_the_runtime_plan_uses_the_plugins_toolchain_program(self):
        here = {"xcode": "Xcode 27", "runtimes": ["iOS 27 (A)"]}
        there = {"xcode": "Xcode 27", "runtimes": []}
        with patch.object(runtime_host, "selected_toolchain", return_value=here) as selected, \
                patch.object(remote, "ask", return_value=there) as ask:
            self.assertEqual(runtimes.toolchains("fake", "/X.app"), {runtimes.HERE: here, "fake": there})
        selected.assert_called_once_with("/X.app")
        ask.assert_called_once_with("fake", {"toolchain": "/X.app"}, program=runtimes.PROGRAM)

    def test_another_macs_images_are_asked_of_the_plugins_own_program(self):
        sent = []
        def ssh(host, script, **options):
            sent.append(script)
            return subprocess.CompletedProcess(script, 0, stdout='{"images": [], "free": 1, "left": []}\n', stderr="")
        with patch.object(remote, "ssh", side_effect=ssh), patch.object(runtimes, "runtime_pins", return_value=["P"]):
            self.assertEqual(runtimes.runtime_images("fake", "fake", "/X.app"), {"images": [], "free": 1, "left": []})
        program, request = shlex.split(sent[0])[2:]
        packed = re.search(r"b64decode\('([^']+)'\)", program).group(1)
        self.assertEqual(zlib.decompress(base64.b64decode(packed)).decode(), runtimes.PROGRAM.read_text())
        self.assertEqual(json.loads(request), {"images": "/X.app", "staging": runtimes.RUNTIME_STAGING, "clear": False,
                                               "pinned": ["P"]})

    def test_a_delete_there_is_asked_of_the_plugins_program_and_here_runs_it_here(self):
        with patch.object(remote, "ask", return_value={"problem": None}) as ask, \
                patch.object(runtimes, "runtime_pins", return_value=["P"]):
            self.assertIsNone(runtimes.delete_runtime("fake", "fake", "/X.app", "B"))
        ask.assert_called_once_with("fake", {"deleteRuntime": {"developer": "/X.app", "build": "B", "pinned": ["P"]}},
                                    program=runtimes.PROGRAM)
        with patch.object(runtime_host, "delete_runtime", return_value="in use") as delete, \
                patch.object(runtimes, "runtime_pins", return_value=["P"]):
            self.assertEqual(runtimes.delete_runtime("fake", runtimes.HERE, "/X.app", "B"), "in use")
        delete.assert_called_once_with("/X.app", "B", ["P"])

    def test_the_host_program_imports_only_the_standard_library_and_runs_on_python_3_9(self):
        source = runtimes.PROGRAM.read_text()
        tree = ast.parse(source, feature_version=(3, 9))
        found = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                 for alias in node.names}
        found |= {node.module.split(".")[0] for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) and node.level == 0}
        self.assertTrue(found <= sys.stdlib_module_names, found - sys.stdlib_module_names)
        self.assertFalse(any(isinstance(node, ast.ImportFrom) and node.level for node in ast.walk(tree)))


class MixedVersionTests(unittest.TestCase):
    """A core and an Apple plugin from either side of the move of the runtime images into the plugin."""

    def test_a_newer_core_refuses_an_older_plugins_reads_by_name(self):
        # An older plugin read the images or ran a download through core remote.
        for name in ("runtime_images", "send_runtime", "fetch_runtime", "download_runtime"):
            with self.subTest(name):
                self.assertFalse(hasattr(remote, name))
                with self.assertRaisesRegex(AttributeError, "moved to the Apple plugin's simulators.runtimes; use the "
                                            "core and its plugins from the same Queuekeeper revision"):
                    getattr(remote, name)
        with self.assertRaisesRegex(AttributeError, "has no attribute 'no_such_name'"):
            remote.no_such_name

    def test_a_receiver_refuses_an_older_plugins_request_instead_of_running_it_as_a_plan(self):
        # An older plugin asks offload_host.py itself, which now answers none of these requests.
        for request, read in [({"deleteRuntime": {"developer": "/X.app", "build": "B"}}, "problem"),
                              ({"images": "/X.app", "staging": "s", "clear": False}, "error"),
                              ({"receive": {"staging": "s", "build": "B", "size": 1, "developerDir": "/X.app"}},
                               "failed")]:
            with self.subTest(next(iter(request))), tempfile.TemporaryDirectory() as home:
                done = subprocess.run([sys.executable, "-I", offload_host.__file__, json.dumps(request)],
                                      input="", capture_output=True, text=True, cwd=home,
                                      env={**os.environ, "HOME": home}, timeout=host_isolation.stretched(30))
                self.assertEqual(done.returncode, 0, done.stderr)
                answer = json.loads(done.stdout.strip().splitlines()[-1])
                self.assertIn("no longer answers", answer[read])
                self.assertIn("the Apple plugin answers it", answer[read])
                self.assertEqual(os.listdir(home), [])

    def test_the_plugin_asks_an_older_core_for_the_images_it_still_holds(self):
        # A core from before send_file lists, deletes and copies the images itself.
        calls = []
        record = lambda name, value=None: (lambda *arguments: calls.append((name, arguments)) or value)
        with patch.object(remote, "send_file"), \
                patch.object(remote, "runtime_images", create=True, side_effect=record("images", {"images": []})), \
                patch.object(remote, "send_runtime", create=True, side_effect=record("send")), \
                patch.object(remote, "fetch_runtime", create=True, side_effect=record("fetch")), \
                patch.object(offload_host, "delete_runtime", create=True, side_effect=record("delete here")), \
                patch.object(remote, "ask", side_effect=lambda *arguments, **options: calls.append(
                    ("ask", arguments, options)) or {"problem": None}), \
                patch.object(runtimes, "runtime_pins", return_value=[]):
            del remote.send_file
            self.assertTrue(runtimes.older_core())
            self.assertEqual(runtimes.runtime_images("fake", "fake", "/X.app"), {"images": []})
            runtimes.send_runtime("fake", image("B"), "/X.app", None)
            runtimes.fetch_runtime("fake", image("B"), "/X.app", None)
            runtimes.delete_runtime("fake", runtimes.HERE, "/X.app", "B")
            runtimes.delete_runtime("fake", "fake", "/X.app", "B")
        self.assertEqual([call[0] for call in calls], ["images", "send", "fetch", "delete here", "ask"])
        # The older core's own offload_host.py answers the delete there: no program of the plugin's is sent.
        self.assertEqual(calls[-1][2], {})
        self.assertFalse(runtimes.older_core())


if __name__ == "__main__":
    unittest.main()
