"""A build whose Mac reports the Metal Toolchain missing is the Mac's fault, and its lane ends unmeasured; a Metal
compile error, or the same words printed by a test, still fails the lane (vocaro/queuekeeper#682)."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import host_isolation
from host_isolation import stretched
from queuekeeper import cli, lane_results, plugins
from queuekeeper_apple import missing_toolchain, stale_modules, stale_toolchain

# What `swift test` printed on 2026-12-25 on a Mac without the component, with the paths shortened.
SAID = "cannot execute tool 'metal' due to missing Metal Toolchain"
ERROR = f"error: error: {SAID}; use: xcodebuild -downloadComponent MetalToolchain"
FAILED = "error: CompileMetalFile Sources/Lib/FoilSticker.metal failed with a nonzero exit code. Command line:"
MOUNT = "/var/run/com.apple.security.cryptexd/mnt/com.apple.MobileAsset.MetalToolchain-v27.3.47.0.KvKoUX"
SPAWN = f"error: unable to spawn process '{MOUNT}/Metal.xctoolchain/usr/bin/metal' (No such file or directory)"
STALE = "error: 'Lib.h' has been modified since the module file '{}/ModuleCache/Lib.pcm' was built"
# What each STANDIN_MODE makes the stand-in build tool print, run by run, the last one again after that; all but
# "built" end with status 65.
OUTPUTS = {
    "missing": [["Building for debugging...", ERROR, FAILED, "error: Build failed"]],
    "compile": [["Sources/Lib/FoilSticker.metal:12:5: error: use of undeclared identifier 'colour'", FAILED]],
    # A test that prints the message, as its own line, before it fails.
    "tested": [["Test Suite 'All tests' started at 2026-12-28 10:00:00.000.", ERROR,
                "Test Suite 'All tests' failed at 2026-12-28 10:00:01.000."]],
    "swift-testing": [["\N{WHITE DIAMOND} Test run started.", ERROR, "Test run with 1 test failed after 0.1 seconds"]],
    # A rerun for another cause that then reports the toolchain missing.
    "stale-then-missing": [[STALE], [ERROR, FAILED]],
    "remounted-then-missing": [[SPAWN, FAILED], [ERROR, FAILED]],
    "built": [["Build complete!"]],
}
STANDIN = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path
    count = Path(os.environ["STANDIN_COUNT"])
    runs = len(count.read_text()) if count.exists() else 0
    count.write_text("x" * (runs + 1))
    mode = os.environ["STANDIN_MODE"]
    outputs = json.loads(os.environ["STANDIN_OUTPUTS"])[mode]
    print("\\n".join(outputs[min(runs, len(outputs) - 1)]).replace("{}", os.getcwd()))
    sys.exit(0 if mode == "built" else 65)
""")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="missing-toolchain-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.checkout, self.tools, self.count = self.root / "checkout", self.root / "tools", self.root / "count"
        self.checkout.mkdir()
        self.tools.mkdir()
        for tool in stale_modules.TOOLS: host_isolation.executable(self.tools / tool, STANDIN)
        self.results = self.root / "results"

    def variables(self, mode):
        return {"PATH": os.pathsep.join([str(self.tools), os.environ.get("PATH", os.defpath)]),
                "STANDIN_COUNT": str(self.count), "STANDIN_MODE": mode, "STANDIN_OUTPUTS": json.dumps(OUTPUTS)}

    def runs(self):
        return len(self.count.read_text()) if self.count.exists() else 0


class Reading(unittest.TestCase):
    def test_only_a_tools_own_error_says_the_toolchain_is_missing(self):
        self.assertEqual(missing_toolchain.error(f"Building\n{ERROR}\n{FAILED}"), SAID)
        self.assertEqual(missing_toolchain.error(f"error: {SAID}; use: something else"), SAID)
        self.assertEqual(missing_toolchain.error(ERROR.replace("'metal'", "'metallib'")),
                         SAID.replace("'metal'", "'metallib'"))
        for other in ("", FAILED, SPAWN, SAID, f'XCTAssertEqual failed: ("{ERROR}") is not equal to ("")',
                      "Sources/Lib/FoilSticker.metal:12:5: error: use of undeclared identifier 'colour'"):
            with self.subTest(other): self.assertIsNone(missing_toolchain.error(other))

    def test_the_fault_quotes_the_fix_and_does_not_claim_the_component_is_missing(self):
        words = missing_toolchain.fault("swift", SAID)
        for said in ("its Mac's fault, not the commits'", "`xcodebuild -downloadComponent MetalToolchain`",
                     "`xcrun --no-cache metal --version`", "cache may be stale"):
            self.assertIn(said, words)

    def test_the_fault_recorded_in_a_lanes_results_has_its_own_kind(self):
        with tempfile.TemporaryDirectory() as results:
            self.assertIsNone(missing_toolchain.host_fault(results))
            missing_toolchain.record_fault("why", results)
            self.assertIsNone(stale_toolchain.host_fault(results))
            fault = plugins.host_fault(results)
        self.assertEqual((fault, fault.kind), ("why", plugins.HOST_MISSING_TOOL))


class Wrapper(Fixture):
    def wrapped(self, mode, tool="swift"):
        return subprocess.run([str(stale_modules.SHIMS / tool), "build"], cwd=self.checkout,
                              env=stale_modules.environment({**os.environ, **self.variables(mode),
                                                             stale_modules.RESULTS_VARIABLE: str(self.results)}, self.checkout),
                              capture_output=True, text=True, timeout=stretched(60))

    def test_a_missing_toolchain_is_recorded_and_the_build_not_run_again(self):
        for tool in stale_modules.TOOLS:
            with self.subTest(tool=tool):
                shutil.rmtree(self.results, ignore_errors=True)
                self.count.unlink(missing_ok=True)
                finished = self.wrapped("missing", tool)
                self.assertEqual((finished.returncode, self.runs()), (65, 1), finished.stderr)
                self.assertIn(f"{missing_toolchain.NOTICE}: {tool} failed with", finished.stderr)
                self.assertEqual(missing_toolchain.host_fault(self.results), missing_toolchain.fault(tool, SAID))

    def test_a_compile_error_or_a_tests_own_output_records_nothing(self):
        for mode in ("compile", "tested", "swift-testing"):
            with self.subTest(mode=mode):
                self.count.unlink(missing_ok=True)
                finished = self.wrapped(mode)
                self.assertEqual((finished.returncode, self.runs()), (65, 1), finished.stderr)
                self.assertNotIn(missing_toolchain.NOTICE, finished.stderr)
                self.assertFalse(self.results.exists())

    def test_a_rerun_for_another_cause_that_reports_it_is_recorded_too(self):
        plan = self.checkout / ".build/Intermediates.noindex/XCBuildData/abc.xcbuilddata/manifest.json"
        for mode in ("stale-then-missing", "remounted-then-missing"):
            with self.subTest(mode=mode):
                shutil.rmtree(self.results, ignore_errors=True)
                self.count.unlink(missing_ok=True)
                (self.checkout / "ModuleCache").mkdir(exist_ok=True)
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text(MOUNT)
                finished = self.wrapped(mode)
                self.assertEqual((finished.returncode, self.runs()), (65, 2), finished.stderr)
                self.assertNotIn("the same error again", finished.stderr)
                self.assertEqual(missing_toolchain.host_fault(self.results), missing_toolchain.fault("swift", SAID))


class Lane(Fixture):
    """qk run's lane, its compileFirst step, and a group's lanes, as the gate of 2026-12-25 was."""

    def setUp(self):
        super().setUp()
        passed = ["/bin/sh", "-c", "echo 'Ran 1 tests'"]
        (self.checkout / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Project", "lanes": {
            "tests": {"command": ["swift", "test"], "resource": "heavy"},
            "compiled": {"command": passed, "resource": "heavy", "compileFirst": ["xcodebuild", "build-for-testing"]},
            "other": {"command": passed, "resource": "heavy"},
            "broken": {"command": ["/bin/sh", "-c", "echo 'a check failed'; exit 1"], "resource": "heavy"},
            "gate": {"parallel": ["tests", "other"], "resource": "heavy"},
            "gate-broken": {"parallel": ["tests", "broken"], "resource": "heavy"}}}))

    def run_lane(self, name, mode):
        with patch.dict(os.environ, {**self.variables(mode), "HEAVY_POLL_SECONDS": "0.01"}), \
                patch.object(cli, "source_identity", return_value={}), \
                patch.object(cli, "refresh_policy", return_value=None), \
                contextlib.redirect_stderr(StringIO()) as error, contextlib.redirect_stdout(StringIO()):
            status = cli.main(["--project", str(self.checkout), "run", "--here", name])
        receipt = json.loads((self.checkout / ".build/queuekeeper" / name / "source.json").read_text())
        return status, error.getvalue(), receipt

    def test_a_lane_or_group_whose_mac_lacks_the_toolchain_is_unmeasured(self):
        for name in ("tests", "compiled", "gate"):
            with self.subTest(lane=name):
                status, error, receipt = self.run_lane(name, "missing")
                self.assertEqual(status, lane_results.UNMEASURED, error)
                self.assertEqual(receipt["outcome"], "unmeasured")
                self.assertIn("`xcodebuild -downloadComponent MetalToolchain`", receipt["error"])
                self.assertEqual(receipt["unmeasured"], [receipt["error"]])
                self.assertIs(receipt["hostFault"], True)
                self.assertEqual(receipt["hostFaultKind"], plugins.HOST_MISSING_TOOL)
                self.assertIn(f"failed on {cli.this_mac()} for the Mac's fault", error)
        self.assertEqual({lane: said["outcome"] for lane, said in receipt["lanes"].items()},
                         {"tests": "unmeasured", "other": "passed"})

    def test_a_group_with_a_lane_that_failed_by_itself_still_fails(self):
        status, error, receipt = self.run_lane("gate-broken", "missing")
        self.assertEqual(status, 1, error)
        self.assertEqual(receipt["outcome"], "failed")
        self.assertNotIn("hostFault", receipt)

    def test_a_compile_error_or_a_tests_own_output_still_fails_the_lane(self):
        for name, mode in (("compiled", "compile"), ("tests", "compile"), ("tests", "tested"), ("gate", "compile")):
            with self.subTest(lane=name, mode=mode):
                status, error, receipt = self.run_lane(name, mode)
                self.assertNotIn(status, (0, lane_results.UNMEASURED), error)
                self.assertNotIn("hostFault", receipt)


class Group(unittest.TestCase):
    def test_a_group_is_its_macs_fault_only_when_every_unmeasured_lane_is(self):
        missing = plugins.HostFault("missing", plugins.HOST_MISSING_TOOL)
        stale = plugins.HostFault("stale", plugins.HOST_BUILD_CACHE)
        members = {"a": {"status": 3}, "b": {"status": 3}, "c": {"status": 0}}
        same = cli.group_faulted(3, members, {"a": missing, "b": missing})
        self.assertEqual((same, same.kind), ("missing", plugins.HOST_MISSING_TOOL))
        mixed = cli.group_faulted(3, members, {"a": missing, "b": stale})
        self.assertEqual(mixed, "missing; stale")
        self.assertNotIsInstance(mixed, plugins.HostFault)
        self.assertIsNone(cli.group_faulted(3, members, {"a": missing}))
        self.assertIsNone(cli.group_faulted(1, members, {"a": missing, "b": missing}))
        self.assertIsNone(cli.group_faulted(3, {}, {}))


if __name__ == "__main__":
    unittest.main()
