"""The simulator matrix's fake tools and the test case that runs it over them (vocaro/queuekeeper#743): stand-ins for
xcrun, xcodebuild and xcodegen, a device record and an admission of each test's own, and the helpers that more than one
class of apple.test_simulator_matrix uses."""
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation
from host_isolation import stretched

USES = ("queuekeeper_apple",)   # the runner in fake_axverify, which a --voiceover run loads, uses its speech helpers

ENG = Path(__file__).resolve().parents[2] / "scripts/qk"
# A stand-in for AXVerify's package, which a --voiceover run imports and an ordinary run never does.
FAKE_AXVERIFY = Path(__file__).resolve().with_name("fake_axverify")


class Followed:
    """A started process's output, read as it comes, so that a test can wait for a line.

    A run that is to wait for a lock its test holds says so before it does anything else, so the test
    waits for that line before it lets go, not a fixed time: on a loaded host the interpreter alone can
    take longer than a second to start, and a lock let go before the run asks for it is never waited for
    (#180)."""

    def __init__(self, process):
        self.process, self.lines, self.changed = process, [], threading.Condition()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        # Closed here, by its only reader: Popen closes a pipe only in communicate.
        with self.process.stdout as output:
            for line in output:
                with self.changed:
                    self.lines.append(line)
                    self.changed.notify_all()
        with self.changed:
            self.lines.append(None)
            self.changed.notify_all()

    def wait_for(self, text, test):
        """Until a line holds text; fails the test if the output ends or a stretched minute passes first."""
        deadline = time.monotonic() + stretched(60)
        with self.changed:
            while not any(line is not None and text in line for line in self.lines):
                test.assertNotIn(None, self.lines, f"the run ended without saying {text!r}: {self.text()}")
                remaining = deadline - time.monotonic()
                test.assertGreater(remaining, 0, f"the run never said {text!r}: {self.text()}")
                self.changed.wait(remaining)

    def text(self):
        return "".join(line for line in self.lines if line is not None)

    def communicate(self, timeout):
        """All of the output once the process ends, as Popen.communicate's first value."""
        self.process.wait(timeout=timeout)
        self.reader.join(timeout=timeout)
        with self.changed: return self.text()

# Stand-ins for xcrun simctl and xcodebuild that record what they were asked to do in FAKE_STATE,
# where each simulator is a file of its name, type, runtime, state and last use. A device type
# named in FAKE_TEST_FAIL, FAKE_UNMEASURED or FAKE_NO_TESTS fails its tests, reports an unmeasured
# test or runs none. Each test run waits until FAKE_MEET devices have started testing,
# or fails after FAKE_MEET_LIMIT seconds. They start without site (-S), which they never use and a run of
# dozens of them would pay for each time.
XCRUN = textwrap.dedent("""\
    #!/usr/bin/env python3 -S
    import datetime, json, os, pathlib, shutil, sys, uuid
    state = pathlib.Path(os.environ["FAKE_STATE"])
    devices = state / "devices"
    devices.mkdir(parents=True, exist_ok=True)
    tool, action, *rest = sys.argv[1:]
    if tool == "xcresulttool":
        if action == "export":
            bundle = pathlib.Path(rest[rest.index("--path") + 1])
            output = pathlib.Path(rest[rest.index("--output-path") + 1])
            if not (bundle / "diagnostics").is_dir(): sys.exit(1)
            shutil.copytree(bundle / "diagnostics", output)
            sys.exit(0)
        # The record the fake xcodebuild left in the bundle, as xcresulttool prints it; none, a failure.
        what, bundle = rest[1], pathlib.Path(rest[rest.index("--path") + 1])
        record = bundle / f"{what}.json"
        if not record.exists(): sys.exit(f"Error: {bundle} is not a result bundle")
        print(record.read_text())
        sys.exit(0)
    if tool == "devicectl":
        # devicectl's audio and VoiceOver state of a simulator: volume 60 and VoiceOver off until set.
        verb, what, udid = rest[0], rest[1], rest[rest.index("--device") + 1]
        with (state / "devicectl.log").open("a") as log: log.write(" ".join(rest) + "\\n")
        path = devices / udid
        value = json.loads(path.read_text())
        if verb == "settings":
            if what == "audio": value["volume"] = int(rest[rest.index("--volume") + 1])
            else: value["voiceover"] = "--enable" in rest
            path.write_text(json.dumps(value))
        print(json.dumps({"result": {"volume": value.get("volume", 60)} if what == "audio" else
                                    {"enabled": value.get("voiceover", False)}}))
        sys.exit(0)
    with (state / "simctl.log").open("a") as log: log.write(" ".join([action, *rest]) + "\\n")
    def device(udid): return json.loads((devices / udid).read_text())
    def change(udid, **values):
        # Another take can list the devices while this one boots.
        temporary = state / f"{udid}-{os.getpid()}"
        temporary.write_text(json.dumps({**device(udid), **values}))
        temporary.replace(devices / udid)
    def kind(udid): return device(udid)["type"].rsplit(".", 1)[-1]
    if action == "create":
        udid = str(uuid.uuid4()).upper()
        (devices / udid).write_text(json.dumps({"name": rest[0], "type": rest[1], "runtime": rest[2],
                                                "state": "Shutdown"}))
        print(udid)
    elif action == "boot":
        if device(rest[0])["state"] != "Shutdown": sys.exit("Unable to boot device in current state: Booted")
        change(rest[0], state="Booted", lastUsedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
    elif action == "shutdown":
        if os.environ.get("FAKE_SHUTDOWN_DELAY"):
            # A slow shutdown, with when it began and ended, so that a test can tell whether shutdowns overlapped.
            import time
            began = time.monotonic()
            time.sleep(float(os.environ["FAKE_SHUTDOWN_DELAY"]))
            with (state / "shutdown-times.log").open("a") as times: times.write(f"{rest[0]} {began} {time.monotonic()}\\n")
        if os.environ.get("FAKE_SHUTDOWN_FAIL") and device(rest[0])["state"] == "Booted":
            sys.exit("simctl: could not shut down the booted device")
        change(rest[0], state="Shutdown")
    elif action == "erase":
        if device(rest[0])["state"] != "Shutdown": sys.exit("Unable to erase contents and settings in current state")
        if os.environ.get("FAKE_ERASE_KIND") == kind(rest[0]):
            import time
            marker = os.environ["FAKE_ERASE_WAIT"]
            deadline = time.monotonic() + float(os.environ["FAKE_MEET_LIMIT"])
            while not (state / marker).exists():
                if time.monotonic() >= deadline: sys.exit(f"the reset waited for {marker}")
                time.sleep(0.05)
            (state / f"reset-saw-{marker}").touch()
        if "defaults" in device(rest[0]): change(rest[0], defaults={})
    elif action == "spawn" and rest[1] == "log":
        # VoiceOver's log stream: a speech request among other entries, then nothing until it is stopped, when it
        # says so in simctl.log.
        import signal, time
        (state / f"stream-{rest[0]}.pid").write_text(str(os.getpid()))
        def ended(number, frame):
            with (state / "simctl.log").open("a") as log: log.write(f"stream ended {rest[0]} {signal.Signals(number).name}\\n")
            (state / f"stream-ready-{rest[0]}").unlink(missing_ok=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, ended)
        signal.signal(signal.SIGINT, ended)
        print('Filtering the log data using "process == \\"vot\\" OR process == \\"MauiAUSP\\""')
        print("Timestamp               Ty Process[PID:TID]")
        print("2026-11-26 10:00:00.000 Db vot[41:1a2] [com.apple.VoiceOverTouch:Speech] SEND req:0x1 OutputRequest: <0x1>")
        print("    Action: 'One Button'")
        print("2026-11-26 10:00:00.001 Db MauiAUSP[42:1b] rendered 512 frames")
        print("2026-11-26 10:00:00.002 Db vot[41:1a2] [com.apple.VoiceOverTouch:Speech] Action: 'Button'")
        sys.stdout.flush()
        (state / f"stream-ready-{rest[0]}").touch()
        while os.getppid() != 1: time.sleep(0.05)
        sys.exit("the stream was left behind by its run")
    elif action == "spawn" and rest[1] == "notifyutil":
        # SpringBoard's published state: its ringer on, as a member's is.
        print(f"{rest[3]} 1")
    elif action == "spawn" and rest[1] == "defaults":
        # A setting in the simulator's preferences, which an erase clears; a kind in FAKE_DEFAULTS_IGNORED
        # takes the write and still reads unset.
        settings, key = device(rest[0]).get("defaults", {}), rest[3] + " " + rest[4]
        if rest[2] == "write":
            change(rest[0], defaults={**settings, key: {"true": "1", "false": "0"}.get(rest[-1], rest[-1])})
        elif key not in settings or kind(rest[0]) in os.environ.get("FAKE_DEFAULTS_IGNORED", ""):
            sys.exit(f"The domain/default pair of ({rest[3]}, {rest[4]}) does not exist")
        elif rest[2] == "delete":
            change(rest[0], defaults={name: value for name, value in settings.items() if name != key})
        else:
            print(settings[key])
    elif action == "delete":
        (devices / rest[0]).unlink()
    elif action == "list" and rest[0] == "devicetypes":
        print(json.dumps({"devicetypes": [{"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro",
                                           "name": "iPhone 17 Pro"},
                                          {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPad-Air-13-inch-M4",
                                           "name": "iPad Air 13-inch (M4)"}]}))
    elif action == "list":
        listing = {}
        for path in devices.iterdir():
            value = json.loads(path.read_text())
            listing.setdefault(value["runtime"], []).append({"udid": path.name, "deviceTypeIdentifier": value["type"],
                                                             "isAvailable": True, **value})
        print(json.dumps({"devices": listing}))
""")
# A stand-in for xcodegen that records its working directory and arguments, and fails with FAKE_XCODEGEN_FAIL.
XCODEGEN = textwrap.dedent("""\
    #!/usr/bin/env python3 -S
    import json, os, pathlib, sys
    state = pathlib.Path(os.environ["FAKE_STATE"])
    with (state / "xcodegen.log").open("a") as log: log.write(json.dumps([os.getcwd(), *sys.argv[1:]]) + "\\n")
    if os.environ.get("FAKE_XCODEGEN_FAIL"): sys.exit("Spec validation error: a target has a missing source")
""")
IPHONE, IPAD = "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro","com.apple.CoreSimulator.SimDeviceType.iPad-Air-13-inch-M4"
RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-0"
XCODEBUILD = textwrap.dedent("""\
    #!/usr/bin/env python3 -S
    import json, os, pathlib, sys, time
    state = pathlib.Path(os.environ["FAKE_STATE"])
    arguments = sys.argv[1:]
    action = next(word for word in arguments if word in {"build-for-testing", "test-without-building"})
    value = lambda flag: arguments[arguments.index(flag) + 1]
    with (state / "xcodebuild.log").open("a") as log: log.write(json.dumps(sys.argv[1:]) + "\\n")
    with (state / "xcodebuild-env.log").open("a") as log:
        log.write(json.dumps({"action": action, **{name: value for name, value in os.environ.items()
                                                   if "PROJECT_" in name or "SYSTEM_VIEWS" in name}}) + "\\n")
    if action == "build-for-testing":
        if os.environ.get("FAKE_ERASE_KIND"): (state / "build-started").touch()
        if os.environ.get("FAKE_BUILD_FAIL"): sys.exit("** TEST BUILD FAILED **")
        # FAKE_BUILD_WAIT holds the build until a file of that name appears in FAKE_STATE.
        while os.environ.get("FAKE_BUILD_WAIT") and not (state / os.environ["FAKE_BUILD_WAIT"]).exists():
            time.sleep(0.05)
        # FAKE_STALE_BUILDS builds report a stale module, each after recording the module folder it found,
        # and FAKE_STALE_THEN_FAIL makes the build after them fail on something else.
        modules = pathlib.Path(value("-derivedDataPath")) / "Build/Intermediates.noindex/SwiftExplicitPrecompiledModules"
        builds = state / "builds"
        count = int(builds.read_text()) + 1 if builds.exists() else 1
        builds.write_text(str(count))
        with (state / "modules.log").open("a") as log: log.write(f"{modules.exists()}\\n")
        if count <= int(os.environ.get("FAKE_STALE_BUILDS", "0")):
            print("error: file 'include/resvg.h' has been modified since the module file 'm.pcm' was built")
            sys.exit("** TEST BUILD FAILED **")
        if os.environ.get("FAKE_STALE_THEN_FAIL"):
            print("error: cannot find 'resvg_options_load_font_faces' in scope")
            sys.exit("** TEST BUILD FAILED **")
        products = pathlib.Path(value("-derivedDataPath")) / "Build/Products"
        products.mkdir(parents=True, exist_ok=True)
        (products / f"{value('-scheme')}_iphonesimulator27.0-arm64.xctestrun").write_text("{}")
        print("** TEST BUILD SUCCEEDED **")
        sys.exit(0)
    udid = value("-destination").split("id=")[1]
    kind = json.loads((state / "devices" / udid).read_text())["type"].rsplit(".", 1)[-1]
    # FAKE_TESTS: the bundle's tests, which -enumerate-tests lists and a test run with -only-testing counts.
    every = json.loads(os.environ.get("FAKE_TESTS", "[]"))
    only = [a.split(":", 1)[1] for a in arguments if a.startswith("-only-testing:")]
    skip = [a.split(":", 1)[1] for a in arguments if a.startswith("-skip-testing:")]
    chosen = lambda test, names: any(test == name or test.startswith(name + "/") for name in names)
    selected = [test for test in every if (not only or chosen(test, only)) and not chosen(test, skip)]
    if "-enumerate-tests" in arguments:
        enumeration_failure = os.environ.get("FAKE_ENUMERATE_FAIL")
        if enumeration_failure and enumeration_failure != "after-listing":
            sys.exit("xcodebuild: error: enumeration failed")
        pathlib.Path(value("-test-enumeration-output-path")).write_text(json.dumps({"errors": [], "values": [{
            "enabledTests": [{"identifier": test} for test in selected],
            "disabledTests": [{"identifier": test} for test in every if test not in selected]}]}))
        (state / "listed").write_text(str(time.monotonic()))
        # FAKE_ENUMERATE_LINGER holds the listing's xcodebuild open until that many shards have started, and a
        # few seconds more, or for 30 s when they never do, and then says when it ended.
        if lingering := int(os.environ.get("FAKE_ENUMERATE_LINGER", "0")):
            starts, limit = pathlib.Path(os.environ["FAKE_SHARD_STARTS"]), time.monotonic() + 30
            while time.monotonic() < limit and not (starts.exists() and len(starts.read_text().split()) >= lingering):
                time.sleep(0.05)
            time.sleep(3)
            (state / "listing-ended").write_text(str(time.monotonic()))
        if enumeration_failure:
            sys.exit("xcodebuild: error: enumeration failed after writing the listing")
        sys.exit(0)
    if os.environ.get("FAKE_SHARD_STARTS"):
        with open(os.environ["FAKE_SHARD_STARTS"], "a") as starts: starts.write(f"{time.monotonic()}\\n")
    bundle = pathlib.Path(value("-resultBundlePath"))
    if bundle.exists(): sys.exit(f"Existing file at -resultBundlePath {bundle}")
    bundle.mkdir(parents=True)
    deadline = time.monotonic() + float(os.environ.get("FAKE_MEET_LIMIT", "60"))
    # FAKE_VOICEOVER_LOG: the member's log stream has written and can be stopped before its tests start.
    while os.environ.get("FAKE_VOICEOVER_LOG") and not (state / f"stream-ready-{udid}").exists():
        if time.monotonic() > deadline: sys.exit(f"{kind}'s log stream never started")
        if os.getppid() == 1: sys.exit(f"{kind} was left behind by its run")
        time.sleep(0.05)
    (state / f"testing-{udid}").touch()
    while len(list(state.glob("testing-*"))) < int(os.environ.get("FAKE_MEET", "1")):
        if time.monotonic() > deadline: sys.exit(f"{kind} never met the other devices")
        if os.getppid() == 1: sys.exit(f"{kind} was left behind by its run")
        time.sleep(0.05)
    if kind in os.environ.get("FAKE_NO_TESTS", ""): sys.exit(0)
    # FAKE_FAIL_RUN and FAKE_UNMEASURED_RUN name one test run of a kind, KIND:N, the Nth to reach here.
    # Counted only when asked for: a series runs one test of a kind at a time, and shards of a kind do not.
    run_number = 0
    if os.environ.get("FAKE_FAIL_RUN") or os.environ.get("FAKE_UNMEASURED_RUN"):
        runs_file = state / f"runs-{kind}"
        run_number = int(runs_file.read_text()) + 1 if runs_file.exists() else 1
        runs_file.write_text(str(run_number))
    at_run = lambda name: f"{kind}:{run_number}" in os.environ.get(name, "").split(",")
    if os.environ.get("FAKE_VOICEOVER"):
        # A speech probe's phrase; on a kind in FAKE_VOICEOVER_LEFT_ON it leaves VoiceOver on, and on one in
        # FAKE_UNMUTED the simulator's volume comes back while it runs.
        print("VOICEOVER_EVENT 2026-11-06T00:00:00.000Z touch: One Button")
        record = state / "devices" / udid
        value = json.loads(record.read_text())
        if kind in os.environ.get("FAKE_VOICEOVER_LEFT_ON", ""): value["voiceover"] = True
        if kind in os.environ.get("FAKE_UNMUTED", ""): value["volume"] = 60
        record.write_text(json.dumps(value))
        # Its tests run on until the runner, which reads the volume meanwhile, has muted it again.
        while kind in os.environ.get("FAKE_UNMUTED", ""):
            try:
                if json.loads(record.read_text())["volume"] == 0: break
            except ValueError: pass  # Read as the stand-in devicectl wrote it.
            if time.monotonic() > deadline: sys.exit(f"{kind} was never muted again")
            time.sleep(0.05)
    if scenario := json.loads(os.environ.get("FAKE_XCTEST_INTERRUPTION", "{}")).get(kind):
        disconnect = "Lost connection to testmanagerd"
        failure = "XCTAssertEqual failed: 0 is not equal to 1"
        failures = [failure] if scenario == "assertion" else [disconnect]
        if scenario == "assertion-and-disconnect": failures.append(failure)
        cases = [{"nodeType": "Test Case", "nodeIdentifier": f"T/test{number}()", "result": "Failed",
                  "children": [{"nodeType": "Failure Message", "name": message}]}
                 for number, message in enumerate(failures)]
        if scenario == "assertion-in-tree":
            cases[0]["children"].append({"nodeType": "Failure Message", "name": failure})
        # The summary may record a failure that the console could not count.
        finish = time.mktime((2026, 1, 1, 12, 2, 8, 0, 0, -1))
        (bundle / "summary.json").write_text(json.dumps({
            "result": "Failed", "totalTestCount": len(cases), "failedTests": len(cases), "skippedTests": 0,
            "finishTime": finish, "devicesAndConfigurations": [{"device": {"deviceId": udid}}],
            "testFailures": [{"failureText": message} for message in failures]}))
        (bundle / "tests.json").write_text(json.dumps({"testNodes": cases}))
        if scenario == "assertion-in-console":
            print(f"/p/T.swift:5: error: -[T test0] : {failure}")
        if scenario == "crash":
            print("Test Case '-[T test0]' failed (0.1 seconds).")
        if scenario != "bare":
            action = bundle / "diagnostics/0_Test_Simulator_Diagnostics"
            source = "another-device" if scenario == "other-device" else udid
            control = action / f"Simulator_{source}"
            control.mkdir(parents=True)
            minute = "00" if scenario == "stale" else "02"
            (control / "testmanagerd.log").write_text(
                f"12:{minute}:01.260 xcodebuild[42:11] <XCTDaemonControlSession: 0x1> lost connection to daemon\\n")
            session = action / "Probe-Configuration/Session-123"
            session.mkdir(parents=True)
            process = "Probe-Runner" if scenario == "other-process" else "testmanagerd"
            pid = 66 if scenario == "other-xcodebuild" else 42
            lines = [
                f"12:{minute}:01.251 Probe-Runner[99:12] Connection to testmanagerd interrupted, will retry.",
                f"12:{minute}:03.802 xcodebuild[{pid}:13] Handling Crash: {process} at -[XCTDDaemon run]",
                f'12:{minute}:03.802 xcodebuild[{pid}:13] Test operation failure: Error Domain=XCTH Code=5 "{disconnect}"',
            ]
            if scenario == "later-disconnect":
                lines.append(f'12:02:06.000 xcodebuild[42:13] Test operation failure: Error Domain=XCTH Code=5 "{disconnect}"')
            (session / "Session-Probe.log").write_text("\\n".join(lines) + "\\n")
        print("Executed 0 tests, with 0 failures (0 unexpected) in 0.1 (0.1) seconds")
        sys.exit(65)
    skipped = os.environ.get("FAKE_SKIPPED", "0") if kind in os.environ.get("FAKE_SKIPPED_ON", "") else "0"
    unmeasured = kind in os.environ.get("FAKE_UNMEASURED", "") or at_run("FAKE_UNMEASURED_RUN")
    captured = os.environ.get("FAKE_BUNDLE_RECORD")
    record_on = os.environ.get("FAKE_BUNDLE_RECORD_ON")
    if captured and (not record_on or kind == record_on):
        for view, record in zip(("summary", "tests"), json.loads(captured)):
            (bundle / f"{view}.json").write_text(json.dumps(record))
        if record_on:
            if console := os.environ.get("FAKE_BUNDLE_CONSOLE"):
                print(console)
            sys.exit(65)
    elif identity := os.environ.get("FAKE_ISOLATED_BUNDLE"):
        failed = at_run("FAKE_FAIL_RUN")
        if run_number != int(os.environ.get("FAKE_MISSING_CASE_RUN", "0")):
            result = "Failed" if failed else "Passed"
            (bundle / "summary.json").write_text(json.dumps({"result": result, "totalTestCount": 1,
                                                             "failedTests": int(failed), "skippedTests": 0}))
            (bundle / "tests.json").write_text(json.dumps({"testNodes": [{"nodeType": "Test Case", "result": result,
                "nodeIdentifier": "Smoke/testOpens()", "nodeIdentifierURL": identity}]}))
        print(f"Executed 1 tests, with {int(failed)} failures (0 unexpected) in 0.1 (0.1) seconds")
        sys.exit(65 if failed else 0)
    elif os.environ.get("FAKE_BUNDLE"):
        # The bundle's own record: three tests, testA skipped, unmeasured when asked.
        skip = {"name": "Test skipped - Unmeasured: the host was busy" if unmeasured else "Test skipped - planted",
                "nodeType": "Skip Message"}
        case = {"name": "testA()", "nodeIdentifier": "T/testA()", "nodeType": "Test Case", "result": "Skipped",
                "children": [skip]}
        (bundle / "summary.json").write_text(json.dumps({"result": "Passed", "totalTestCount": 3, "passedTests": 2,
                                                         "failedTests": 0, "skippedTests": 1}))
        (bundle / "tests.json").write_text(json.dumps({"testNodes": [{"name": "P", "nodeType": "Test Plan",
            "children": [{"name": "T", "nodeType": "Test Suite", "children": [case]}]}]}))
    if "YES" in arguments[arguments.index("-parallel-testing-enabled") + 1:][:1]:
        # Parallel testing: each test's outcome on a clone, no totals and no skip reason.
        for name, result in (("T.testA()", "skipped"), ("T.testB()", "passed"), ("T.testC()", "passed")):
            print(f"Test case '{name}' {result} on 'Clone 1 of {kind} - xctest (1)' (0.001 seconds)")
        sys.exit(65 if kind in os.environ.get("FAKE_TEST_FAIL", "") else 0)
    if os.environ.get("FAKE_RESULT_LINES"):
        # Each test's outcome and seconds, as Swift Testing and XCTest print them, among lines that give none.
        print('\\u25c7 Test "testB()" started.')
        print('\\u2714 Test "testB()" passed after 0.010 seconds.')
        print("Test Case '-[T.C testC]' started.")
        print("Test Case '-[T.C testC]' passed (0.020 seconds).")
        print("2026-11-06 16:16:45.147 xctest[1:2] noise that names no outcome")
    if kind in os.environ.get("FAKE_SWIFT_TESTING_FAIL", ""):
        # One Swift Testing test that failed, beside its bundle's empty XCTest run (vocaro/queuekeeper#81).
        print("Test Suite 'T.xctest' started at 2026-11-11 20:14:18.000.")
        print("Test Suite 'T.xctest' passed at 2026-11-11 20:14:18.001.")
        print("\\t Executed 0 tests, with 0 failures (0 unexpected) in 0.000 (0.001) seconds")
        print('\\u25c7 Test "testA()" started.')
        print('\\u2718 Test "testA()" recorded an issue at T.swift:5:3: Expectation failed: weight == 700')
        print('\\u2718 Test "testA()" failed after 65.382 seconds with 1 issue.')
        print("\\u2718 Test run with 1 test in 1 suite failed after 65.400 seconds with 1 issue.")
        sys.exit(65)
    if unmeasured:
        print("/p/T.swift:5: -[P.T testA] : Test skipped - Unmeasured: the host was busy")
    print("Test Suite 'All tests' passed at 2026-10-24 01:00:00.000.")
    ran = len(selected) if every else 3
    failures = 1 if at_run("FAKE_FAIL_RUN") else 0
    print(f"\\t Executed {ran} tests, with {skipped} tests skipped and {failures} failures (0 unexpected) in 0.1 (0.1) seconds")
    sys.exit(65 if kind in os.environ.get("FAKE_TEST_FAIL", "") or failures else 0)
""")


def without_axverify():
    """The inherited PYTHONPATH with any folder that holds an axverify package left out, so that a real AXVerify
    on this Mac is hidden and every plugin's folder is not."""
    kept = [folder for folder in os.environ.get("PYTHONPATH", "").split(os.pathsep)
            if folder and not (Path(folder) / "axverify").exists()]
    return os.pathsep.join(kept)


def selecting_argument(argument):
    return argument.startswith(("-only-testing", "-skip-testing"))


class SimulatorMatrixCase(unittest.TestCase):
    """A matrix run over the fake tools, with fresh device records, admission files and tool state for each test. It has
    no test of its own, since every class that subclasses it would run that test again."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        tools = self.root / "bin"
        tools.mkdir()
        for name, source in (("xcrun", XCRUN), ("xcodebuild", XCODEBUILD), ("xcodegen", XCODEGEN)):
            (tools / name).write_text(source)
            host_isolation.executable(tools / name)
        self.record = self.root / "record/device-handoff.json"
        self.others = set()  # devices another session holds booted
        # The stand-ins and device record are private to this fixture. Keep host_isolation's dispatch and
        # reaping switches in the child, and give each case a fresh admission guard and slot directory (#336).
        self.environment = {**os.environ,
                            "PATH": f"{tools}:{Path(sys.executable).parent}:/usr/bin:/bin", "FAKE_STATE": str(self.state),
                            "HEAVY_SLOT_DIR": str(self.root / "slots"), "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate"),
                            "QUEUEKEEPER_DEVICE_RECORD": str(self.record), "QUEUEKEEPER_DEVICE_OWNER": "matrix-tests",
                            # In front of the inherited path, which carries every plugin's source folder.
                            "PYTHONPATH": os.pathsep.join(filter(None, [str(FAKE_AXVERIFY), os.environ.get("PYTHONPATH")])),
                            # Devices that should meet wait for each other this long, stretched by load.
                            "FAKE_MEET_LIMIT": str(stretched(60))}

    def run_matrix(self, *arguments, wait_for_fake_boot=False, timed_out_boot=None, impatient=False, **environment):
        command = [sys.executable, str(ENG), "apple", "simulator-tests", "--unadmitted", "--scheme", "Package-Tests", "--runtime", "iOS-27-0",
                   "--device", "iPhone-17-Pro", "--device", "iPad-Air-13-inch-M4", "--pool", "Project", *arguments]
        if wait_for_fake_boot or timed_out_boot is not None or impatient:
            # Wait for the stand-in itself, bounded by the enclosing unittest run. The timeout
            # outcome is injected for one bootstatus so its sibling cannot time out under load.
            driver = textwrap.dedent("""\
                from pathlib import Path
                import runpy
                import sys
                from unittest.mock import patch

                fake_xcrun, timed_out_boot = sys.argv[1:3]
                sys.argv = sys.argv[3:]
                queuekeeper = Path(sys.argv[0])
                sys.path.insert(0, str(queuekeeper.parents[1] / "src/python"))
                from queuekeeper import processes
                supervise = processes.supervise

                def wait_for_boot(command, **options):
                    if command[:4] == ["xcrun", "simctl", "bootstatus", timed_out_boot]:
                        raise processes.TimedOut("simulated bootstatus timeout")
                    if command[:3] in (["xcrun", "simctl", "boot"], ["xcrun", "simctl", "bootstatus"]):
                        command = [fake_xcrun, *command[1:]]
                        options["timeout"] = None
                    return supervise(command, **options)

                # A setting that never reads as asked is then given up after two tries with no time between.
                sys.path.insert(0, str(queuekeeper.parents[1] / "plugins/apple/src"))
                sys.path.insert(0, str(queuekeeper.parents[1] / "plugins/mobile/src"))
                from queuekeeper_apple.simulators import pool
                pool.APP_ACCESSIBILITY_LIMIT, pool.APP_ACCESSIBILITY_RETRY = 0.02, 0.01

                with patch.object(processes, "supervise", wait_for_boot):
                    runpy.run_path(str(queuekeeper), run_name="__main__")
            """)
            command[1:1] = ["-c", driver, str(self.root / "bin/xcrun"), timed_out_boot or ""]
        finished = subprocess.run(command, cwd=self.root, capture_output=True, text=True,
                                  env={**self.environment, **environment})
        return finished.returncode, finished.stdout + finished.stderr

    def calls(self):
        return [json.loads(line) for line in (self.state / "xcodebuild.log").read_text().splitlines()]

    def run_series(self, *arguments, **environment):
        """A run of one device, the iPhone, so that its runs come in a known order."""
        command = [sys.executable, str(ENG), "apple", "simulator-tests", "--unadmitted", "--scheme", "Package-Tests", "--runtime", "iOS-27-0",
                   "--device", "iPhone-17-Pro", "--pool", "Project", *arguments]
        finished = subprocess.run(command, cwd=self.root, capture_output=True, text=True,
                                  env={**self.environment, **environment})
        return finished.returncode, finished.stdout + finished.stderr

    def ran_tests(self):
        return [call for call in self.calls() if call[0] == "test-without-building"]

    def devices(self):
        """Each simulator by name: its UDID and the rest of its file."""
        return {value["name"]: {"udid": path.name, **value} for path in (self.state / "devices").iterdir()
                for value in [json.loads(path.read_text())]}

    def add(self, name, device_type=IPHONE, state="Shutdown", days=0):
        udid = str(uuid.uuid4()).upper()
        used = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
        (self.state / "devices").mkdir(exist_ok=True)
        (self.state / "devices" / udid).write_text(json.dumps({"name": name, "type": device_type, "runtime": RUNTIME,
                                                               "state": state, "lastUsedAt": used}))
        return udid

    def entries(self):
        return json.loads(self.record.read_text())["devices"] if self.record.exists() else {}

    def assert_every_device_returned(self):
        """Every simulator is shut down and kept, and every reservation of this run released."""
        simctl = (self.state / "simctl.log").read_text().splitlines()
        self.assertFalse([line for line in simctl if line.startswith(("delete ", "rename "))], simctl)
        self.assertFalse(any("booted" in line.split() for line in simctl))
        self.assertTrue(all(device["state"] == "Shutdown" for name, device in self.devices().items()
                            if name not in self.others), self.devices())
        held = {key: entry for key, entry in self.entries().items() if entry.get("ownerChatID") == "matrix-tests"}
        self.assertEqual(held, {})

    def build_calls(self):
        return [call for call in self.calls() if call[0] == "build-for-testing"]

    SHARDED = ["T/A/testA()", "T/A/testB()", "T/B/testC()", "T/C/testD()", "T/D/testE()"]
    OWN = SHARDED   # as the tests of a device's own selection call them

    def shard_runs(self):
        return [call for call in self.calls() if call[0] == "test-without-building" and "-enumerate-tests" not in call]

    def devices_by_udid(self):
        return {device["udid"]: device["type"].rsplit(".", 1)[-1] for device in self.devices().values()}

    IPAD_TYPE = "iPad-Air-13-inch-M4"

    def selections(self, enumerating=False):
        """{device type: [the -only-testing and -skip-testing arguments of each of its test runs]}, or of its listings."""
        found, types = {}, self.devices_by_udid()
        for call in self.calls():
            if call[0] == "test-without-building" and ("-enumerate-tests" in call) == enumerating:
                kind = types[call[call.index("-destination") + 1].split("id=")[1]]
                found.setdefault(kind, []).append([word for word in call if selecting_argument(word)])
        return found

    def own(self, *arguments):
        return [word for argument in arguments for word in ("--device-test-arg", f"{self.IPAD_TYPE}={argument}")]
