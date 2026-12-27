"""`qk android cargo`: the NDK's compilers named to Cargo, and its programs run on a pool emulator (cargo.py and
cargo_runner.py). Cargo and adb are stand-ins: the emulator's shell is this Mac's, in a folder of the test's."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import config, plugins
from queuekeeper_android import cargo, doctor, sdk, settings

PINNED, OTHER = "29.0.14206865", "30.0.16248370"
# adb -s SERIAL shell LINE runs LINE here, with none of this Mac's variables but its own two, and push SOURCE
# FOLDER/ copies. The word LOSE makes it as adb is when the emulator stops during a program: it exits 255, and
# nothing answers after it.
ADB = r"""#!/bin/sh
[ "$1" = -s ] && [ "$2" = emulator-5580 ] || { echo "no serial: $*" >&2; exit 9; }
shift 2
[ -e "$FAKE/lost" ] && { echo "device 'emulator-5580' not found" >&2; exit 1; }
case "$1" in
  push) cp -R "$2" "$3" ;;
  shell) shift
    case "$*" in *LOSE*) touch "$FAKE/lost"; exit 255 ;; esac
    env -i PATH="$PATH" FAKE="$FAKE" sh -c "$*" ;;
esac
"""
# Cargo stands in with the script the test names: it runs a program as Cargo does, through the runner of its target.
CARGO = r"""#!/bin/sh
echo "$*" >> "$FAKE/asked"
if [ "$1" = locate-project ]; then echo "$FAKE/project/Cargo.toml"; exit 0; fi
env > "$FAKE/environment"
run() { "$CARGO_TARGET_AARCH64_LINUX_ANDROID_RUNNER" "$@"; }
. "$FAKE/script"
"""


def ndk(folder, version, api=24):
    tools = folder / "toolchains/llvm/prebuilt/darwin-x86_64/bin"
    tools.mkdir(parents=True)
    (folder / "source.properties").write_text(f"Pkg.Desc = Android NDK\nPkg.Revision = {version}\n")
    for prefix, _ in cargo.TARGETS.values(): host_isolation.executable(tools / f"{prefix}{api}-clang", "#!/bin/sh\n")
    return tools


class Pool:
    """The emulator pool: its one member, and what was taken and released."""
    taken, released, refused = [], [], None

    def __init__(self, name, owner, **_): self.name = name

    def take(self, image, device, *, purpose, boot_timeout):
        if Pool.refused: raise TimeoutError(Pool.refused)
        Pool.taken.append((self.name, device, purpose))
        return SimpleNamespace(key="Example_1", serial="emulator-5580", process=None)

    def release(self, lease, *, outcome): Pool.released.append(outcome)


class CargoTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.fake = Path(held.name).resolve()
        self.root, self.device = self.fake / "project", self.fake / "device"
        (self.root / "crate").mkdir(parents=True)
        (self.root / "Cargo.toml").write_text("[workspace]\n")
        self.tools = ndk(self.fake / "sdk/ndk" / PINNED, PINNED)
        for name, text in (("adb", ADB), ("cargo", CARGO)): host_isolation.executable(self.fake / name, text)
        self.program("tests", 'echo "$PWD $*"')
        self.settings = {"ndk": PINNED}
        Pool.taken, Pool.released, Pool.refused = [], [], None
        environment = {**os.environ, "FAKE": str(self.fake), "CARGO": str(self.fake / "cargo"),
                       "CARGO_HOME": str(self.fake / "home"), "ANDROID_HOME": str(self.fake / "sdk")}
        for name in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT", "CARGO_BUILD_TARGET", cargo.DEBUG, cargo.RESULTS_VARIABLE):
            environment.pop(name, None)
        for patched in (patch.dict(os.environ, environment, clear=True), patch.object(sdk, "DEFAULTS", ()),
                        patch.object(cargo, "RUSTUP", ()),
                        patch.object(sdk, "java_home", return_value=None),
                        patch.object(sdk, "tool", lambda name, environ=None: str(self.fake / name)),
                        patch.object(cargo.adb, "prop", return_value="arm64-v8a"),
                        patch.object(cargo, "FOLDER", str(self.device)),
                        patch.object(cargo.emulator_pool, "Pool", Pool), contextlib.chdir(self.root / "crate")):
            patched.__enter__()
            self.addCleanup(patched.__exit__, None, None, None)

    def program(self, name, text):
        host_isolation.executable(self.fake / name, f"#!/bin/sh\n{text}\n")

    def cargo(self, script, *words):
        """(the status, what was printed) of `qk android cargo`, whose Cargo does what script says."""
        (self.fake / "script").write_text(script)
        (self.root / "queuekeeper.json").write_text(json.dumps({"emulatorPool": "Example",
                                                                "android": {"cargo": self.settings}}))
        # Its programs print to the real standard output, so that is what is read.
        with (self.fake / "printed").open("w+") as printed, contextlib.redirect_stderr(StringIO()) as errors:
            kept = os.dup(1), os.dup(2)
            os.dup2(printed.fileno(), 1), os.dup2(printed.fileno(), 2)
            try: status = cargo.main(["--owner", "S", *(words or ("test",))], str(self.root))
            finally:
                for at, descriptor in enumerate(kept, 1): os.dup2(descriptor, at), os.close(descriptor)
            printed.seek(0)
            return status, printed.read() + errors.getvalue()

    def environment(self):
        return dict(line.split("=", 1) for line in (self.fake / "environment").read_text().splitlines() if "=" in line)

    def test_cargo_gets_the_ndks_tools_and_no_emulator_is_taken_when_nothing_runs(self):
        status, printed = self.cargo("exit 0", "build", "--release", "-p", "one")
        self.assertEqual((status, Pool.taken, Pool.released), (0, [], []))
        self.assertIn("build --release -p one\n", (self.fake / "asked").read_text())
        found = self.environment()
        arm = str(self.tools / "armv7a-linux-androideabi24-clang")
        self.assertEqual((found["CARGO_TARGET_ARMV7_LINUX_ANDROIDEABI_LINKER"], found["CC_armv7_linux_androideabi"],
                          found["CXX_armv7_linux_androideabi"], found["AR_armv7_linux_androideabi"]),
                         (arm, arm, arm + "++", str(self.tools / "llvm-ar")))
        self.assertEqual((found["CARGO_BUILD_TARGET"], found[cargo.DEBUG]), (cargo.TARGET, "line-tables-only"))
        self.assertIn(PINNED, printed)

    def test_a_target_and_an_api_level_of_the_callers_are_kept(self):
        ndk(self.fake / "sdk/ndk" / OTHER, OTHER, api=31)
        self.settings = {"ndk": OTHER}
        self.cargo("exit 0", "--api", "31", "build", "--target=x86_64-linux-android")
        found = self.environment()
        self.assertNotIn("CARGO_BUILD_TARGET", found)
        self.assertTrue(found["CC_x86_64_linux_android"].endswith("x86_64-linux-android31-clang"))

    def test_rustups_cargo_comes_before_another_on_the_path(self):
        os.environ.pop("CARGO")
        for folder in ("brew", "rustup"):
            for name in ("cargo", "rustup")[:1 if folder == "brew" else 2]:
                (self.fake / folder).mkdir(exist_ok=True)
                host_isolation.executable(self.fake / folder / name, f"#!/bin/sh\necho {folder} >> $FAKE/ran\n")
        os.environ["PATH"] = os.pathsep.join([str(self.fake / "brew"), os.environ["PATH"]])
        self.cargo("")
        with patch.object(cargo, "RUSTUP", (str(self.fake / "brew"), str(self.fake / "rustup"))): self.cargo("")
        self.assertEqual(list(dict.fromkeys((self.fake / "ran").read_text().split())), ["brew", "rustup"])

    def test_debug_information_the_project_or_the_caller_chose_is_left_alone(self):
        with patch.dict(os.environ, {cargo.DEBUG: "full"}):
            self.cargo("exit 0")
            self.assertEqual(self.environment()[cargo.DEBUG], "full")
        chosen = "[profile.dev]\ndebug = 1\n"
        for path in (self.root / "Cargo.toml", self.root / ".cargo/config.toml", self.fake / "home/config.toml"):
            with self.subTest(path=path):
                before = path.read_text() if path.exists() else ""
                path.parent.mkdir(exist_ok=True)
                path.write_text(before + chosen)
                _, printed = self.cargo("exit 0")
                self.assertNotIn(cargo.DEBUG, self.environment())
                self.assertIn(str(path), printed)
                path.write_text(before)

    def test_every_program_runs_on_one_emulator_which_is_released(self):
        status, printed = self.cargo('run "$FAKE/tests" one "two  words" "it\'s" && run "$FAKE/tests" again')
        self.assertEqual(status, 0, printed)
        self.assertIn(f"{self.device}/checkout/crate one two  words it's\n", printed)
        self.assertIn(f"{self.device}/checkout/crate again\n", printed)
        self.assertEqual(Pool.taken, [("Example", "pixel_8", "qk android cargo test")])
        self.assertEqual(Pool.released, ["Ran qk android cargo test"])
        self.assertEqual(list((self.device / "programs").iterdir()), [])

    def test_runners_started_at_once_share_the_emulator(self):
        status, printed = self.cargo('for n in 1 2 3 4 5 6; do run "$FAKE/tests" $n & done; wait')
        self.assertEqual((status, len(Pool.taken)), (0, 1), printed)
        self.assertEqual(printed.count("checkout/crate "), 6)

    def test_the_programs_status_is_cargos_to_judge(self):
        self.program("fails", "exit 101")
        self.program("aborts", "kill -ABRT $$")
        self.program("as-adb", "exit 255")
        self.assertEqual(self.cargo('run "$FAKE/fails"')[0], 101)
        self.assertEqual(self.cargo('run "$FAKE/aborts"')[0], 134)
        self.assertEqual(self.cargo('run "$FAKE/as-adb"')[0], 255)
        self.assertEqual(self.cargo("exit 101")[0], 101)       # a build that failed
        self.assertEqual(self.cargo("kill -TERM $$")[0], 143)

    def test_the_projects_files_and_variables_reach_the_program(self):
        fonts = self.fake / "some fonts"
        fonts.mkdir()
        (fonts / "a.txt").write_text("a font")
        (self.root / "tests/fixtures").mkdir(parents=True)
        (self.root / "tests/fixtures/b.txt").write_text("a fixture")
        (self.root / "crate/own.txt").write_text("in the checkout")
        self.program("reads", 'cat "$EXAMPLE_REPOSITORY/tests/fixtures/b.txt" "$EXAMPLE_FONTS/a.txt" "$EXAMPLE_OWN"; '
                              'echo "; $EXAMPLE_FONTS; $EXAMPLE_WORD; $RUST_BACKTRACE; [$SECRET]"; '
                              'echo x > "$TMPDIR/x"')
        self.settings |= {"files": ["tests/fixtures"], "pass": ["EXAMPLE_*"],
                          "environment": {"EXAMPLE_REPOSITORY": "{checkout}"}}
        with patch.dict(os.environ, {"EXAMPLE_FONTS": str(fonts), "EXAMPLE_WORD": "a word", "RUST_BACKTRACE": "1",
                                     "EXAMPLE_OWN": str(self.root / "crate/own.txt"), "SECRET": "kept here",
                                     "EXAMPLE_REPOSITORY": str(self.root)}):
            status, printed = self.cargo('run "$FAKE/reads"')
        self.assertEqual(status, 0, printed)
        self.assertIn("a fixturea fontin the checkout; "
                      f"{self.device}/passed/EXAMPLE_FONTS/some fonts; a word; 1; []\n", printed)
        self.assertFalse((self.device / "checkout/Cargo.toml").exists())

    def test_a_passed_folder_is_copied_even_where_a_program_already_runs(self):
        (self.root / "crate/own.txt").write_text("in the crate")
        self.program("reads", 'cat "$EXAMPLE_CRATE/own.txt"')
        self.settings |= {"pass": ["EXAMPLE_CRATE"]}
        with patch.dict(os.environ, {"EXAMPLE_CRATE": str(self.root / "crate")}):
            status, printed = self.cargo('run "$FAKE/reads"')
        self.assertEqual(status, 0, printed)
        self.assertIn("in the crate", printed)

    def test_the_emulators_own_work_is_no_programs_progress(self):
        held = []
        @contextlib.contextmanager
        def reporting(output, idle):
            held.append((Path(output).is_file(), idle))
            yield
            held.append(len(Pool.released))
        with patch.object(cargo.processes, "reporting", reporting), \
                patch.object(cargo, "emulator_processes", return_value={7: "its start"}):
            self.cargo('run "$FAKE/tests"')
        self.assertEqual(held, [(True, {7: "its start"}), 0], "registered until just before the emulator is released")

    def test_a_variable_that_names_a_folder_around_the_checkout_copies_nothing(self):
        self.settings |= {"pass": ["EXAMPLE_HOME"]}
        with patch.dict(os.environ, {"EXAMPLE_HOME": str(self.fake)}):
            status, printed = self.cargo('run "$FAKE/tests"')
        self.assertEqual(status, 3)
        self.assertIn("EXAMPLE_HOME", printed)
        self.assertFalse((self.device / "passed").exists())

    def test_what_is_not_a_programs_failure_is_unmeasured(self):
        lost = self.cargo('run "$FAKE/tests" LOSE')
        self.assertEqual(lost[0], 3, "adb's own status is not the program's")
        self.assertIn("not found", lost[1])
        self.assertEqual(Pool.released, ["Ran qk android cargo test"])
        (self.fake / "lost").unlink()
        with patch.object(cargo.adb, "prop", return_value="x86_64"):
            self.assertIn("programs do not run on", self.cargo('run "$FAKE/tests"')[1])
        Pool.refused = "no member booted"
        status, printed = self.cargo('run "$FAKE/tests"; run "$FAKE/tests"; exit 101')
        self.assertEqual(status, 3)
        self.assertIn("no member booted", printed)
        os.environ["CARGO"] = str(self.fake / "absent")
        self.assertEqual(self.cargo("exit 0")[0], 3)

    def test_an_interrupted_run_releases_the_emulator(self):
        with patch.object(cargo.adb, "prop", side_effect=KeyboardInterrupt):
            status, printed = self.cargo('run "$FAKE/tests"')
        self.assertEqual((status, Pool.released), (130, ["Ran qk android cargo test"]), printed)
        self.assertNotIn("Traceback", printed)

    def test_a_program_that_failed_outranks_an_emulator_that_was_lost_after_it(self):
        self.program("fails", "exit 101")
        self.assertEqual(self.cargo('run "$FAKE/fails"; run "$FAKE/tests" LOSE; exit 101')[0], 101)

    def test_a_missing_ndk_says_how_to_install_it_and_runs_nothing(self):
        self.settings = {"ndk": OTHER}
        status, printed = self.cargo("exit 0", "build")
        self.assertEqual(status, 3)
        self.assertIn(f"sdkmanager --install 'ndk;{OTHER}'", printed)
        self.assertFalse((self.fake / "asked").exists())
        self.settings = {"ndk": PINNED, "api": 99}
        status, printed = self.cargo("exit 0", "build")
        self.assertEqual(status, 3)
        self.assertIn("no compiler for API level 99", printed)

    def test_the_pinned_ndk_is_found_in_any_sdk_folder(self):
        ndk(self.fake / "brew/ndk" / OTHER, OTHER)
        ndk(self.fake / "own", "28.0.1")
        with patch.object(sdk, "DEFAULTS", (str(self.fake / "absent"), str(self.fake / "brew"))):
            self.assertEqual(sdk.ndk(OTHER), (self.fake / "brew/ndk" / OTHER, OTHER))
            self.assertEqual(sdk.ndk(PINNED)[1], PINNED)
            self.assertEqual(sdk.ndk()[1], OTHER)
            with patch.dict(os.environ, {"ANDROID_NDK_HOME": str(self.fake / "own")}):
                self.assertEqual(sdk.ndk()[1], "28.0.1")
                self.assertEqual(sdk.ndk(PINNED)[1], PINNED)


class SettingTests(unittest.TestCase):
    def parsed(self, declared, **lane):
        lanes = {"rust": {"command": ["scripts/qk", "android", "cargo", "test"], **lane}}
        return config.parse(json.dumps({"schemaVersion": 1, "name": "App", "plugins": ["queuekeeper_android"],
                                        "android": {"cargo": declared}, "lanes": lanes}))

    def test_what_the_configuration_takes(self):
        whole = {"ndk": PINNED, "api": 31, "files": ["tests/fixtures"], "pass": ["A_*", "B"], "environment": {"C": "d"}}
        self.assertEqual(settings.cargo(self.parsed(whole)), whole)
        self.assertEqual(settings.cargo(self.parsed({})), settings.CARGO)
        self.assertEqual(settings.cargo({}), settings.CARGO)
        for wrong in ({"ndk": "r29"}, {"ndk": 29}, {"api": "24"}, {"api": True}, {"api": 0}, {"files": ["../x"]},
                      {"files": ["/x"]}, {"files": [""]}, {"files": "x"}, {"pass": ["*"]}, {"pass": ["A*B"]},
                      {"environment": {"A B": "c"}}, {"environment": {"A": 1}}, {"other": 1}, []):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "android.cargo"): self.parsed(wrong)

    def test_a_lane_that_runs_it_takes_no_sandbox(self):
        with self.assertRaisesRegex(ValueError, "rust.sandbox cannot be: its command runs qk android cargo"):
            self.parsed({}, sandbox=True)
        self.assertIsNone(settings.sandbox_refusal({"command": ["cargo", "test"]}))

    def test_doctor_names_a_pinned_ndk_that_is_missing(self):
        with patch.object(sdk, "tool"), patch.object(sdk, "java_home", return_value="/jdk"), \
                patch.object(sdk, "roots", return_value=[]), patch.dict(os.environ):
            for name in sdk.NDK_VARIABLES: os.environ.pop(name, None)
            self.assertEqual(doctor.warnings(None, {"android": {}}), [])
            self.assertIn(f"ndk;{PINNED}", doctor.warnings(None, {"android": {"cargo": {"ndk": PINNED}}})[0])

    def test_it_is_admitted_when_started_by_hand(self):
        self.assertIn(("android", "cargo"), plugins.RUNNERS)

    def test_the_variables_it_reads_from_the_shell_are_the_set_ones_that_pass_names(self):
        reads = plugins.CALLER_VARIABLES["android", "cargo"]
        config = self.parsed({"pass": ["A_*", "B"], "environment": {"A_REPOSITORY": "{checkout}"}})
        shell = {"A_FONTS": "/fonts", "B": "", "A_REPOSITORY": "/here", "BC": "1", "RUST_LOG": "debug"}
        self.assertEqual(reads(config, shell), ["A_FONTS", "B"])
        self.assertEqual(reads(config, {"BC": "1", "RUST_LOG": "debug"}), [])
        self.assertEqual(reads(self.parsed({}), shell), [])


if __name__ == "__main__":
    unittest.main()
