"""Exercise the real protected broker against controlled console boundaries."""
import hashlib
import itertools
import json
import os
import socket
import struct
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import host_isolation
from queuekeeper_mac_desktop import desktop_service as broker, guest_desktop as gui, tart_desktop_service
from test_support.guest_desktop import profile

KEY = "a" * 64
ATTEMPT = "1" * 32


class Console:
    def __init__(self, recipe):
        self.recipe = recipe
        self.frame = 0
        self.book = None
        self.library = []
        self.restoration = []
        self.lost = False
        self.fault = None
        self.stopped = False
        self.voice = False

    def status(self):
        return {"testConsole": "confirmed", "continuousGuard": "confirmed"}

    def snapshot(self, policy):
        return {"voiceOver": False, "focus": "fixture"}

    def reserve(self, policy, original, base):
        self.original = original

    def observe(self):
        self.frame += 1
        policy = self.recipe["desktop"]
        target = {"bundle": policy["bundle"], "owned": True, "uid": 501, "pid": 77, "start": 5, "window": 9}
        observed = dict(held=True, exclusive=True, active=True, unlocked=True, awake=True, virtual=True,
                        displayAssertion=True, guarded=True, notificationsAbsent=True, uninterrupted=not self.lost,
                        uid=501, consoleUid=501, dedicated=True, standard=True, width=1440, height=900,
                        runnerSha256=self.recipe["runnerSha256"], runnerPath=self.recipe["runnerPath"],
                        context="console", grants=self.recipe["guiGrants"], session="fixture-login", runnerPid=12,
                        target=target, frame=self.frame, voiceOver=self.voice, frontmostPid=target["pid"],
                        windowPid=target["pid"], visible=True, responsibleBundle=target["bundle"],
                        responsiblePid=target["pid"], launch="console")
        if policy["mode"] == "picker":
            observed.update(documentsConsent="undetermined", syntheticHome=True)
        else:
            observed.update(automationPid=77, axPid=77, capturePid=12, captureWindow=9, captureSource="on-screen",
                            captureFrame=self.frame, rgb=gui.wire.bytes_out(bytes(range(256)) * 3))
        if self.fault == "prompt":
            raise broker.Refused("prompt-automation")
        if self.fault == "stale":
            observed["frame"] = 1
        return observed

    def stage(self, book, data, lease):
        self.book = book
        self.data = data
        return {"scratch": book, "regular": True, "private": True, "links": 1}

    def confirm_stage(self, book):
        assert book == self.book

    def application(self, operation, book):
        if operation == "library":
            return {"library": {**broker.EMPTY_LIBRARY, "items": list(self.library)}}
        if operation == "import":
            self.library.append(book["id"])
            return {"imported": [book], "library": {**broker.EMPTY_LIBRARY, "items": list(self.library)}}
        if operation == "read":
            self.voice = True
            return dict(voiceOver=True, visibleBook=book["id"], speechSource="VoiceOver-published", speechPid=77,
                        speechWindow=9, speechBook=book["id"], phrase="old phrase" if self.fault == "speech" else gui.PHRASE,
                        banner=False)
        if operation == "open-documents":
            return dict(directory="synthetic-documents", selected=[], imports=[])
        if operation == "cancel":
            return dict(canceled=True, imports=[])
        if operation == "open-scratch":
            return dict(directory="private-scratch", candidates=[book], imports=[])
        if operation == "select":
            return dict(selected=[book], imports=[book])
        raise AssertionError(operation)

    def work(self, request, guard, emit, end):
        self.assert_sanitized = request["desktop"] is True and "mac" not in request
        guard()
        if self.fault == "work":
            self.lost = True
            try:
                guard()
            finally:
                self.lost = False
        emit({"challenge": request["challenge"], "attempt": request["attempt"], "uid": 501})
        return {"exitCode": 0, "quiescent": True}

    def stop_work(self):
        self.stopped = True
        return True

    def restore(self, step, record):
        if self.fault == step:
            return False
        self.restoration.append(step)
        if step == "voiceRestored":
            self.voice = False
        if step == "fixtureAbsent":
            self.book = None
            self.library = []
        return True

    def restored(self, record):
        return dict(quiescent=True, voiceRestored=True, fixtureAbsent=True, focusRestored=True,
                    assertionReleased=True, released=True, remaining=[],
                    unrelatedChanges=False, voiceOver=False, library=broker.EMPTY_LIBRARY)


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="qk-desktop-broker-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def setup_service(self, mode):
        root = self.directory / mode
        root.mkdir(mode=0o700)
        self.recipe = profile(mode)
        self.recipe["desktopService"] = {"key": KEY}
        self.console = Console(self.recipe)
        self.config = {"key": KEY, "policy": self.recipe["desktop"]}
        self.journal = broker.Journal(root)
        self.runner = {"path": self.recipe["runnerPath"], "sha256": self.recipe["runnerSha256"]}
        self.service = broker.Service(self.journal, self.console, self.recipe["desktop"], self.runner)
        self.desktop = gui.Desktop(self.recipe, ATTEMPT, self.endpoint, time.monotonic() + host_isolation.stretched(60))

    def endpoint(self, args, *, data, **options):
        # The same framed socket handler as the daemon, with only peer identity
        # and native operations substituted. No system socket or GUI is used.
        client, server = socket.socketpair()
        def receive():
            with server:
                try:
                    broker.serve_connection(server, self.service, self.config, peer=lambda _: 501)
                except broker.Refused:
                    pass
        thread = threading.Thread(target=receive)
        thread.start()
        with client:
            client.sendall(struct.pack("!Q", len(data)) + data)
            output = b""
            while chunk := client.recv(65536):
                output += chunk
        thread.join(timeout=host_isolation.stretched(10))
        self.assertFalse(thread.is_alive())
        return subprocess.CompletedProcess(args, 0 if output else 2, output, b"")

    def test_runtime_allows_the_packages_dead_links_but_nothing_writable_or_outside(self):
        with tempfile.TemporaryDirectory(prefix="qk-runtime-") as folder:
            root = Path(folder).resolve()
            prefix = root / "Versions/3.15"
            python = prefix / "bin/python3.15"
            python.parent.mkdir(parents=True)
            module = prefix / "lib/module.py"
            module.parent.mkdir()
            for path in (python, module, root / "outside"):
                path.write_text("")
                path.chmod(0o644)
            for directory, mode in ((prefix, 0o755), (python.parent, 0o755), (module.parent, 0o755)):
                directory.chmod(mode)
            (prefix / "PrivateHeaders").symlink_to("Versions/Current/PrivateHeaders")
            (prefix / "alias.py").symlink_to("lib/module.py")
            flags = mock.Mock(isolated=1, no_site=1)
            with mock.patch.object(sys, "executable", str(python)), mock.patch.object(sys, "base_prefix", str(prefix)), \
                    mock.patch.object(sys, "flags", flags):
                def refused():
                    with self.assertRaises(broker.Refused) as error:
                        broker.protected_runtime({"path": str(python)}, owner=os.getuid())
                    self.assertEqual(error.exception.code, "unsafe-service-runtime")

                broker.protected_runtime({"path": str(python)}, owner=os.getuid())
                module.chmod(0o664)
                refused()
                module.chmod(0o644)
                for target in (root / "outside", root / "absent"):
                    link = prefix / "escape"
                    link.symlink_to(target)
                    refused()
                    link.unlink()
                broker.protected_runtime({"path": str(python)}, owner=os.getuid())

    def test_helper_restarts_only_to_learn_of_a_new_screen_recording_grant(self):
        config = {"policy": {"uid": 502, "mode": "ui", "bundle": "com.apple.TextEdit"}}
        granted = {"testConsole": "confirmed", "accessibilityPreflight": "confirmed", "automationPreflight": "confirmed", "capturePreflight": "refused"}
        for change, reserved, retired in (({}, False, True), ({}, True, False),
                                          ({"automationPreflight": "refused"}, False, False),
                                          ({"capturePreflight": "confirmed"}, False, False),
                                          # One started at the login window cannot see the login that follows.
                                          ({"testConsole": "unknown"}, False, True), ({"testConsole": "unknown"}, True, False)):
            adapter = broker.NativeAdapter(config)
            adapter.reserved = reserved
            with self.subTest(change=change, reserved=reserved), \
                    mock.patch.object(adapter, "native", return_value={**granted, **change}), \
                    mock.patch.object(adapter, "retire_helper") as retire:
                self.assertEqual(adapter.status(), {**granted, **change})
                self.assertEqual(retire.call_count, int(retired))
        adapter = broker.NativeAdapter(config)
        with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True) as helper:
            adapter.helper = helper
            adapter.retire_helper()
            self.assertEqual(helper.returncode, 0)

    def test_only_what_a_test_may_have_left_running_counts_against_the_cleanup(self):
        adapter = broker.NativeAdapter({"policy": {"uid": 502, "mode": "ui", "bundle": "com.apple.TextEdit"}})
        rows = [(0, 1, 0, "/sbin/launchd"), (0, 90, 1, broker.RPC_AGENT), (502, 300, 1, "/System/Applications/TextEdit.app/Contents/MacOS/TextEdit")]
        def seen(*more):
            text = "".join(f"{uid:5} {pid:5} {parent:5} Sat Dec 26 09:00:{pid % 60:02} 2026     {path}\n"
                           for uid, pid, parent, path in [*rows, *more])
            with mock.patch.object(broker.subprocess, "run", return_value=mock.Mock(stdout=text)):
                return adapter.uid_processes()
        before = seen((502, 400, 90, broker.RELAY))
        self.assertEqual({pid for pid, _ in before}, {300})
        # The next request comes through another relay, and macOS starts services of its own.
        for quiet in ((502, 401, 90, broker.RELAY), (502, 402, 1, "/usr/libexec/replayd"), (0, 403, 1, "/usr/bin/yes"),
                      (502, 404, 1, "/System/Library/Frameworks/CoreServices.framework/Support/mdworker_shared"),
                      (502, 405, 1, "/System/Applications/Calendar.app/Contents/PlugIns/CalendarWidgetExtension.appex"
                                    "/Contents/MacOS/CalendarWidgetExtension"),
                      (502, 406, 1, "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app/Contents"
                                    "/Extensions/SafariLinkExtension.appex/Contents/MacOS/SafariLinkExtension")):
            with self.subTest(quiet=quiet): self.assertLessEqual(seen(quiet).keys(), before.keys())
        for left in ((502, 501, 1, "/usr/bin/yes"), (502, 502, 1, "/System/Applications/Calculator.app/Contents/MacOS/Calculator"),
                     (502, 503, 300, "/System/Library/CoreServices/helper"), (502, 504, 1, broker.RELAY),
                     (502, 505, 1, "/Users/qk-test/a tool"),
                     (502, 506, 1, "/System/Volumes/Data/Users/qk-test/A.app/Contents/PlugIns/B.appex/Contents/MacOS/B"),
                     (502, 507, 1, "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app/Contents/MacOS/Safari")):
            with self.subTest(left=left): self.assertFalse(seen(left).keys() <= before.keys())

    def test_swift_build_services_still_count_after_the_work_group_exits(self):
        # The guarded Swift build in vocaro/queuekeeper#766 left both XPC services under launchd.
        directory = "/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Versions/A/XPCServices/"
        names = ["SimulatorTrampoline", "com.apple.CoreSimulator.CoreSimulatorService"]
        rows = "0 1 0 Fri Jan  1 00:00:00 2027 /sbin/launchd\n"
        for pid, name in enumerate(names, 701):
            rows += f"502 {pid} 1 Fri Jan  1 00:01:00 2027 {directory}{name}.xpc/Contents/MacOS/{name}\n"
        adapter = broker.NativeAdapter({"policy": {"uid": 502, "mode": "ui", "bundle": "com.apple.TextEdit"}})
        adapter.child = mock.Mock(**{"poll.return_value": 0})
        adapter.work_group = 700
        adapter.before = {}
        guard = mock.Mock()
        with mock.patch.object(broker.subprocess, "run", return_value=mock.Mock(stdout=rows)), \
                mock.patch.object(broker.os, "killpg", side_effect=ProcessLookupError), \
                mock.patch.object(broker.time, "sleep"), mock.patch.object(broker.time, "monotonic", side_effect=itertools.count()):
            self.assertFalse(adapter.quiescent(guard))
            self.assertEqual(adapter.left, names)
            self.assertTrue(guard.called)

    def test_a_leftover_gets_a_moment_to_end_and_one_that_stays_is_named(self):
        def adapter():
            made = broker.NativeAdapter({"policy": {"uid": 502, "mode": "ui", "bundle": "com.apple.TextEdit"}})
            made.child, made.work_group, made.before = mock.Mock(**{"poll.return_value": 0}), 700, {(300, "start"): "/a"}
            return made
        gone, ending = {(300, "start"): "/a"}, {(300, "start"): "/a", (701, "start"): "(mdworker_shared)"}
        stays = {**gone, (702, "start"): "/usr/bin/yes"}
        for processes, groups, quiet, left in (
                ([ending, gone], [ProcessLookupError] * 2, True, []),
                ([gone] * 3, [None, PermissionError, ProcessLookupError], True, []),
                ([stays] * 400, [ProcessLookupError] * 400, False, ["yes"]),
                ([gone] * 400, [None] * 400, False, ["a process of the test's group"])):
            looked, clock, guard = adapter(), itertools.count(), mock.Mock()
            with self.subTest(left=left, processes=len(processes)), \
                    mock.patch.object(looked, "uid_processes", side_effect=processes), \
                    mock.patch.object(broker.os, "killpg", side_effect=groups), mock.patch.object(broker.time, "sleep"), \
                    mock.patch.object(broker.time, "monotonic", side_effect=clock):
                self.assertEqual((looked.quiescent(guard), looked.left), (quiet, left))
                self.assertTrue(guard.called)
        # A test that needs the screen's guard still ends at once when the guard refuses.
        looked = adapter()
        with mock.patch.object(looked, "uid_processes", return_value=stays), \
                mock.patch.object(broker.os, "killpg", side_effect=ProcessLookupError), \
                self.assertRaisesRegex(broker.Refused, "native-capture"):
            looked.quiescent(mock.Mock(side_effect=broker.Refused("native-capture")))
        self.assertEqual(broker.Refused("work-not-quiescent", ["a/b\n", "c", "d", "e"]).left, ["a?b?", "c", "d"])

    def test_a_clone_opens_its_target_before_a_test_and_says_what_it_waits_for(self):
        adapter = broker.NativeAdapter({"policy": {"uid": 502, "mode": "ui", "bundle": "com.apple.TextEdit"}})
        for console, answer, waiting in (("unknown", None, "sign-in"), ("confirmed", {"waiting": "app"}, "app"),
                                         ("confirmed", {"waiting": "nothing"}, "nothing"),
                                         ("confirmed", {"waiting": "a private window title"}, "service"),
                                         ("confirmed", broker.Refused("console-helper-lost"), "service")):
            with self.subTest(waiting=waiting), mock.patch.object(adapter, "status", return_value={"testConsole": console}), \
                    mock.patch.object(adapter, "native", side_effect=[answer]) as native:
                self.assertEqual(adapter.open_target(), waiting)
                self.assertEqual(native.called, console == "confirmed")
        recipe = {**profile("ui"), "runnerPath": "/fixture", "desktopService": {"key": KEY}}
        self.assertEqual(set(tart_desktop_service.WAITING) | {"nothing"}, set(broker.OPENING))

        def endpoint(answers):
            def call(args, *, data, **options):
                request = broker.unseal(KEY, json.loads(data))
                self.assertEqual(request["operation"], "open")
                answer = answers.pop(0)
                if answer is None: raise TimeoutError()
                return mock.Mock(returncode=0, stdout=broker.canonical(broker.seal(
                    KEY, {"challenge": request["challenge"], "waiting": answer})))
            return call

        silent = tart_desktop_service.ServiceUnavailable("no answer")
        with mock.patch.object(tart_desktop_service.time, "sleep"), \
                mock.patch.object(tart_desktop_service, "verify_guest") as verify:
            answers = [None, "sign-in", "app", "window", "nothing", "nothing", "nothing"]
            verify.side_effect = [silent, {"signingIdentity": "unknown"}, {"signingIdentity": "absent"}]
            tart_desktop_service.open_target(recipe, endpoint(answers), steady=0)
            self.assertEqual(answers, [])
            verify.side_effect = ValueError("the VM holds a signing identity")
            with self.assertRaisesRegex(ValueError, "signing identity"):
                tart_desktop_service.open_target(recipe, endpoint(["nothing"]))
            with mock.patch.object(tart_desktop_service.time, "monotonic", side_effect=[0, 1, 121]), \
                    self.assertRaisesRegex(ValueError, "still waited for a macOS notification"):
                tart_desktop_service.open_target(recipe, endpoint(["app", "system-window"]))
            with self.assertRaisesRegex(ValueError, "unknown guest desktop answer"):
                tart_desktop_service.open_target(recipe, endpoint(["a private window title"]))
            # Any other answer, or none, starts the wait for a steady screen anew.
            clock = iter(range(1000))
            verify.side_effect = None
            verify.reset_mock()
            verify.return_value = {"signingIdentity": "absent"}
            answers = ["nothing", "nothing", "front", None, *["nothing"] * 20]
            with mock.patch.object(tart_desktop_service.time, "monotonic", side_effect=lambda: next(clock)):
                tart_desktop_service.open_target(recipe, endpoint(answers), steady=5)
            self.assertEqual(len(answers), 16)
            verify.assert_called_once()
            with mock.patch.object(tart_desktop_service.time, "monotonic", side_effect=lambda: next(clock)), \
                    self.assertRaisesRegex(ValueError, "still waited for the test app to stay in front"):
                tart_desktop_service.open_target(recipe, endpoint(["nothing"] * 20), seconds=6, steady=50)
        tart_desktop_service.open_target({**recipe, "desktop": {**recipe["desktop"], "mode": "books"}}, None)

    def test_permission_questions_are_asked_only_before_any_test_and_never_for_a_picker(self):
        for mode, record, able, asked in (("ui", None, True, True), ("ui", None, False, False),
                                          ("ui", {"phase": "restored"}, True, False), ("picker", None, True, False)):
            service = mock.Mock(record=record)
            service.adapter.ask_permissions.return_value = able
            config = {"key": KEY, "policy": {"mode": mode, "uid": 502}}
            parent, guest = socket.socketpair()
            with self.subTest(mode=mode, record=record, able=able), parent, guest:
                raw = broker.canonical(broker.seal(KEY, {"operation": "permissions", "challenge": "c" * 32}))
                parent.sendall(struct.pack("!Q", len(raw)) + raw)
                broker.serve_connection(guest, service, config, peer=lambda connection: 502)
                reply = broker.unseal(KEY, json.loads(parent.recv(65536)))
                self.assertEqual(reply, {"challenge": "c" * 32, "asked": asked})
                self.assertEqual(service.adapter.ask_permissions.called, mode == "ui" and record is None)

    def test_authenticated_status_binds_installed_components_without_qualifying(self):
        self.setup_service("ui")
        approval = dict(key=KEY, payloadSha256="c" * 64, installerSha256="d" * 64,
                        serviceSha256="e" * 64, bootstrapSha256="f" * 64,
                        pythonSha256="1" * 64, agentSha256="2" * 64)
        self.recipe["desktopService"] = approval
        self.config.update(serviceSha256=approval["serviceSha256"], bootstrapSha256=approval["bootstrapSha256"],
                           agentSha256=approval["agentSha256"], runner=self.runner,
                           python={"sha256": approval["pythonSha256"]})
        status = tart_desktop_service.verify_guest(self.recipe, self.endpoint)
        self.assertEqual(status["testConsole"], "confirmed")
        self.assertEqual(status["startingConditions"], {"brokerLease": "no-lease-record", "loginContinuity": "unknown",
                                                         "applicationHistory": "unknown"})
        self.assertIsNone(self.journal.load())
        # A captured authentic status is not evidence for a subsequent request.
        replay = self.endpoint([], data=broker.canonical(broker.seal(KEY, {"operation": "status", "challenge": "f" * 32})))
        with self.assertRaises(ValueError):
            tart_desktop_service.verify_guest(self.recipe, lambda *args, **kwargs: replay)
        # No answer can be waited out; an answer that fails its check cannot.
        for silent in (mock.Mock(return_value=mock.Mock(returncode=2, stdout=b"")),
                       mock.Mock(side_effect=TimeoutError("timed out"))):
            with self.assertRaises(tart_desktop_service.ServiceUnavailable):
                tart_desktop_service.verify_guest(self.recipe, silent)
        with self.assertRaises(ValueError) as wrong:
            tart_desktop_service.verify_guest(self.recipe, lambda *args, **kwargs: replay)
        self.assertNotIsInstance(wrong.exception, tart_desktop_service.ServiceUnavailable)
        self.journal.save({"phase": "restored"})
        self.service = broker.Service(self.journal, self.console, self.recipe["desktop"], self.runner)
        with self.assertRaisesRegex(ValueError, "already has a lease"):
            tart_desktop_service.verify_guest(self.recipe, self.endpoint)
        self.config["serviceSha256"] = "0" * 64
        with self.assertRaises(ValueError):
            tart_desktop_service.verify_guest(self.recipe, self.endpoint)

    def test_actual_service_protocol_through_parent_all_scenarios(self):
        for mode in ("ui", "books", "picker"):
            with self.subTest(mode=mode):
                self.setup_service(mode)
                with self.desktop.guarded():
                    self.desktop.probe_launcher()
                self.assertTrue(self.desktop.restored)
                self.assertTrue(self.console.assert_sanitized)
                self.assertEqual(self.journal.load()["phase"], "restored")
                self.assertEqual(self.console.restoration, ["quiescent", "voiceRestored", "fixtureAbsent",
                                                            "focusRestored", "assertionReleased"])
                self.desktop.restore()
                self.assertEqual(len(self.console.restoration), 5)

    def test_picker_driver_through_broker_and_parent_with_synthetic_native_boundary(self):
        self.setup_service("picker")
        self.config["runner"] = self.runner
        console = self.console
        source = """import json, sys
for line in sys.stdin:
    request = json.loads(line)
    reply = {key: value for key, value in request.items() if key != 'fixture'}
    book = request.get('fixture')
    operations = {
        'ready': dict(pid=77, window=9), 'stage': dict(scratchVerified=True),
        'open-documents': dict(directory='synthetic-documents', selected=[], imports=[]),
        'cancel': dict(canceled=True, imports=[]),
        'open-scratch': dict(directory='private-scratch', candidates=[book], imports=[]),
        'select': dict(selected=[book], imports=[book]),
        'restore': dict(imports=[], panelClosed=True),
    }
    reply.update(operations[request['operation']], documentsConsent='unknown')
    print(json.dumps(reply), flush=True)
"""

        class Adapter(broker.NativeAdapter):
            def login_command(self, *args):
                if args != (broker.PICKER_NATIVE, "--broker"):
                    raise AssertionError(args)
                return [sys.executable, "-I", "-S", "-c", source]

            def native(self, operation, **fields):
                if operation == "snapshot":
                    return console.snapshot(fields["policy"])
                if operation in {"reserve", "guard", "picker-ready"}:
                    if operation == "picker-ready":
                        assert fields["target"] == {"pid": 77, "window": 9}
                    return {"confirmed": True}
                if operation == "observe":
                    return console.observe()
                if operation == "stage":
                    book = fields["fixture"]
                    data = broker.fixture_bytes(book, fields["data"])
                    return {**console.stage(book, data, fields["lease"]), "fileIdentity": {"device": 1, "inode": 2}}
                if operation == "restore":
                    if fields["step"] == "fixtureAbsent":
                        assert fields["record"]["fileIdentity"] == {"device": 1, "inode": 2}
                    return {"confirmed": console.restore(fields["step"], fields["record"])}
                if operation == "restored":
                    return console.restored(fields["record"])
                raise AssertionError(operation)

            def work(self, request, guard, emit, end):
                return console.work(request, guard, emit, end)

        adapter = Adapter(self.config)
        self.service = broker.Service(self.journal, adapter, self.recipe["desktop"], self.runner)
        with mock.patch.object(broker, "verify_picker"):
            try:
                with self.desktop.guarded():
                    self.desktop.probe_launcher()
                self.assertTrue(self.desktop.restored)
                self.assertIsNone(adapter.picker)
                self.assertEqual(self.journal.load()["phase"], "restored")
            finally:
                if adapter.picker is not None:
                    adapter.picker.close()

    def test_native_picker_does_not_launch_when_consent_is_unknown(self):
        self.setup_service("picker")
        adapter = broker.NativeAdapter(self.config)
        self.service = broker.Service(self.journal, adapter, self.recipe["desktop"], self.runner)
        with mock.patch.object(adapter, "native", side_effect=broker.Refused("native-consent")):
            with mock.patch.object(broker.subprocess, "Popen") as start:
                with self.assertRaises(ValueError):
                    self.desktop.reserve()
                start.assert_not_called()
        self.assertIsNone(self.journal.load())

    def test_failed_guard_latches_even_if_focus_returns(self):
        self.setup_service("books")
        with self.assertRaises(ValueError):
            with self.desktop.guarded():
                self.console.fault = "work"
                self.desktop.probe_launcher()
        self.assertTrue(self.console.stopped)
        self.assertFalse(self.console.lost)
        self.assertEqual(self.journal.load()["phase"], "restored")
        self.assertEqual(self.journal.load()["failure"], "observation-refused")
        self.assertIsNone(self.console.book)

    def test_replay_and_unauthenticated_request_never_acquire_or_mutate(self):
        self.setup_service("ui")
        request = self.desktop.request("reserve", policy=self.recipe["desktop"], duration=60)
        forged = broker.seal("b" * 64, request)
        result = self.endpoint([], data=broker.canonical(forged))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.journal.load())
        reply = self.endpoint([], data=broker.canonical(broker.seal(KEY, request)))
        self.assertIn("target", broker.unseal(KEY, json.loads(reply.stdout)))
        again = self.endpoint([], data=broker.canonical(broker.seal(KEY, request)))
        self.assertEqual(broker.unseal(KEY, json.loads(again.stdout))["error"], "replayed-challenge")
        self.desktop.restore()

    def test_interrupted_restoration_restarts_at_unconfirmed_step(self):
        self.setup_service("books")
        self.desktop.reserve()
        self.desktop.exercise()
        self.console.fault = "focusRestored"
        with self.assertRaises(ValueError):
            self.desktop.restore()
        self.assertEqual(self.journal.load()["restored"], ["quiescent", "voiceRestored", "fixtureAbsent"])
        self.console.fault = None
        self.service = broker.Service(self.journal, self.console, self.recipe["desktop"], self.runner)
        self.desktop.restore()
        self.assertTrue(self.desktop.restored)
        self.assertEqual(self.console.restoration.count("voiceRestored"), 1)

    def test_prompt_and_stale_speech_fail_with_restoration(self):
        self.setup_service("ui")
        self.desktop.reserve()
        self.console.fault = "prompt"
        with self.assertRaises(gui.PermissionPrompt):
            self.desktop.call("before-work")
        self.console.fault = None
        self.desktop.restore()
        self.setup_service("books")
        self.desktop.reserve()
        self.console.fault = "speech"
        with self.assertRaises(ValueError):
            self.desktop.exercise()
        self.console.fault = None
        self.desktop.restore()
        self.assertTrue(self.desktop.restored)
        self.assertEqual(self.console.library, [])

    def test_fixture_mismatch_and_work_disconnect_latch_failure(self):
        self.setup_service("books")
        self.desktop.reserve()
        book = {"id": "12345678-1234-1234-1234-123456789012",
                "name": "12345678-1234-1234-1234-123456789012.epub", "sha256": "a" * 64}
        self.desktop.binding["fixture"] = book
        with self.assertRaises(ValueError):
            self.desktop.call("stage", data=gui.wire.bytes_out(b"not the approved fixture"))
        self.assertIsNone(self.console.book)
        self.setup_service("ui")
        self.desktop.reserve()
        request = dict(self.desktop.work(broker.PROBE), attempt=ATTEMPT, challenge="d" * 32, timeout=10)
        with self.assertRaises(broker.Refused):
            self.service.work(request, lambda _: None, lambda: True)
        self.assertTrue(self.console.stopped)
        self.assertEqual(self.journal.load()["failure"], "work-interrupted")
        self.desktop.restore()

    def test_idle_guard_latches_and_restores_without_new_request(self):
        self.setup_service("ui")
        self.desktop.reserve()
        self.console.lost = True
        self.service.tick()
        self.assertEqual(self.journal.load()["phase"], "restored")
        self.assertEqual(self.journal.load()["failure"], "observation-refused")
        self.console.lost = False
        self.desktop.restore()
        self.assertTrue(self.desktop.restored)

    def test_nonempty_library_and_stale_frame_are_refused(self):
        self.setup_service("books")
        self.console.library = ["foreign"]
        with self.assertRaises(ValueError):
            self.desktop.reserve()
            self.desktop.exercise()
        self.assertEqual(self.console.library, ["foreign"])
        self.setup_service("ui")
        self.console.fault = "stale"
        with self.assertRaises(ValueError):
            self.desktop.reserve()
        self.assertEqual(self.journal.load()["failure"], "stale-display")


class PickerChannel(unittest.TestCase):
    def test_private_pipe_correlation_and_unknown_consent(self):
        source = """import json, sys
for index, line in enumerate(sys.stdin):
    request = json.loads(line)
    reply = {key: value for key, value in request.items() if key != 'fixture'}
    reply.update(documentsConsent='unknown', pid=77, window=9)
    if index == 1: reply['challenge'] = '0' * 32
    if index == 2: reply['documentsConsent'] = 'undetermined'
    if index == 3: reply['uninterrupted'] = True
    print(json.dumps(reply), flush=True)
"""
        base = {"attempt": ATTEMPT, "lease": "2" * 32}
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", source], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        picker = broker.PickerDriver(child, base)
        try:
            self.assertEqual(picker.command("ready"), {"pid": 77, "window": 9})
            for _ in range(3):
                with self.assertRaises(broker.Refused):
                    picker.command("ready")
        finally:
            self.assertTrue(picker.close())
