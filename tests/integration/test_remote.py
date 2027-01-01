from concurrent.futures import ThreadPoolExecutor
import ast
import base64
import builtins
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import gc
import hashlib
import itertools
from io import BytesIO, StringIO
import json
import os
import plistlib
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import symtable
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zlib
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper.checkout import source_paths
from queuekeeper import budgets, cli, config, farm, lane_results, offload_host, processes, remote, resources
from queuekeeper_apple import disk as apple_disk, doctor as apple_doctor, host_hooks as apple_host_hooks
from queuekeeper_apple.simulators import runtimes as simulator_runtimes
from queuekeeper_apple.simulators import runtime_host
from queuekeeper_mobile import devices
from queuekeeper import disk as disk_module, plugins, toolchain_install
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.runtime_images import delete_image, write_inventory
from test_support.remote_farm import (
    RemoteCase, ANDROID_PHONE, FAKE_SHELL, FAKE_SSH, PHONE, commit_all, durable_scratch, fake_census, free_wait,
    git, ignored_exceptions, land, toolkit_clone, without_toolkit)

# Shard the fake-farm dispatch tests individually: together their real Queuekeeper runs can bound the suite.
# RemoteReportingTests groups the short, in-process controls separately.
# The other behaviors of dispatch are in the test_remote_* modules beside this one (vocaro/queuekeeper#631). This one
# keeps RemoteTests, which sends the copied toolkit to the fake Mac, and the tests of its setup, doctor and records.
shard_by = "test"


# remote.advertised as it is, before any test patches it.
ADVERTISED = remote.advertised


class Later(datetime):
    """Two hours from now, for an owner's window that has ended."""

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(hours=2)


class HostCommandTests(unittest.TestCase):
    """The self-contained host program, including the login shell's second quoting layer."""

    def test_toolchain_answer_reports_identity_without_the_platforms_inventory(self):
        # The default Xcode and the selected Xcode's runtimes are the Apple plugin's (runtime_host.inventory).
        for selected_xcode in ("Xcode selected", None):
            with self.subTest(xcode=selected_xcode), \
                    patch.object(offload_host, "identity", return_value={"name": "Example", "xcode": selected_xcode}), \
                    patch.object(offload_host, "output") as output, \
                    patch.object(offload_host, "device_record", return_value={"deferTo": None}), \
                    patch.object(offload_host, "python_crash_reports", return_value=[]), \
                    patch.object(offload_host, "host_health", return_value=None), \
                    patch.object(offload_host, "zsh_lacks", return_value=[]), \
                    patch.object(offload_host.shutil, "which", return_value=None):
                result = offload_host.answer({"toolchain": "/Applications/Selected/Contents/Developer"})
                self.assertEqual(result, {"name": "Example", "xcode": selected_xcode,
                                          "deviceRecord": {"deferTo": None}, "pythonCrashes": [], "hostHealth": None,
                                          "qkOnPath": None, "zshLacks": []})
                output.assert_not_called()

    def test_the_maintained_program_and_large_request_fit_the_ssh_packet(self):
        source = Path(offload_host.__file__).read_text()
        helper = ("print('transport fixture')\n" * 400)[:9550]
        request = json.dumps({"work": ["python3", "-c", helper]})
        # OpenSSH's packet.c bounds the entire packet at 256 KiB. The former command alone exceeds it;
        # the compressed command leaves room for the SSH channel-request fields and project metadata. A request
        # this large is a plan, which is sent the part of the program it runs (remote.plan_program).
        former = remote.login(shlex.join(["python3", "-c", source, request]))
        source = remote.plan_program(source)
        command = remote.host_command(source, request)
        self.assertGreater(len(former.encode()), 256 * 1024)
        self.assertLess(len(remote.login(command).encode()), 128 * 1024)
        python, option, program, sent = shlex.split(command)
        self.assertEqual((python, option, sent), ("python3", "-c", request))
        packed = max((node.value for node in ast.walk(ast.parse(program))
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)), key=len)
        decoded = zlib.decompress(base64.b64decode(packed))
        self.assertEqual(decoded, source.encode("utf-8"))
        self.assertEqual(hashlib.sha256(decoded).digest(), hashlib.sha256(source.encode()).digest())

    @staticmethod
    def unresolved(program):
        """Each name program reads at its top level, or as a global inside a function or class, that nothing at its
        top level defines and Python does not build in, with the scopes that read it."""
        top = symtable.symtable(program, "<host>", "exec")
        defined = {symbol.get_name() for symbol in top.get_symbols()
                   if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()} | set(dir(builtins))
        missing = {}

        def visit(table):
            for symbol in table.get_symbols():
                if symbol.is_referenced() and (table is top or symbol.is_global()) and symbol.get_name() not in defined:
                    missing.setdefault(symbol.get_name(), set()).add(table.get_name())
            for child in table.get_children(): visit(child)

        visit(top)
        return missing

    def test_a_plan_is_sent_only_the_part_of_the_program_it_runs_with_room_to_grow(self):
        # vocaro/queuekeeper#216: the whole file with a large plan had 205 bytes left of the 128 KiB kept for the
        # command, so that almost any addition to the file failed the test above.
        source = Path(offload_host.__file__).read_text()
        program = remote.plan_program(source)
        helper = ("print('transport fixture')\n" * 400)[:9550]
        request = json.dumps({"work": ["python3", "-c", helper]})
        sent = len(remote.login(remote.host_command(program, request)).encode())
        # A third of the 128 KiB is the room this leaves the file's dispatching part and a plan's JSON to grow by.
        self.assertLess(sent, 128 * 1024 * 2 // 3, "a plan's command has less than a third of its 128 KiB left")
        # The file's own lines, each as it is or blank, so that a traceback from another Mac names the file's line.
        whole, part = source.splitlines(), program.splitlines()
        self.assertIsNotNone(ast.get_docstring(ast.parse(source)))
        self.assertIsNone(ast.get_docstring(ast.parse(program)))
        self.assertEqual(len(part), len(whole))
        self.assertFalse([number for number, (was, now) in enumerate(zip(whole, part), 1) if now not in (was, "")])
        compile(program, "<host>", "exec")
        # Everything a plan or a reattach runs is there: the only names nothing defines are the two the file's last
        # statement reads for the other requests, which are sent the whole file.
        self.assertEqual(self.unresolved(source), {})
        self.assertEqual(self.unresolved(program), {"answer": {"top"}, "keep_unlocked": {"top"}})
        kept = {node.name for node in ast.parse(program).body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        # altered too, by which a gate's lane on another Mac says what it changed of its tree (vocaro/queuekeeper#264).
        self.assertLessEqual({"main", "reattach", "claim", "place", "step", "watch", "Journal", "screen", "altered"},
                             kept)
        self.assertFalse(kept & {"answer", "admissions_now", "capacity", "leftovers", "update_toolkit", "keep_unlocked"})

    def test_the_part_a_plan_is_sent_follows_what_its_entries_read(self):
        source = ("import json\nLIMIT = helper_for_a_constant()\n\n# About unused.\n# Two lines of it.\n"
                  "def unused():\n    return other()\n\n@decorated\ndef other(): pass\n\n"
                  "def helper_for_a_constant(): return 1\n\nclass Kept:\n    def method(self): return deep()\n\n"
                  "def deep(): return LIMIT\n\ndef main(plan): return Kept().method()\n\ndef reattach(request): pass\n\n"
                  "if __name__ == '__main__':\n    unused() if False else main({})\n")
        program = remote.plan_program(source)
        self.assertEqual(program.splitlines()[3:10], [""] * 7)
        self.assertEqual({node.name for node in ast.parse(program).body if hasattr(node, "name")},
                         {"helper_for_a_constant", "Kept", "deep", "main", "reattach"})
        # A source with no such entry, as a test's stand-in has none, and one that does not parse, go whole.
        self.assertEqual(remote.plan_program("def main(plan): pass\n"), "def main(plan): pass\n")
        self.assertEqual(remote.plan_program("def main(:\n"), "def main(:\n")
        # A docstring that shares a line with executable code, or is read by the program, must stay.
        for first, use in (('"intro"; value = 1', "value"), ('"intro"', "__doc__")):
            source = f"{first}\ndef main(plan): return {use}\ndef reattach(request): pass\n"
            self.assertEqual(remote.plan_program(source), source)
        # Full-line comments in reachable code need not be sent, but embedded script
        # text is data and the blank lines preserve source traceback line numbers.
        source = 'def main(plan):\n    # explain\n    return """line\n# script text\n"""\ndef reattach(request): pass\n'
        program = remote.plan_program(source)
        self.assertEqual(program.splitlines()[1], "")
        self.assertEqual(program.splitlines()[3], "# script text")
        self.assertEqual(len(source.splitlines()), len(program.splitlines()))

    def test_the_program_answers_every_request_that_is_not_a_plan(self):
        # vocaro/queuekeeper#731: a list of requests at the entry point lacked one that answer() handled, which then ran
        # as a plan. A request nothing knows stands for any that answer() learns.
        done = subprocess.run([sys.executable, "-I", offload_host.__file__, json.dumps({"newRequest": True})],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, 0, "offload_host.py ran a request with no root as a plan; its last statement "
                                             f"must send every such request to answer():\n{done.stderr}")
        self.assertIn("answers no request made of ['newRequest']", json.loads(done.stdout)["error"])

    def test_a_question_is_sent_the_whole_program_within_the_ssh_packet(self):
        # A question's request is short and has a fixed shape, so the whole file goes with it. Three quarters of
        # OpenSSH's 256 KiB packet is the bound: the rest is for the request and the channel's own fields.
        source = Path(offload_host.__file__).read_text()
        request = json.dumps({"leftovers": remote.ROOT, "advertise": ["repository.git"] * 8, "reap": {"pool": "p" * 400}})
        self.assertLess(len(remote.login(remote.host_command(source, request)).encode()), 192 * 1024)

    def test_bootstrap_preserves_main_unicode_arguments_stdin_and_exit_status(self):
        source = "import json, sys\nprint(json.dumps([__name__, 'café 漢字', sys.argv, sys.stdin.read()]))\nsys.exit(7)\n"
        request = json.dumps({"quote": "'\"\\\n", "word": "café"})
        arguments = shlex.split(remote.host_command(source, request))
        done = subprocess.run([sys.executable, *arguments[1:]], input="attached\nreceived\nstop\n",
                              text=True, capture_output=True)
        self.assertEqual(done.returncode, 7, done.stderr)
        self.assertEqual(json.loads(done.stdout),
                         ["__main__", "café 漢字", ["-c", request], "attached\nreceived\nstop\n"])

    def test_bootstrap_keeps_the_host_source_line_in_tracebacks(self):
        arguments = shlex.split(remote.host_command("# first\nraise RuntimeError('host failure')\n", "{}"))
        done = subprocess.run([sys.executable, *arguments[1:]], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn('File "<string>", line 2', done.stderr)
        self.assertIn("RuntimeError: host failure", done.stderr)


class ChannelWriterTests(unittest.TestCase):
    """The dispatcher's writer on a connection that has ended."""

    def ended(self):
        channel = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE)
        channel.wait()
        return channel

    def test_a_word_after_the_end_is_dropped_without_a_finalization_traceback(self):
        # Positive control: a word the ended connection could not take stays buffered, and finalizing its writer
        # reports the broken pipe as an ignored exception, which is what the dispatch printed.
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.tell(channel, b"")
            del channel
            gc.collect()
        self.assertEqual(len(ignored), 1, ignored)
        self.assertIn("BrokenPipeError", ignored[0])
        # Hung up, the writer holds nothing for its finalizer.
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.tell(channel, b"")
            remote.tell(channel, b"stop")
            remote.hang_up(channel)
            self.assertTrue(channel.stdin.closed)
            remote.tell(channel, b"")  # A heartbeat that wakes after the hang-up says nothing, and raises nothing.
            remote.hang_up(channel)
            del channel
            gc.collect()
        self.assertEqual(ignored, [])

    def test_a_hang_up_with_nothing_buffered_is_silent(self):
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.hang_up(channel)
            del channel
            gc.collect()
        self.assertEqual(ignored, [])

    def test_a_writer_failure_other_than_the_ended_connection_is_raised(self):
        # Negative control: only the broken pipe of a connection that has ended is expected at the hang-up.
        class Writer:
            def close(self): raise OSError(5, "Input/output error")
        class Channel:
            stdin = Writer()
        with self.assertRaisesRegex(OSError, "Input/output error"):
            remote.hang_up(Channel())

    def test_the_heartbeat_says_nothing_once_the_connection_has_ended(self):
        said = []
        class Channel:
            ends = iter([None, None, 0])
            def poll(self): return next(self.ends)
        with patch.object(remote, "tell", lambda channel, word: said.append(word)):
            remote.heartbeat(Channel(), 0)
        # Alive at the first two looks, ended at the third: one heartbeat, between them.
        self.assertEqual(said, [b""])


class RemoteReportingTests(unittest.TestCase):
    # These in-process controls need neither a fake farm nor a separate process each.
    serial_group = "remote-reporting"

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_transport_diagnostic_does_not_consume_replayed_output(self):
        output = BytesIO()
        frames = remote.Frames(self.folder, BytesIO(), output, (), "fake")
        diagnostic = b"Timeout, server fake not responding.\n"
        with contextlib.redirect_stdout(StringIO()) as terminal, contextlib.redirect_stderr(StringIO()) as status:
            frames.take(b"O before the drop\n")
            frames.take(diagnostic)
            frames.take(b"S a status line\n")
            frames.rewind()
            frames.take(b"O before the drop\n")
            frames.take(b"S a status line\n")
            frames.take(b"O first output after the drop\n")
        expected = b"before the drop\n" + diagnostic + b"a status line\nfirst output after the drop\n"
        self.assertEqual(output.getvalue(), expected)
        self.assertEqual(terminal.getvalue(), "before the drop\nfirst output after the drop\n")
        self.assertEqual(status.getvalue(), diagnostic.decode() + "a status line\n")
        self.assertEqual(frames.stray, diagnostic.decode().strip())

    def test_a_group_or_a_log_not_begun_gets_a_heartbeat_that_says_so(self):
        now = [0.0]
        def said(group, *lines):
            with contextlib.redirect_stderr(StringIO()) as error:
                progress = remote.Progress("lane", "fake", group, "its clock", clock=lambda: now[0])
                for line in lines: progress.arrived(line)
                now[0] += remote.PROGRESS_INTERVAL - 1
                progress.beat()
                self.assertEqual(error.getvalue().count("heartbeat"), 0)  # not due yet
                now[0] += 1
                progress.beat()
            return error.getvalue()
        self.assertIn("no line of its log yet", said(()))
        group = said(("member",), b"Taking: not a group's own\n")
        self.assertIn("no member starts without an end report", group)
        self.assertNotIn("clock", group)
        self.assertNotIn("grew", group)

    def test_a_group_heartbeat_counts_received_ends_without_repeating_details_or_replays(self):
        now = [0.0]
        progress = remote.Progress("group", "fake", ("ended", "omitted", "active"), "its clock",
                                   clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        reports = (b"O NOT SELECTED omitted\n", b"O RUN ended\n",
                   b"O FAIL ended (3s, status 1): /private/member.log\n", b"O RUN active\n",
                   b'M {"member":"active","stage":"Testing","device":"iPad-Pro-11"}\n')
        with contextlib.redirect_stderr(StringIO()) as error:
            for line in reports: frames.take(line)
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
            frames.rewind()
            for line in reports: frames.take(line)
            frames.take(b"O PASS undeclared (2s, status 0): /private/other.log\n")
            frames.take(b'M {"member":"ended","stage":"Testing","device":"iPhone-17-Pro"}\n')
            frames.take(b'M {"member":"active","stage":"Testing","device":"private-identifier"}\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        relay, first, second = error.getvalue().splitlines()
        self.assertTrue(relay.endswith("active: Testing: iPad-Pro-11"), relay)
        self.assertIn("member end reports: 2 of 3, latest ended (fail, 5m 00s ago)", first)
        self.assertIn("member end reports: 2 of 3, latest ended (fail, 10m 00s ago)", second)
        self.assertIn("members reported started, with no end yet: active "
                      "(10m 00s ago; last stage Testing: iPad-Pro-11, 10m 00s ago)", second)
        self.assertNotIn("/private/", error.getvalue())

    def test_a_direct_heartbeat_before_log_output_reports_only_observed_wait_and_admission(self):
        now = [0.0]
        progress = remote.Progress("lane", "fake", (), "its clock", clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        waiting = b'W {"kind":"admission","reason":"a reason kept in the wait record"}\n'
        admitted = b'W {"kind":null,"admitted":true}\n'
        with contextlib.redirect_stderr(StringIO()) as error:
            frames.take(waiting)
            frames.take(b'W {"progress":[]}\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
            frames.take(admitted)
            now[0] += remote.PROGRESS_INTERVAL - 1
            frames.rewind()
            for line in (waiting, b'W {"progress":[]}\n', admitted): frames.take(line)
            now[0] += 1
            progress.beat()
            frames.take(b'W null\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        waiting_beat, admitted_beat, cleared_beat = error.getvalue().splitlines()
        self.assertIn("no line of its log yet; receiver reported a wait for admission 5m 00s ago", waiting_beat)
        self.assertIn("no line of its log yet; receiver reported admission 5m 00s ago", admitted_beat)
        self.assertNotIn("a reason kept in the wait record", error.getvalue())
        self.assertNotIn("receiver reported", cleared_beat)
        self.assertEqual(frames.log.getvalue(), b"")

    def test_a_series_may_run_unattended_for_its_scaled_limit(self):
        # qk run limits a --repeat series to N times its lane's timeout, on any Mac, so a dropped connection must
        # not end it sooner. The control: a run with no series keeps the lane's own bound.
        config = {"lanes": {"tests": {"command": ["x"], "timeout": 100}}}
        seconds = lambda *arguments: remote.detached_seconds(config, "tests", ["run", "tests", *arguments])
        self.assertEqual(seconds(), 100 + remote.UNATTENDED_WAIT)
        self.assertEqual(seconds("--", "--repeat", "3"), 300 + remote.UNATTENDED_WAIT)

    def test_an_explicit_admission_wait_counts_after_the_checkout_wait_in_the_detached_bound(self):
        work = ["admit", "--timeout", "7000", "--time-limit", "100", "--", "true"]
        self.assertEqual(remote.detached_seconds({}, None, work, checkout_wait=5), 5 + 7000 + 100 + 300)
        work = ["admit", "--", "command", "--timeout", "7000"]
        self.assertEqual(remote.detached_seconds({}, None, work), processes.DEFAULT_LIMIT + remote.UNATTENDED_WAIT)

    def test_elapsed_work_heartbeat_reports_only_recent_observations_on_the_original_connection(self):
        now = [0.0]
        progress = remote.Progress("lane", "fake", (), "its clock", clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        sample = b'W {"workObservation":{"lane":"lane","elapsedSeconds":60}}\n'
        wrong = b'W {"workObservation":{"lane":"provision","elapsedSeconds":120}}\n'
        next_sample = b'W {"workObservation":{"lane":"lane","elapsedSeconds":90}}\n'
        with contextlib.redirect_stderr(StringIO()) as error:
            now[0] = remote.PROGRESS_INTERVAL - 4
            for frame in (sample, wrong): frames.take(frame)
            now[0] += 4
            progress.beat()
            now[0] += remote.PROGRESS_INTERVAL
            frames.take(sample)  # A repeated bucket cannot renew its age.
            progress.beat()
            frames.rewind()
            for frame in (sample, wrong, sample, next_sample): frames.take(frame)
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        observed, stale, replayed = error.getvalue().splitlines()
        self.assertIn("last receiver observation (heard 4s ago): at least 1m 00s of lane work had elapsed", observed)
        self.assertNotIn("receiver observation", stale)
        self.assertNotIn("receiver observation", replayed)
        self.assertIsNone(progress.work_observation)

    def test_the_clock_line_names_a_lanes_timeout_and_only_a_stated_test_allowance(self):
        command = ["python3", "scripts/qk", "apple", "simulator-tests", "--scheme", "A",
                   "--runtime", "iOS-27-2", "--device", "iPhone-17-Pro"]
        lanes = {"plain": {"command": ["sh", "scripts/test-ios.sh", "simulator-tests"], "timeout": 12300},
                 "pool": {"command": command, "timeout": 900},
                 "set": {"command": [*command, "--test-allowance", "45"]},
                 "forwarded": {"command": [*command, "--"]},
                 "malformed": {"command": {"launcher": "queuekeeper"}}}
        said = lambda lane, *arguments: remote.clock_line({"lanes": lanes}, lane, arguments)
        self.assertIn("its timeout is 12300s;", said("plain"))
        self.assertNotIn("allowance", said("plain"))
        self.assertNotIn("allowance", said("malformed"))
        self.assertIn("its timeout is 900s and the default test allowance is set to 600s;", said("pool"))
        self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s and the default test allowance is set to 45s;", said("set"))
        self.assertIn("its timeout is 2700s and the default test allowance is set to 30s;",
                      said("pool", "--repeat", "3", "--test-allowance=30"))
        self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s and the default test allowance is set to 30s;",
                      said("set", "--test-allowance", "30"))
        self.assertIn("the default test allowance is set to 600s;",
                      said("forwarded", "--test-allowance", "30"))
        self.assertNotIn("allowance", said("pool", "--build-only"))
        self.assertNotIn("allowance", said("forwarded", "-test-timeouts-enabled", "NO"))
        self.assertNotIn("allowance", said("forwarded", "-default-test-execution-time-allowance", "30"))
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            self.assertIn("its timeout is 900s;", said("pool", "--test-allowance"))
            self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s;", said("forwarded", "--repeat", "invalid"))
        self.assertEqual(output.getvalue() + error.getvalue(), "")
        with patch.object(plugins, "TEST_ALLOWANCE", [lambda words: 90 if words == command[4:] + ["--flag"] else None]):
            self.assertIn("the default test allowance is set to 90s;", said("pool", "--flag"))

    def test_the_clock_line_names_a_declared_allowance_and_the_slowest_measured_step(self):
        lanes = {"script": {"command": ["sh", "scripts/test-ios.sh"], "timeout": 12300, "testAllowance": 600}}
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", []):
            said = remote.clock_line({"lanes": lanes}, "script")
            self.assertIn("its timeout is 12300s and its declared test allowance is 600s;", said)
            self.assertNotIn("slowest", said)
            said = remote.clock_line({"lanes": lanes}, "script", slowest={"seconds": 812, "samples": 7})
            self.assertIn("names a quiet interval longer than its slowest measured step, 13m 32s over its last 7 "
                          "passing runs there", said)
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", [lambda words, extra: 45]):
            self.assertIn("the default test allowance is set to 45s;", remote.clock_line({"lanes": lanes}, "script"))
            self.assertNotIn("declared", remote.clock_line({"lanes": lanes}, "script"))


    def test_a_quiet_past_the_slowest_measured_step_is_named_and_a_long_working_step_is_not(self):
        now = [0.0]
        slowest = {"seconds": 600, "samples": 5}
        def run(*steps, lost=False):
            """steps: (seconds to wait, a line or None), then a heartbeat after each wait."""
            progress = remote.Progress("lane", "mini", (), "its clock", clock=lambda: now[0], slowest=slowest)
            with contextlib.redirect_stderr(StringIO()) as error:
                progress.arrived(b"heavy: admitted\n")
                if lost: progress.disconnected()
                for wait, line in steps:
                    now[0] += wait
                    if line is not None: progress.arrived(line)
                    progress.beat()
            return progress, [said for said in error.getvalue().splitlines() if "heartbeat" in said]
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (300, None), (300, b"PASS iPhone-17-Pro\n"),
                              (300, None), (299, b"Testing: iPad-Pro-11-inch\n"))
        self.assertTrue(beats)
        self.assertFalse([said for said in beats if "stalled" in said], beats)  # slow, working, within its step
        self.assertEqual(progress.widest_step(), 600)
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (300, None), (300, None), (300, None))
        self.assertNotIn("stalled", beats[2], "a wait as long as the slowest step is no stall")
        self.assertIn("no progress line for 15m 00s, longer than its slowest measured step of 10m 00s over its last "
                      "5 passing runs on mini, so it may have stalled; nothing here stops it", beats[3])
        quiet = run((300, None), (301, None))[1]
        self.assertIn("no progress line for 10m 01s", quiet[-1], "the wait counts from the log's first line")
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (900, None), lost=True)
        self.assertFalse([said for said in beats if "stalled" in said], beats)
        self.assertIsNone(progress.widest_step(), "a lost connection measures nothing")
        group = remote.Progress("group", "mini", ("member",), "its clock", clock=lambda: now[0], slowest=slowest)
        self.assertIsNone(group.slowest)
        self.assertIsNone(group.widest_step())


    def test_the_clock_line_asks_plugins_which_runner_sets_a_test_allowance(self):
        command, arguments = ["other-runner", "tests"], ("--limit", "45")
        config = {"lanes": {"tests": {"command": command, "timeout": 900}}}
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", []):
            self.assertNotIn("allowance", remote.clock_line(config, "tests", arguments))

        def allowance(words, extra):
            self.assertEqual(words, command)
            self.assertEqual(extra, arguments)
            return 45

        with patch.object(plugins, "LANE_TEST_ALLOWANCE", [allowance]):
            self.assertIn("its timeout is 900s and the default test allowance is set to 45s;",
                          remote.clock_line(config, "tests", arguments))

    def test_progress_output_is_bounded_and_counts_for_no_reader_of_a_log(self):
        with patch.object(remote, "PROGRESS_LINES", 3), contextlib.redirect_stderr(StringIO()) as error:
            progress = remote.Progress("lane", "fake", (), "its clock")
            for index in range(10): progress.arrived(f"Testing: {index} ".encode() + b"x" * 2000 + b"\n")
        lines = error.getvalue().splitlines()
        # The clock, three lines, and the one that says they stop.
        self.assertEqual(len(lines), 5, lines)
        self.assertIn("3 progress lines shown", lines[-1])
        self.assertTrue(all(len(line) < remote.PROGRESS_WIDTH + 60 for line in lines), lines)
        self.assertEqual(progress.last[0][:10], "Testing: 9")
        for text, shown in [(b"Passed: iPad: Executed 7 tests, 2 skipped", "Passed: iPad: executed 7 tests, 2 skipped"),
                            (b"Passed: Test run with 3 tests in 1 suite passed", "Passed: test run with 3 tests in 1 suite passed"),
                            # The whole of a line whose form still counts is cut to its first word.
                            (b"Failed: a ... skipped 'Unmeasured: the host'", "Failed:"),
                            (b"Unmeasured: the screen is locked", "Unmeasured: the screen is locked"),
                            (b"Testing: \x1b[1mbold\r", "Testing:  [1mbold")]:
            with self.subTest(text):
                self.assertEqual(remote.progress_text(text), shown)
                self.assertIsNone(lane_results.counted(shown))
                self.assertEqual(lane_results.unmeasured_tests(shown), [])
        # The queue's reader of a gate's parts ignores these lines beside the lines it counts.
        table = "== left: PASS (2 tests, 1.5s)\n"
        for line in ["remote: heartbeat 2026-11-09T06:19:31Z: gate on fake, 5m 00s in: its log grew by 1 line, the latest 1s ago",
                     "remote: progress 2026-11-09T06:19:31Z: Testing: iPad"]:
            self.assertEqual(budgets.parts(f"{line}\n{table}{line}\n"), budgets.parts(table))

    def test_a_closed_stderr_ends_the_progress_lines_and_not_the_run(self):
        class Closed:
            def write(self, text): raise BrokenPipeError
            def flush(self): pass
        with contextlib.redirect_stderr(Closed()):
            progress = remote.Progress("lane", "fake", (), "its clock")
            progress.arrived(b"Testing: iPad\n")
            progress.arrived(b"Testing: iPhone\n")
        self.assertTrue(progress.closed)
        self.assertEqual(progress.lines, 2)

    def test_a_dispatch_stopped_before_its_work_began_is_no_pass(self):
        # A bound that passed once the provision lane had passed and before the work began left the lane's 0 as
        # the run's status under load (#317); such a run is 1, as one stopped before any command is.
        for result, status in [({"stage": "provision", "exitStatus": 0, "stopped": True}, 1),
                               ({"exitStatus": None, "stopped": True}, 1),
                               ({"stage": "provision", "exitStatus": -15, "stopped": True}, 143),
                               ({"stage": "work", "exitStatus": -15, "stopped": True}, 143),
                               ({"stage": "work", "exitStatus": 3, "stopped": False}, 3),
                               # The work's own pass stands, with a stop that came as it ended too.
                               ({"stage": "work", "exitStatus": 0, "stopped": True}, 0),
                               ({"stage": "work", "exitStatus": 0, "stopped": False}, 0)]:
            with self.subTest(result):
                self.assertEqual(remote.exit_status(result), status)

    def test_what_a_connection_s_end_means_turns_on_the_journal_and_the_dispatcher_having_heard_the_run(self):
        def reset():
            offload_host._stop.clear()
            offload_host._stop_details.clear()
            offload_host._attached.clear()
            offload_host._received.clear()
            offload_host._detached_at = None
        self.addCleanup(reset)
        journal = object()
        for held, attached, received, stopped, detached in [(None, True, False, True, False),
                                                            (journal, False, False, True, False),
                                                            (journal, True, False, False, True),
                                                            (journal, True, True, False, False)]:
            with self.subTest(held=held, attached=attached, received=received), \
                    patch.object(offload_host, "_journal", held):
                reset()
                if attached: offload_host._attached.set()
                if received: offload_host._received.set()
                offload_host.connection_ended()
                self.assertEqual(offload_host._stop.is_set(), stopped)
                self.assertEqual(offload_host._detached_at is not None, detached)
                self.assertEqual(offload_host._stop_details.get("reason"),
                                 "the dispatch connection ended" if stopped else None)

    def test_a_signal_followed_by_a_disconnect_keeps_the_signal_as_the_first_observed_stop(self):
        self.addCleanup(offload_host._stop.clear)
        self.addCleanup(offload_host._stop_details.clear)
        offload_host.stop_signal(signal.SIGTERM, None)
        offload_host.connection_ended()
        self.assertTrue(offload_host._stop.is_set())
        self.assertEqual(offload_host._stop_details["reason"],
                         "the dispatch host process received SIGTERM (sender unknown)")

    def test_a_lost_run_names_sleep_only_when_this_mac_slept_and_ssh_only_for_its_own_failure(self):
        output = Path("/build/output.log")
        cases = [((255, "Timeout, server fake not responding.", 10.0, 1300.0), "ssh exited 255: Timeout", "slept for 1290 s"),
                 ((255, "Timeout, server fake not responding.", 10.0, 10.0 + remote.SLEEP_NOTED - 0.5), "ssh exited 255:",
                  None),
                 ((255, None, None, 50.0), "(ssh exited 255);", None),
                 ((1, "a line of the shell's", 10.0, 10.0), "(ssh exited 1);", None)]
        for (status, said, before, after), cause, sleep in cases:
            with self.subTest(status=status, said=said, before=before, after=after), \
                    patch.object(remote, "asleep", return_value=after):
                message = remote.lost("fake", status, said, 0, before, output)
            self.assertIn(cause, message)
            self.assertIn("dispatched at 1970-01-01 00:00:00 UTC and lost at ", message)
            self.assertIn("The run is unmeasured", message)
            if sleep: self.assertIn(f"this Mac {sleep} of that", message)
            else: self.assertNotIn("slept", message)
            if status != 255: self.assertNotIn(said, message)

    def test_this_macs_sleep_reads_as_a_difference_that_does_not_run_while_it_is_awake(self):
        first = remote.asleep()
        if first is None: self.skipTest("this system has no pair of clocks that differ by sleep")
        time.sleep(0.2)
        # Awake, the clock that runs through sleep and the one that stops for it keep together, within a tolerance
        # stretched by load for a pause between the two readings. The 0.2 s nap stays fixed: it is no bound.
        self.assertLess(abs(remote.asleep() - first), stretched(0.05))


class RemoteTests(RemoteCase):
    """Dispatching work to another Mac: the lanes sent there with the real copied toolkit, offload-only work and what
    stays here."""

    def test_a_remote_xcode_lane_names_only_the_caller_variables_it_did_not_send(self):
        variable = "TEST_RUNNER_QK_CONTROL"
        sentinel = "caller-value-should-stay-here"
        # A real SSH login does not inherit the invoking process's environment, but this stand-in does.
        host_isolation.executable(self.tools / "ssh", FAKE_SSH.replace(
            "exec env -u QUEUEKEEPER_SCREEN_IOREG", f"exec env -u {variable} -u QUEUEKEEPER_SCREEN_IOREG"))
        runner = self.project / "xcodebuild"
        host_isolation.executable(runner, f"#!/bin/sh\nprintf '%s\\n' \"${{{variable}:+has setting}}\"\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            "ios": {"command": ["./xcodebuild", "test", "-derivedDataPath", ".build/derived"], "resource": "heavy"},
            "version": {"command": ["./xcodebuild", "-version"], "resource": "heavy"},
            "assigned": {"command": ["/usr/bin/env", f"{variable}=lane-choice", "./xcodebuild", "test",
                                     "-derivedDataPath", ".build/derived"],
                         "resource": "heavy"},
            "apple-and-check": {"parallel": ["ios", "check"]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        notice = "without sending this Mac's environment variables"
        with patch.dict(os.environ, {variable: sentinel}):
            status, output, error = self.qk("remote", "run", "ios")
            self.assertEqual(status, 0, output + error)
            self.assertEqual(error.count(notice), 1, error)
            self.assertIn(f"{notice} {variable}", error)
            self.assertIn("qk run --here ios", error)
            self.assertNotIn(sentinel, output + error)
            remote_run = self.project / ".build/queuekeeper/remote/ios"
            self.assertNotIn("has setting", (remote_run / "run.log").read_text())
            self.assertNotIn(sentinel, (remote_run / "source.json").read_text())

            for words in [("--here", "ios"), ("ios",)]:
                with self.subTest(words=words), patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0"}):
                    status, output, error = self.run_here(*words)
                    self.assertEqual(status, 0, output + error)
                    self.assertNotIn(notice, error)
                    self.assertNotIn("remote: sending", error)
                    self.assertIn("has setting", (self.project / ".build/queuekeeper/ios/run.log").read_text())

            for words, expected in [(("assigned",), 0), (("version",), 0), (("apple-and-check", "--", "check"), 0),
                                    (("apple-and-check", "--", "ios"), 1)]:
                with self.subTest(words=words):
                    status, output, error = self.qk("remote", "run", *words)
                    self.assertEqual(status, 0, output + error)
                    self.assertEqual(error.count(notice), expected, error)
        self.assertIn("has setting", (self.project / ".build/queuekeeper/remote/assigned/run.log").read_text())

    def test_a_remote_wrapper_names_its_declared_caller_settings_without_sending_them(self):
        variable = "PROJECT_SIM_RUNTIME"
        sentinel = "caller-runtime-should-stay-here"
        # Model the SSH login boundary, since the fake ssh is a process on this Mac.
        host_isolation.executable(self.tools / "ssh", FAKE_SSH.replace(
            "exec env -u QUEUEKEEPER_SCREEN_IOREG", f"exec env -u {variable} -u QUEUEKEEPER_SCREEN_IOREG"))
        host_isolation.executable(self.project / "wrapper", f"#!/bin/sh\n"
                                  f"if [ -n \"${{{variable}+set}}\" ]; then echo 'has runtime setting'; "
                                  "else echo 'uses default runtime'; fi\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["plugins"] = []
        wrapper = {"command": ["./wrapper"], "environmentInputs": [variable, "QK_EMPTY_SETTING", "QK_NOT_SET"]}
        settings["lanes"].update({
            "purchases": wrapper,
            "failed-build": {**wrapper, "compileFirst": ["/usr/bin/false"]},
            "blocked": {**wrapper, "command": [sys.executable, "-c", "raise SystemExit(75)"]},
            "group": {"parallel": ["purchases", "check", "blocked"]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        notice = "without sending this Mac's environment variables"
        with patch.object(remote.plugins, "REMOTE_ENVIRONMENT", []), \
                patch.dict(os.environ, {variable: sentinel, "QK_NOT_DECLARED": "unused", "QK_EMPTY_SETTING": ""}):
            os.environ.pop("QK_NOT_SET", None)
            status, output, error = self.qk("remote", "run", "purchases")
            self.assertEqual(status, 0, output + error)
            self.assertEqual(error.count(notice), 1, error)
            self.assertIn(f"{notice} {variable}, QK_EMPTY_SETTING;", error)
            self.assertIn("qk run --here purchases", error)
            self.assertNotIn(sentinel, output + error)
            remote_run = self.project / ".build/queuekeeper/remote/purchases"
            self.assertIn("uses default runtime", (remote_run / "run.log").read_text())
            self.assertNotIn(sentinel, (remote_run / "source.json").read_text())

            for member, expected, warned in [("check", 0, False), ("purchases", 0, True), ("blocked", 75, False)]:
                with self.subTest(member=member):
                    status, output, error = self.qk("remote", "run", "group", "--", member)
                    self.assertEqual(status, expected, output + error)
                    self.assertEqual(notice in error, warned, error)

            status, output, error = self.qk("remote", "run", "failed-build")
            self.assertEqual(status, 1, output + error)
            self.assertEqual(self.slot_receipt("failed-build")["result"]["receipt"]["outcome"], "build-failed")
            self.assertNotIn(notice, error)

            status, output, error = self.run_here("--here", "purchases")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn(notice, error)
            self.assertIn("has runtime setting", (self.project / ".build/queuekeeper/purchases/run.log").read_text())

    def test_setup_dispatches_a_landed_checkout_to_an_unregistered_mac_before_adding_it(self):
        from queuekeeper import mac_setup
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        commit_all(self.project)
        landed = git(self.project, "rev-parse", "HEAD")
        projects = {"Example": {"root": self.project, "revision": landed, "toolchains": {}, "lanes": {}}}
        (self.project / "queuekeeper.json").write_text("a local edit")
        with farm_fixture.only(), patch.object(config, "TOOLKIT_ROOT", self.toolkit), \
                patch.object(mac_setup, "known", return_value=(projects, [])), \
                patch.object(mac_setup, "ac_power") as power, \
                patch.object(offload_host, "hardware_id", return_value="LOCAL"), \
                patch.dict(os.environ, {offload_host.HARDWARE_VARIABLE: "OTHER"}), \
                patch.object(remote, "setup", return_value=0):
            status, output, error = self.qk("farm", "setup", "fake", "--add", "--name", "studio")
            self.assertEqual(status, 0, output + error)
            power.assert_called_once_with("fake", "OTHER", plan=False)
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), landed)
            self.assertEqual(farm.find("studio")["id"], "OTHER")

    def test_a_lane_runs_at_the_commit_on_the_farm_mac_after_its_provision_lane(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), self.commit)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        results = self.project / ".build/queuekeeper/remote/check"
        self.assertIn("Ran 2 tests", (results / "run.log").read_text())
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual((receipt["commit"], receipt["host"], receipt["result"]["exitStatus"]), (self.commit, "fake", 0))
        self.assertEqual(receipt["toolkit"], git(self.toolkit, "rev-parse", "HEAD"))
        # Another Mac ran its own admission and wrote its own receipt.
        self.assertEqual(receipt["result"]["receipt"]["project"]["revision"], self.commit)
        self.assertIn(f"check at {self.commit[:12]}", error)
        # The toolkit checkout sits beside the project's, at the dispatched commit.
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), git(self.toolkit, "rev-parse", "HEAD"))
        # The pushed refs only carried the commits; the checkouts keep them, and refs name what they hold.
        self.assertEqual(git(self.home / remote.ROOT / "repositories/example.git", "for-each-ref", "--format=%(refname)"),
                         f"{offload_host.CACHE}{self.commit}")
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def test_receiver_rechecks_lane_toolchain_before_separate_provision(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        wanted = self.home / "required-tool"
        settings["toolchains"] = {"compiler": {"tools": {"demo": {"verify": {"path": str(wanted)}}}}}
        settings["lanes"]["check"]["labels"] = ["compiler"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        # The receiver must fail even when the sending Mac had a successful qualification just before dispatch.
        with patch.object(remote, "toolchain_refusal", return_value=None):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("declared toolchain check failed", error)
        self.assertIn("`qk remote setup --check --toolchain compiler --host fake`", error)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        wanted.touch()
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())

    def test_a_whole_lane_counts_only_for_its_exact_commit_and_a_failure_is_its_status(self):
        self.assertEqual(self.qk("remote", "run", "fail")[0], 3)
        self.assertEqual(self.qk("remote", "passed", "fail")[0], 1)
        self.assertEqual(self.qk("remote", "run", "check", "--", "a")[0], 0)
        self.assertIn("Ran 3 tests", (self.project / ".build/queuekeeper/remote/check/run.log").read_text())
        # A filtered run is part of the lane, not a pass of it.
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)
        (self.project / "README.md").write_text("next\n")
        commit_all(self.project)
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        self.assertEqual(self.qk("remote", "passed", "check", "--commit", self.commit)[0], 0)

    def test_a_different_toolchain_a_plugin_matches_on_the_farm_mac_is_refused(self):
        with patch.object(plugins, "DISPATCH_MATCH", [lambda location: self.toolchain_match()]):
            status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("not the dispatcher's Xcode 99.0", error)
        self.assertFalse(self.checkout(0).exists())

    def test_the_core_dispatches_with_no_toolchain_match_and_gives_the_work_what_a_plugin_matches(self):
        # Without a plugin, nothing is matched or selected: the dispatch refuses nothing and sets no variable.
        with patch.object(plugins, "DISPATCH_MATCH", []):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        # A match the other Mac satisfies is not refused, and is reported with the receipt's host reads.
        agreed = self.toolchain_match("Xcode 98.0")
        with patch.object(plugins, "DISPATCH_MATCH", [lambda location: agreed]):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)

    def test_a_heavy_lane_runs_on_the_farm_mac_first(self):
        status, output, error = self.qk("run", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}",
                      (self.project / ".build/queuekeeper/remote/gate/run.log").read_text())
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)
        # A lane with no buildHost runs without a refusal.
        self.assertNotIn("example-project#58", error)

    def test_every_heavy_lane_goes_to_the_farm_mac_unless_it_says_why_and_each_receipt_says_where_it_ran(self):
        # check is heavy and says nothing of another Mac: it goes there, where its provision lane runs first.
        status, output, error = self.run_here("check")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        self.assertFalse((self.project / ".build/queuekeeper/check").exists())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["mac"], receipt["host"]), ("fake", offload_host.mac_name(), "fake"))
        # Another Mac's own receipt says so too, and names the Mac that sent the run.
        there = receipt["result"]["receipt"]
        self.assertEqual((there["ranOn"], there["dispatchedFrom"]), (offload_host.mac_name(), offload_host.mac_name()))
        self.assertNotIn("hereBecause", there)
        # build says why it stays here, and a group that runs it stays with it; a self lane, whose script admits its
        # own parts, runs where it starts.
        for lane, because in [("build", "the lane says: its goldens come from this Mac's GPU"),
                              ("local-pair", "its lane build says: its goldens come from this Mac's GPU"),
                              ("own", "a self lane runs where it starts, and its script admits each of its parts")]:
            with self.subTest(lane):
                status, output, error = self.run_here(lane)
                self.assertEqual(status, 0, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["mac"], receipt["hereBecause"]),
                                 ("this Mac", offload_host.mac_name(), because))
                self.assertFalse((self.project / ".build/queuekeeper/remote" / lane).exists())

    def test_a_direct_provision_run_prepares_the_checkout_that_called_it(self):
        marker = self.project / ".build/provisioned"
        # The fake farm has room, but only an explicit remote run prepares its checkout.
        status, output, error = self.run_here("provision")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(marker.exists())
        receipt = json.loads((self.project / ".build/queuekeeper/provision/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"]),
                         ("this Mac", "the provision lane prepares this checkout"))
        self.assertFalse(self.checkout(0).exists())
        marker.unlink()
        for option in ("--offload-only", "--offload-wait"):
            with self.subTest(option=option):
                status, output, error = self.run_here(option, "provision")
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"{option} cannot offer it to another Mac", error)
        self.assertFalse(marker.exists())
        self.assertFalse(self.checkout(0).exists())

        status, output, error = self.qk("remote", "run", "provision")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        self.assertFalse(marker.exists())

    def test_a_lane_run_on_this_mac_runs_after_the_provision_lane_in_its_checkout(self):
        """vocaro/queuekeeper#19: check needs what the provision lane makes, and found it only on another Mac."""
        made = self.project / ".build/provisioned"
        for arguments, because in [(("--here", "check"), "--here"), (("check",), "exclusive work holds fake: ")]:
            with self.subTest(arguments), contextlib.ExitStack() as stack:
                made.unlink(missing_ok=True)
                if arguments == ("check",): stack.enter_context(self.busy_farm_mac())
                status, output, error = self.run_here(*arguments)
                self.assertEqual(status, 0, output + error)
                self.assertTrue(made.exists())
                receipt = json.loads((self.project / ".build/queuekeeper/check/source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertTrue(receipt["hereBecause"].startswith(because), receipt["hereBecause"])
                # The provision lane ran here as a lane of its own, with its own receipt, and said nothing.
                provision = json.loads((self.project / ".build/queuekeeper/provision/source.json").read_text())
                self.assertEqual((provision["exitStatus"], provision["ranOn"], provision["hereBecause"]),
                                 (0, "this Mac", "the provision lane prepares this checkout"))
                self.assertEqual(error.count("queuekeeper: scroll bars: "), 1, error)
        # The provision lane itself runs once, and a self lane, which takes no admission, is provisioned too.
        made.unlink()
        self.assertEqual(self.run_here("--here", "provision")[0], 0)
        self.assertTrue(made.exists())
        made.unlink()
        self.assertEqual(self.run_here("own")[0], 0)
        self.assertTrue(made.exists())

    def test_the_provision_lane_before_a_lane_here_runs_once_and_leaves_the_wait_record_the_lanes(self):
        """vocaro/queuekeeper#19: a stacked gate reads the record for the Mac whose live process started the lane."""
        from queuekeeper import lane_wait
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        record, ran = self.project / ".build/queuekeeper/.waits/check.json", []
        directory = self.project / ".build/queuekeeper/check"
        def child(command, **options):
            # As the nested `qk run --here provision` leaves the record it shares: started, by a process now gone.
            ran.append(command[-3:])
            lane_wait.write({"kind": None, "reason": None, "mac": lane_wait.HERE, "offer": None, "stranded": False,
                             "pid": 99999999, "admitted": True, "probes": None, "since": None})
            return 0
        with patch.dict(os.environ, {lane_wait.VARIABLE: str(record)}), patch.object(processes, "run", child):
            # The negative controls: the provision lane itself, nested work, a self lane's part and dispatched work.
            self.assertIsNone(cli.provisioned_here(self.project, settings, "provision", {}, False, directory))
            self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, True, directory))
            for variable in (cli.SELF_LANE, remote.DISPATCHER):
                with patch.dict(os.environ, {variable: "outer"}):
                    self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, False, directory))
            self.assertIsNone(cli.provisioned_here(self.project, {"lanes": {"check": {}}}, "check", {}, False, directory))
            self.assertEqual(ran, [])
            self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, False, directory))
            self.assertEqual(ran, [["run", "--here", "provision"]])
            found = lane_wait.read(record)
        self.assertEqual((found["pid"], found["admitted"], found["mac"]), (os.getpid(), True, lane_wait.HERE))

    def test_a_lane_does_not_run_on_this_mac_when_its_provision_lane_fails_there(self):
        """vocaro/queuekeeper#19: the lane's command never starts, and the run ends as a misconfigured Mac's."""
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "print('no corpus'); raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        commit_all(self.project)
        status, output, error = self.run_here("--here", "gate")
        # As when another Mac's provision lane fails: this Mac's environment, and no verdict on the commit.
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        log = self.project / ".build/queuekeeper/provision/run.log"
        self.assertIn(f"queuekeeper: gate not run: this Mac ({offload_host.mac_name()}) could not provision its checkout: the "
                      f"provision lane exited 4 in {self.project.resolve()}, so gate did not run here; its log is "
                      f"{log.resolve()}\nqueuekeeper: to fix it, give this Mac what provisioning needs", error)
        self.assertIn("no corpus", log.read_text())
        self.assertFalse((self.project / ".build/queuekeeper/gate/run.log").exists())
        self.assertIn(f"qk run gate: not run (exit {remote.MISCONFIGURED})", error)
        # A provision lane that got no admission or ended unmeasured ran nothing to judge: the lane ends as it did.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        directory = self.project / ".build/queuekeeper/gate"
        for status in (resources.BUSY, lane_results.UNMEASURED):
            with self.subTest(status=status), patch.object(processes, "run", return_value=status), \
                    contextlib.redirect_stderr(StringIO()) as said:
                self.assertEqual(cli.provisioned_here(self.project, settings, "gate", {}, False, directory), status)
                self.assertIn(f"gate not run on this Mac: its provision lane gave no verdict here (exit {status})",
                              said.getvalue())
        # What held this Mac is said, as its admission noted it.
        def declined(command, **options):
            Path(os.environ[offload_host.DECLINED]).write_text("it waits behind a whole-host lane\n")
            return resources.BUSY
        with patch.object(processes, "run", declined), contextlib.redirect_stderr(StringIO()) as said:
            self.assertEqual(cli.provisioned_here(self.project, settings, "gate", {}, False, directory), resources.BUSY)
        self.assertIn("here (exit 75): it waits behind a whole-host lane; what qk run said", said.getvalue())
        self.assertNotIn(offload_host.DECLINED, os.environ)
        # A command that ran and exited 75 itself failed to provision (vocaro/queuekeeper#711).
        self.provision_with("raise SystemExit(75)")
        status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("could not provision its checkout: the provision lane exited 75 in ", error)

    def test_buildhost_on_a_lane_or_group_is_refused_before_anything_runs_on_either_mac(self):
        # historical issue 58 removed it. A checkout that still gives it, true to send a lane there or
        # false to keep it here, is refused, rather than having its work go where it did not say.
        refused = ("queuekeeper: queuekeeper.json gives {} \"buildHost\", which has been removed: every heavy or "
                   "exclusive lane goes to another Mac unless it says why it stays, with \"here\": \"REASON\", so "
                   "delete {}, and rebase a checkout older than that change onto main\n")
        original = (self.project / "queuekeeper.json").read_text()
        for marks, named, pronoun in [({"gate": True}, "gate", "it"), ({"gate": False}, "gate", "it"),
                                      ({"pair": True}, "pair", "it"), ({"pair": False}, "pair", "it"),
                                      ({"gate": True, "pair": False}, "gate and pair", "each"),
                                      ({"fail": True, "gate": False, "pair": True}, "fail, gate and pair", "each")]:
            with self.subTest(marks):
                settings = json.loads(original)
                for name, value in marks.items(): settings["lanes"][name]["buildHost"] = value
                (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
                for arguments in (["gate"], ["--here", "gate"], ["--offload-only", "gate"], ["pair"], ["fail"]):
                    status, output, error = self.run_here(*arguments)
                    self.assertEqual((status, error), (2, refused.format(named, pronoun)), output + error)
                status, output, error = self.qk("remote", "run", "gate")
                self.assertEqual((status, error), (2, refused.format(named, pronoun)), output + error)
                # Nothing ran on any Mac: no result here, and nothing reached another Mac.
                for place in ["gate", "pair", "fail", "remote/gate", "remote/pair"]:
                    self.assertFalse((self.project / ".build/queuekeeper" / place).exists(), place)
                self.assertFalse((self.home / remote.ROOT).exists())
        # The positive control: the same lanes without it run, the heavy one on another Mac.
        (self.project / "queuekeeper.json").write_text(original)
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        self.assertNotIn("buildHost", error)

    def farm_mac_waits_until_released(self):
        """Give the toolkit the fake other Mac receives an --if-free wait no test outlasts, so that the wait ends when
        the test ends what holds that Mac, not at FREE_WAIT (#335). The fake gets the text, so nothing patched in this
        process reaches it. A limit no longer found fails the test here, rather than leaving it fixed unnoticed."""
        free_wait(self.toolkit, 3600, self.free_wait)
        commit_all(self.toolkit)

    def test_a_filtered_run_whose_tests_cancel_for_a_corpus_its_lane_does_not_set_is_unmeasured_on_the_farm_mac(self):
        # historical issue 285. The same tests on the same other Mac, as a plain lane and as a gate that exports the
        # corpus's variable itself, as ExampleLibrary's check-all.sh sources what its corpus fetch printed.
        tests = ("import os\nfor name in 'ab':\n"
                 "    print('-> Test %s()' % name + (' passed after 0.001 seconds.' if os.environ.get('FAKE_CORPUS') else\n"
                 "        ' was cancelled after 0.001 seconds: \"Set FAKE_CORPUS for the admitted corpus.\"'))\n"
                 "print('Test run with 2 tests in 1 suite passed after 0.001 seconds.')\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["corpus"] = {"command": [sys.executable, "-c", tests], "resource": "heavy"}
        settings["lanes"]["corpus-gate"] = {"command": ["env", "FAKE_CORPUS=pinned", sys.executable, "-c", tests],
                                            "resource": "heavy"}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        for lane, expect, code, outcome in [("corpus", "2", lane_results.UNMEASURED, "unmeasured"),
                                            ("corpus-gate", "2", 0, "passed"), ("corpus", "3", 2, "failed")]:
            with self.subTest(lane=lane, expect=expect):
                status, output, error = self.run_here("--expect", expect, lane, "--", "--filter", "Corpus")
                self.assertEqual(status, code, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["result"]["receipt"]["outcome"]), ("fake", outcome))
                self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
                if code == lane_results.UNMEASURED:
                    cause = receipt["result"]["receipt"]["unmeasured"]
                    self.assertEqual(cause[0], "Expected exactly 2 executed tests; observed 0 (2 skipped, which do not "
                                     "count). --expect 2 counts executed tests, not skipped or canceled ones: 0 "
                                     "executed and 2 skipped, 2 selected, 2 fewer executed than the 2 expected")
                    self.assertIn("Set FAKE_CORPUS for the admitted corpus.", cause[1])

    def test_every_lane_is_admitted_and_offered_to_the_farm_mac_first_light_ones_included(self):
        # The owner's decision, 2026-11-07: first come, first served, another Mac first,
        # and no light exception. fail says "light" and fails with 3; an unmarked lane is heavy work too.
        lanes = json.loads((self.project / "queuekeeper.json").read_text())
        lanes["lanes"]["unmarked"] = {"command": [sys.executable, "-c", "print('Ran 1 tests')"]}
        (self.project / "queuekeeper.json").write_text(json.dumps(lanes))
        for lane, expected in [("fail", 3), ("unmarked", 0)]:
            with self.subTest(lane):
                status, output, error = self.run_here(lane)
                self.assertEqual(status, expected, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["host"]), ("fake", "fake"))
                self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
                # Another Mac admitted it, as it admits a heavy lane sent there: its wait in the queue there.
                self.assertIsInstance(receipt["result"]["receipt"]["queueSeconds"], float)
        # While another Mac has no spare capacity, this Mac admits it, and the receipt says why.
        shutil.rmtree(self.project / ".build/queuekeeper/fail", ignore_errors=True)
        with self.busy_farm_mac():
            status, output, error = self.run_here("fail")
        self.assertEqual(status, 3, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/fail/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertTrue(receipt["hereBecause"].startswith("exclusive work holds fake: "), receipt)
        # Admitted here: its wait in this Mac's queue is recorded, and the policy was refreshed for it.
        self.assertIsInstance(receipt["queueSeconds"], float)
        self.assertEqual(receipt["policy"], "policy")
        # A self lane, whose script admits each of its parts, runs here unadmitted, with no policy refresh.
        status, output, error = self.run_here("own")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/own/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["policy"]), ("this Mac", None))
        self.assertNotIn("queueSeconds", receipt)

    def test_a_wait_for_admission_on_the_farm_mac_comes_back_to_the_lanes_record_here(self):
        """historical issue 309: no Mac has spare capacity, so the lane is offered to another Mac, whose
        admission keeps it waiting behind exclusive work; meanwhile this Mac's record says so and names the Mac. The
        record is gone once the lane has run. The wait lasts until this test has seen it and ends the exclusive work
        (#335): at the real FREE_WAIT another Mac would decline after 5 s, whether or not the record had been read."""
        record = remote.lane_wait.path_of(self.project, "gate")
        log = Path(self.temp.name) / "dispatch.log"
        there = lambda state: state and state.get("kind") == "admission" and state.get("mac") != "this Mac"
        self.farm_mac_waits_until_released()
        dispatcher = None
        with self.busy_here(), log.open("w") as output:
            try:
                with self.busy_farm_mac():
                    dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project",
                                                   str(self.project), "run", "gate"], stdout=output, stderr=subprocess.STDOUT,
                                                  preexec_fn=host_isolation.default_signals)
                    deadline, found = time.monotonic() + stretched(120), None
                    while time.monotonic() < deadline and dispatcher.poll() is None:
                        found = remote.lane_wait.current(record)
                        if there(found): break
                        time.sleep(0.02)
                    self.assertTrue(there(found), f"exit {dispatcher.poll()}, found {found}: {log.read_text()}")
                    said = remote.lane_wait.words(found)
                    self.assertIn("admission on fake: ", said)
                    self.assertIn("exclusive", said)
                    self.assertEqual(found["mac"], "fake")
            except BaseException:
                if dispatcher is not None:
                    dispatcher.terminate()
                    dispatcher.wait(timeout=stretched(60))
                raise
            # The exclusive work has ended, and with it the wait: another Mac runs the lane, as this Mac is still held.
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        self.assertFalse(record.exists(), log.read_text())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["host"]), ("fake", "fake"))
        # Negative control: free, it waited for nothing.
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertFalse(remote.lane_wait.path_of(self.project, "check").exists())
        self.assertNotIn(remote.lane_wait.VARIABLE, os.environ)

    def test_offload_only_passes_the_farm_macs_status_through_and_never_runs_the_lane_here(self):
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}",
                      (self.project / ".build/queuekeeper/remote/gate/run.log").read_text())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)
        self.assertEqual(self.run_here("--offload-only", "failing")[0], 5)
        self.assertIn("Ran 2 tests", (self.project / ".build/queuekeeper/remote/failing/run.log").read_text())
        for lane in ["gate", "failing"]:
            self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())

    def test_queue_offload_only_skips_an_unreachable_alias_and_dispatches_to_the_next(self):
        reach = remote.reachable
        away = remote.Unreachable("away is offline", "wake it")

        def reachable(host):
            if host == "away": raise away
            return reach(host)

        with farm_fixture.only("away", "fake"), patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), \
                patch.object(remote, "reachable", side_effect=reachable) as asked:
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual([call.args[0] for call in asked.call_args_list[:2]], ["away", "fake"])
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["host"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())

    def test_offload_only_exits_busy_when_the_farm_mac_declines_and_stops_when_it_is_misconfigured(self):
        with self.busy_farm_mac():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake is busy: fake did not take it: its heavy-work queue cannot "
                      "take the lane now: ", error)
        # Why its queue declined, as another Mac's admission said it there: the dispatcher's log and admission line
        # name the cause, with no look at another Mac's own log (2026-11-12).
        self.assertIn("it waits behind exclusive work holding the host", error)
        self.assertFalse((self.checkout(0) / offload_host.DECLINED_NOTE).exists() and
                         git(self.checkout(0), "status", "--porcelain", "--", offload_host.DECLINED_NOTE))
        with farm_fixture.only():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: the farm has no Mac that takes work now", error)
        # An offline Mac declines too, and the caller runs the lane here itself.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake cannot be reached", error)
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("ssh reached fake but could not log in", error)
        # Never here, and no result of another Mac's either.
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # A toolkit checkout with changes no longer declines: it goes as a snapshot.
        (self.toolkit / "queuekeeper.json").write_text((self.toolkit / "queuekeeper.json").read_text() + "\n")
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
                        ["toolkitSnapshot"])
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        git(self.toolkit, "checkout", "--", "queuekeeper.json")
        shutil.rmtree(self.project / ".build/queuekeeper/remote/gate")
        # A lane another Mac never takes, and --here, contradict the mode.
        for lane, because in [("build", "the lane says: its goldens"), ("local-pair", "its lane build says"),
                              ("own", "a self lane runs where it starts")]:
            status, _output, error = self.run_here("--offload-only", lane)
            self.assertEqual(status, 2)
            self.assertIn(f"{lane} stays on this Mac ({because}", error)
        with self.assertRaises(SystemExit):
            self.run_here("--offload-only", "--here", "gate")

    def test_offload_wait_runs_the_lane_on_another_mac_waiting_there_and_never_here(self):
        """vocaro/queuekeeper#274: the stacked gate kept off this Mac waits in another Mac's queue, as a lane placed
        only there does, rather than having one try at it (--offload-only). Exit 75 when no Mac but the batch's can
        be sent it or reached, MISCONFIGURED when one is misconfigured, and never a run here."""
        status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: gate runs only on fake (--offload-wait never runs it here)", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        # Not as --if-free work: it waits for the Mac's admission there.
        self.assertEqual(self.run_here("--offload-wait", "failing")[0], 5)
        for lane in ["gate", "failing"]:
            self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
        # The batch's Mac, the farm's only other one, is left out: no verdict, which the queue tries again later.
        with patch.dict(os.environ, {remote.QUEUE_GATE_EXCLUDE: "fake"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: --offload-wait never runs it here, and the farm has no Mac", error)
        with farm_fixture.only():
            self.assertEqual(self.run_here("--offload-wait", "gate")[0], resources.BUSY)
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake cannot be reached", error)
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        # A lane another Mac never takes contradicts the mode, as it does --offload-only's; so does --here.
        status, _output, error = self.run_here("--offload-wait", "build")
        self.assertEqual(status, 2)
        self.assertIn("build stays on this Mac (the lane says: its goldens", error)
        self.assertIn("so --offload-wait cannot offer it", error)
        with self.assertRaises(SystemExit):
            self.run_here("--offload-wait", "--offload-only", "gate")

    def test_an_offload_wait_queues_on_a_busy_remote_mac_and_runs_after_admission(self):
        record = remote.lane_wait.path_of(self.project, "gate")
        log = Path(self.temp.name) / "offload-wait.log"
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                   "run", "--offload-wait", "gate"]
        dispatcher = None
        try:
            with self.busy_farm_mac(), log.open("w") as output:
                dispatcher = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                              preexec_fn=host_isolation.default_signals)
                self.until(lambda: (remote.lane_wait.current(record) or {}).get("kind") == "admission",
                           "the remote admission wait was not reported")
                self.assertEqual(remote.lane_wait.current(record)["mac"], "fake")
                self.assertIsNone(dispatcher.poll(), log.read_text())
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        finally:
            if dispatcher is not None and dispatcher.poll() is None:
                dispatcher.terminate()
                dispatcher.wait(timeout=stretched(60))
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")

    def test_a_screen_retry_keeps_the_chosen_macs_display_awake_only_while_waiting(self):
        # The worker learned the requirement on an earlier run. Neither checkout declares it.
        log = Path(self.temp.name) / "screen-retry.log"
        held = self.home / "assertion"
        host_isolation.executable(self.tools / "caffeinate",
            f'#!{sys.executable}\nimport pathlib, signal, sys\n'
            f'path = pathlib.Path({str(held)!r})\n'
            'def release(*args):\n'
            '    with path.open("a") as record: print("released", file=record)\n'
            '    sys.exit(0)\n'
            'signal.signal(signal.SIGTERM, release)\nsignal.alarm(120)\n'
            'with path.open("a") as record: print(*sys.argv[1:], file=record)\n'
            'signal.pause()\n')
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                   "run", "--offload-wait", "--unlocked-screen", "suites"]
        dispatcher = None
        try:
            # Provision can start. The whole-host gate needs the remaining slot too.
            with self.busy_mac(kind=None), log.open("w") as output:
                dispatcher = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                              env={**os.environ, remote.QUEUE_GATE: "1"},
                                              preexec_fn=host_isolation.default_signals)
                self.until(lambda: (held.exists() and held.read_text()) or dispatcher.poll() is not None,
                           "no waiting assertion")
                self.assertIsNone(dispatcher.poll(), log.read_text())
                self.assertRegex(held.read_text(), r"^-d -w \d+\n$")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        finally:
            if dispatcher is not None and dispatcher.poll() is None:
                dispatcher.terminate()
                dispatcher.wait(timeout=stretched(60))
        self.assertEqual(held.read_text().splitlines()[1:], ["released"])
        receipt = self.slot_receipt("suites")["result"]["receipt"]
        self.assertEqual(receipt["screen"]["state"], "unlocked")

    @without_toolkit
    def test_an_offload_wait_reconsiders_the_available_macs_while_never_admitting_here(self):
        # All eligible Macs are initially busy. The second one frees up while the first is still busy.
        hosts = ("fake", "second", "older-half")
        crowded = {"slots": 2, "slotsMax": 2, "busy": [0, 1], "cpuBusy": 98, "busyLimit": 90, "memory": 1}
        roomy = {**crowded, "busy": [], "cpuBusy": 10}
        capacities = {host: crowded for host in hosts}

        def execute(root, settings, host, work, **keywords):
            if host == "fake": raise remote.Busy("fixture admission refused")
            self.assertEqual(host, "second")
            self.assertEqual(work, ["run", "--here", "--if-free", "suites"])
            return 9

        def release(_seconds):
            capacities["second"] = roomy

        settings = {"lanes": {"suites": {"wholeHost": True}}}
        # Only the dispatcher's own pause frees the second Mac. remote.time is the time module itself, so patching its
        # sleep patched it for the whole process, and a sleep elsewhere, before the first offer, freed that Mac early
        # (vocaro/queuekeeper#591).
        clock = Mock(wraps=time, sleep=Mock(side_effect=release))
        with farm_fixture.only(*hosts), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **kw: capacities[host]) as capacity, \
                patch.object(remote, "execute", side_effect=execute) as sent, \
                patch.object(remote, "Places") as places, patch.object(remote, "time", clock), \
                patch.object(offload_host, "capacity", side_effect=AssertionError("tried here")):
            result = cli.offload_wait(self.project, settings, "suites", [], None, "older-half", None)

        self.assertEqual(result, 9)
        self.assertEqual([call.args[2] for call in sent.call_args_list], ["fake", "second"])
        self.assertEqual({call.args[0] for call in capacity.call_args_list}, {"fake", "second"})
        self.assertEqual(places.call_args.args[4], ("fake", "second"))
        places.return_value.hold.assert_called_once()
        places.return_value.leave.assert_called_once()

    def test_the_old_name_of_offload_only_is_refused_with_the_new_one_and_hidden_from_help(self):
        refused = ("queuekeeper: --build-host-only was --offload-only's former name, and is no longer "
                   "read: use --offload-only\n")
        # Refused whatever the lane and beside any other flag, before anything runs on any Mac.
        for arguments in (["gate"], ["failing"], ["build"], ["fail"], ["pair"], ["--here", "gate"],
                          ["--offload-only", "gate"], ["--if-free", "gate"], ["--serial", "pair"], ["missing"]):
            with self.subTest(arguments):
                status, output, error = self.run_here("--build-host-only", *arguments)
                self.assertEqual((status, error), (2, f"{refused}qk run {arguments[-1]}: not run (exit 2); no tests ran\n"),
                                 output + error)
        for place in ["gate", "failing", "build", "fail", "pair", "remote/gate", "remote/failing", "remote/pair"]:
            self.assertFalse((self.project / ".build/queuekeeper" / place).exists(), place)
        self.assertFalse((self.home / remote.ROOT).exists())
        # Help names only the new flag.
        with contextlib.redirect_stdout(StringIO()) as shown, self.assertRaises(SystemExit):
            cli.main(["--project", str(self.project), "run", "--help"])
        self.assertIn("--offload-only", shown.getvalue())
        self.assertNotIn("build-host", shown.getvalue())
        # The positive control: the new name offers the lane to another Mac, which runs it.
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        self.assertNotIn("example-project#58", error)

    def test_a_lane_stays_here_when_asked_or_when_it_says_why_or_without_a_farm_mac(self):
        # Uncommitted work would go as a snapshot, so none of these stays here for want of a commit.
        (self.project / "notes.txt").write_text("uncommitted\n")
        receipt = lambda: json.loads((self.project / ".build/queuekeeper/gate/source.json").read_text())
        for arguments in [["--here", "gate"], ["build"]]:
            with self.subTest(arguments):
                self.assertEqual(self.run_here(*arguments)[0], 0)
        self.assertEqual((receipt()["ranOn"], receipt()["hereBecause"]), ("this Mac", "--here"))
        # A farm with no Mac, and one whose only Mac is paused, send nothing.
        for macs in [(), (farm_fixture.mac("fake", state="paused"),)]:
            with self.subTest(macs), farm_fixture.only(*macs):
                self.assertEqual(self.run_here("gate")[0], 0)
                self.assertEqual(receipt()["hereBecause"], "the farm has no other Mac that takes work now")
        self.assertFalse((self.home / remote.ROOT).exists())
        # A toolkit checkout with changes no longer keeps the lane here: its tree goes as a snapshot
        # (historical issue 104).
        (self.project / ".build/queuekeeper/gate/source.json").unlink()
        (self.toolkit / "queuekeeper.json").write_text((self.toolkit / "queuekeeper.json").read_text() + "\n")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("on this Mac", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())
        sent = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((sent["ranOn"], sent["toolkitSnapshot"]), ("fake", True))

    @without_toolkit
    def test_configuration_refuses_buildhost_on_any_lane_or_group_whatever_its_value(self):
        # historical issue 58 removed it. True, which sent a lane to another Mac, and false, which no longer
        # kept one here, are refused alike, on a lane of any kind and on a group, before any other check.
        refused = ("queuekeeper.json gives {} \"buildHost\", which has been removed: every heavy or "
                   "exclusive lane goes to another Mac unless it says why it stays, with \"here\": \"REASON\", so "
                   "delete {}, and rebase a checkout older than that change onto main")
        heavy = {"command": ["true"], "resource": "heavy"}
        kinds = [{"lane": heavy}, {"lane": {"command": ["true"]}}, {"lane": {**heavy, "foreground": True}},
                 {"lane": {**heavy, "here": "GPU goldens"}}, {"lane": heavy, "group": {"parallel": ["lane"], "resource": "heavy"}}]
        for lanes in kinds:
            marked = "group" if "group" in lanes else "lane"
            for value in [True, False, 1, None]:
                with self.subTest(lanes=lanes, value=value):
                    (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                        "lanes": {**lanes, marked: {**lanes[marked], "buildHost": value}}}))
                    with self.assertRaises(ValueError) as raised: config.load(self.project)
                    self.assertEqual(str(raised.exception), refused.format(marked, "it"))
        # It names every lane and group that gives it, so that one change fixes them all.
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": {
            "a": {**heavy, "buildHost": True}, "b": heavy, "c": {**heavy, "buildHost": False},
            "g": {"parallel": ["b"], "resource": "heavy", "buildHost": True}}}))
        with self.assertRaises(ValueError) as raised: config.load(self.project)
        self.assertEqual(str(raised.exception), refused.format("a, c and g", "each"))
        # The positive control: the same lanes without it load, and the heavy ones go to another Mac.
        # A light lane is admitted and goes to another Mac first, as every lane does (the owner, 2026-11-07).
        for lanes, reason in zip(kinds, [None, None, None,
                                         "the lane says: GPU goldens", None]):
            with self.subTest(lanes=lanes), contextlib.redirect_stderr(StringIO()) as said:
                (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                           "lanes": lanes}))
                loaded = config.load(self.project)["lanes"]
                self.assertEqual(config.stays(loaded, "group" if "group" in lanes else "lane"), reason)
            self.assertEqual(said.getvalue(), "")

    def test_a_lane_that_stays_here_says_why_and_runs_here(self):
        heavy = {"command": ["true"], "resource": "heavy"}
        invalid = {
            "a lane that stays here gives no reason": {"lane": {**heavy, "here": ""}},
            "a reason is words": {"lane": {**heavy, "here": True}},
            "a blank reason": {"lane": {**heavy, "here": "  "}},
            "a self lane runs here already": {"lane": {"command": ["true"], "resource": "self", "here": "GPU goldens"}},
            "a self foreground lane is not admitted": {"lane": {"command": ["true"], "resource": "self", "foreground": True}},
            "a group's own reason": {"other": heavy, "group": {"parallel": ["other"], "resource": "heavy", "here": ""}}}
        for case, lanes in invalid.items():
            with self.subTest(case):
                (self.project / "queuekeeper.json").write_text(json.dumps(
                    {"schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"], "lanes": lanes}))
                with self.assertRaises(ValueError): config.load(self.project)
        # The positive controls: a lane, and a group, that say why, a group that runs such a lane, and a
        # lane that says nothing, which goes to another Mac.
        goldens = {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "resource": "heavy",
                   "minimumTests": 1, "here": "its goldens come from this Mac's GPU"}
        lanes = {"goldens": goldens, "other": heavy,
                 "group": {"parallel": ["goldens", "other"], "resource": "heavy"},
                 "own": {"parallel": ["other"], "resource": "heavy", "here": "a measurement tied to this Mac"}}
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"], "lanes": lanes}))
        loaded = config.load(self.project)["lanes"]
        self.assertEqual([config.stays(loaded, name) for name in lanes],
                         ["the lane says: its goldens come from this Mac's GPU", None,
                          "its lane goldens says: its goldens come from this Mac's GPU",
                          "the lane says: a measurement tied to this Mac"])
        # qk run runs it here, though every heavy lane that says nothing goes to another Mac.
        status, output, error = self.run_here("goldens")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.project / ".build/queuekeeper/goldens/run.log").exists())
        self.assertFalse((self.home / remote.ROOT).exists())


class KeptSlotsTests(unittest.TestCase):
    """remote.spare treats a Mac whose admission keeps the guaranteed slots for a whole-host lane queued ahead as
    admission does, so that queuekeeper offers no work there that would be held back or compete with it (#186)."""
    IDLE = {"slots": 3, "slotsMax": 5, "busy": [], "load": 2.0, "cpuBusy": 20.0, "busyLimit": 75.0, "wholeHost": [],
            "exclusive": []}
    HELD = "the guaranteed slots of another Mac are kept for a whole-host lane queued ahead: ExampleLibrary gate"

    def test_kept_guaranteed_slots_leave_only_the_slots_beyond_them(self):
        kept = {**self.IDLE, "kept": "ExampleLibrary gate"}
        cases = [
            # A lighter lane still goes beyond the guaranteed slots, as admission admits it, while one is free.
            (kept, {}, None),
            ({**kept, "busy": [3]}, {}, None),
            ({**kept, "busy": [3, 4]}, {},
             f"{self.HELD}, and every slot beyond them up to HEAVY_SLOTS_MAX=5 (another Mac's limit) is busy"),
            ({**kept, "slotsMax": 3}, {},
             f"{self.HELD}, and every slot beyond them up to HEAVY_SLOTS_MAX=3 (another Mac's limit) is busy"),
            # Beyond them, the CPU's busy share still bounds it.
            ({**kept, "cpuBusy": 80.0}, {}, "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%)"),
            # A whole-host or exclusive lane waits its turn behind it, however idle the Mac is.
            (kept, {"whole_host": True}, f"{self.HELD}, which the lane would wait behind"),
            (kept, {"exclusive": True}, f"{self.HELD}, which the lane would wait behind"),
            # The negative controls: a reading that keeps nothing, an older toolkit's without kept and a malformed
            # one judge the slots as before, a lighter lane with every guaranteed one busy needing one beyond them.
            ({**self.IDLE, "kept": None}, {"whole_host": True}, None),
            (self.IDLE, {"whole_host": True}, None),
            ({**self.IDLE, "kept": ""}, {"exclusive": True}, None),
            ({**self.IDLE, "kept": 7, "busy": [3, 4]}, {}, None),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2]}, {}, None),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2, 3, 4]}, {},
             "every guaranteed slot of another Mac is busy (HEAVY_SLOTS=3)"),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2], "cpuBusy": 80.0}, {},
             "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%) and admitted work runs there, so "
             "it takes no more"),
        ]
        for reading, need, expected in cases:
            with self.subTest(reading=reading, need=need):
                self.assertEqual(remote.spare(reading, "another Mac", **need), expected)
        # A whole-host lane running there, or exclusive work, still says so first.
        self.assertEqual(remote.spare({**kept, "wholeHost": ["ExampleProject gate"]}, "another Mac"),
                         "another Mac is running a whole-host lane: ExampleProject gate")

    def test_a_whole_host_lane_kept_for_keeps_every_slot_and_one_that_waits_needs_every_slot_free(self):
        """vocaro/queuekeeper#536: a whole-host lane runs alone, so it waits for the slots beyond the guaranteed ones
        too, and while it waits it keeps every slot from later work (keptAll). Backfill there is for that Mac's
        admission to judge, from the work's history there (#533); placement counts no room for it. A wide lane queued
        ahead keeps the guaranteed slots only, as before (keptAll false)."""
        every = "every slot of another Mac is kept for a whole-host lane queued ahead: ExampleLibrary gate"
        kept = {**self.IDLE, "kept": "ExampleLibrary gate", "keptAll": True}
        cases = [
            (kept, {}, every),
            ({**kept, "busy": [3]}, {}, every),
            (kept, {"whole_host": True}, f"{every}, which the lane would wait behind"),
            (kept, {"width": 2}, f"{every}, which the lane would wait behind"),
            # A wide lane kept for: the slots beyond the guaranteed ones are still open.
            ({**kept, "keptAll": False}, {}, None),
            # A whole-host lane needs the slots beyond the guaranteed ones free too.
            ({**self.IDLE, "busy": [3]}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 1 beyond the guaranteed ones is busy"),
            ({**self.IDLE, "busy": [3, 4]}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 2 beyond the guaranteed ones are busy"),
            # A wide lane below the guaranteed slots still shares with work beyond them.
            ({**self.IDLE, "busy": [3]}, {"width": 2}, None),
        ]
        for reading, need, expected in cases:
            with self.subTest(reading=reading, need=need):
                self.assertEqual(remote.spare(reading, "another Mac", **need), expected)

    def test_exclusive_work_queued_ahead_leaves_no_spare_capacity_for_any_lane(self):
        """Admission holds every later request behind a live exclusive request queued ahead, so a Mac whose reading
        reports one (queuedExclusive) has no spare capacity for any lane, however idle it is (#191)."""
        queued = {**self.IDLE, "queuedExclusive": "bench", "kept": None}
        refused = "exclusive work is queued ahead on another Mac: bench"
        for need in [{}, {"whole_host": True}, {"exclusive": True}]:
            with self.subTest(need=need):
                self.assertEqual(remote.spare(queued, "another Mac", **need), refused)
                # The negative controls: a reading that reports none, an older toolkit's without the key and a
                # malformed one find the idle Mac's capacity as before.
                for reading in [{**self.IDLE, "queuedExclusive": None}, self.IDLE, {**self.IDLE, "queuedExclusive": ""},
                                {**self.IDLE, "queuedExclusive": 7}]:
                    self.assertIsNone(remote.spare(reading, "another Mac", **need), reading)
        # Work running there still says so first.
        self.assertEqual(remote.spare({**queued, "exclusive": ["simulator bench"]}, "another Mac"),
                         "exclusive work holds another Mac: simulator bench")
        # So queuekeeper sends the lane to this Mac's queue when only another Mac has exclusive work queued.
        offered = remote.Offer("gate", "", lambda host, sent: 0)
        with patch.object(remote, "capacity_there", return_value={**queued, "screen": None}), \
                patch.object(remote.offload_host, "capacity", return_value={**self.IDLE, "screen": None}):
            self.assertEqual(farm_fixture.choice(offered), refused.replace("another Mac", "fake"))

    def test_settle_time_and_memory_pressure_withhold_the_slots_beyond_kept_ones(self):
        """Beyond the guaranteed slots kept for a whole-host lane queued ahead, a lighter lane has spare capacity only
        once the Mac has settled for HEAVY_SETTLE_SECONDS since its last admission and while its memory pressure is
        normal, as admission takes such a slot (resources.Admission._extra_refusal, #201)."""
        kept = {**self.IDLE, "kept": "ExampleLibrary gate", "sinceAdmission": 120.0, "settle": 30.0, "memory": 1}
        cases = [
            (kept, None),
            ({**kept, "sinceAdmission": None}, None),
            ({**kept, "sinceAdmission": 30.0}, None),
            ({**kept, "sinceAdmission": 12.7}, f"{self.HELD}, and the CPU of another Mac does not yet show the job "
                                               "admitted 12s ago, within HEAVY_SETTLE_SECONDS=30"),
            ({**kept, "memory": 2}, f"{self.HELD}, and on another Mac memory pressure is level 2 (warning), not 1 (normal)"),
            ({**kept, "memory": 4}, f"{self.HELD}, and on another Mac memory pressure is level 4 (critical), not 1 (normal)"),
            ({**kept, "memory": None}, f"{self.HELD}, and on another Mac memory pressure, which must be level 1 "
                                       "(normal), cannot be read"),
            ({**kept, "memory": "1"}, f"{self.HELD}, and on another Mac memory pressure, which must be level 1 "
                                      "(normal), cannot be read"),
            # The CPU's busy share still comes first, as in admission, after the settle time.
            ({**kept, "memory": 2, "cpuBusy": 80.0}, "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%)"),
            # The negative controls: an older toolkit's reading without the keys, and malformed settle readings,
            # withhold nothing by them.
            ({key: value for key, value in kept.items() if key not in ("sinceAdmission", "settle", "memory")}, None),
            ({**kept, "sinceAdmission": 1.0, "settle": None}, None),
            ({**kept, "sinceAdmission": True, "settle": 30.0}, None),
            ({**kept, "sinceAdmission": "1", "settle": 30.0}, None),
        ]
        for reading, expected in cases:
            with self.subTest(reading=reading):
                self.assertEqual(remote.spare(reading, "another Mac"), expected)
        # A guaranteed slot needs neither: without kept slots, an unsettled Mac under pressure still has one spare.
        for need in [{}, {"whole_host": True}, {"exclusive": True}]:
            with self.subTest(need=need):
                self.assertIsNone(remote.spare({**kept, "kept": None, "sinceAdmission": 1.0, "memory": 4}, "another Mac",
                                               **need))
        # A whole-host or exclusive lane behind the kept slots still says it waits its turn.
        self.assertEqual(remote.spare({**kept, "memory": 4}, "another Mac", whole_host=True),
                         f"{self.HELD}, which the lane would wait behind")

    def test_this_macs_reading_does_not_count_the_works_own_place(self):
        """A whole-host lane that waits here keeps its place in this Mac's queue between offers (resources.Place);
        queuekeeper's reading of this Mac for it does not count that place as a request queued ahead of it."""
        offered = remote.Offer("gate", "", lambda host, sent: 0, whole_host=True)
        # A busy guaranteed slot there, which a whole-host lane needs free, so that choose reads this Mac.
        loaded = {**self.IDLE, "busy": [0], "screen": None}
        with patch.object(remote, "capacity_there", return_value=loaded), \
                patch.object(remote.offload_host, "capacity", return_value={**self.IDLE, "screen": None}) as here:
            self.assertIsNotNone(farm_fixture.choice(offered))
            here.assert_called_once_with(own=None, before=offered.started)
            here.reset_mock()
            offered.place = resources.Place()
            farm_fixture.choice(offered)
            here.assert_called_once_with(own=offered.place.identity, before=offered.started)
        # Its admission here hands it the place it keeps.
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                "HEAVY_SLOT_DIR": directory, "QUEUEKEEPER_GATE_LOCK_FILE": str(Path(directory) / "gate"), "HEAVY_SLOTS": "1",
                "HEAVY_SLOTS_MAX": "1"}), contextlib.ExitStack() as stack:
            os.environ.pop(resources.TOKEN, None)
            offered.place = None
            with patch.object(cli, "screen_wait", return_value=None), contextlib.redirect_stderr(StringIO()):
                cli.admitted_here(stack, "gate", "gate", 0, offered=offered, once=True, whole_host=True)
            self.assertIsInstance(offered.place, resources.Place)


class KeptResultsPruneTests(unittest.TestCase):
    """The rule by which qk disk reclaims the lane results kept by commit beside the receipts (#218), by state alone
    (historical issue 571)."""
    PASSED = {"exitStatus": 0, "outcome": "passed", "stopped": False}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base, self.order = Path(self.temp.name) / "store", itertools.count(1)
        results = Path(self.temp.name) / "results"
        (results / "suites").mkdir(parents=True)
        (results / "suites/shard.log").write_text("passed after 0.7 seconds\n")
        self.results = results
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        self.ended = ended.pid

    def kept(self, commit, lane="gate", result=PASSED, writer=None, results=True):
        """Keep a run as the process writer, an ended one by default, later than every run kept before it."""
        with patch.object(remote.os, "getpid", return_value=writer or self.ended):
            remote.keep(self.base / commit, lane, {"lane": lane, "commit": commit, "result": result},
                        self.results if results else None)
        stamp = 1_000_000 + next(self.order)
        os.utime(self.base / commit / f"{lane}.json", (stamp, stamp))
        return self.base / commit / f"{lane}.results"

    def test_a_passing_runs_results_go_once_a_later_commit_keeps_the_lanes_and_its_writer_ended(self):
        old = self.kept("c1")
        check = self.kept("c2", "check")
        # Another lane's later results do not count, so the gate's only results stay.
        self.assertEqual(remote.results_past_rule(self.base), [])
        newest = self.kept("c3")
        self.assertEqual(remote.results_past_rule(self.base), [old])
        # Listing them removes nothing.
        self.assertTrue(old.exists())
        self.assertEqual(remote.prune_results(self.base), [old])
        self.assertEqual([old.exists(), check.exists(), newest.exists()], [False, True, True])
        # Every receipt stays, still naming its results.
        self.assertEqual(json.loads((old.parent / "gate.json").read_text())["keptResults"], "gate.results")
        self.assertEqual(remote.prune_results(self.base), [])

    def test_pruned_runs_counts_the_runs_whose_kept_results_are_gone(self):
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 0)
        self.kept("c1")
        self.kept("c1")  # a rerun: the first becomes attempt 1
        self.kept("c2", results=False)  # a run that kept no results has none to lose
        self.kept("c3", "check")
        self.kept("c4")
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 0)
        failed = self.kept("c5", result={"exitStatus": 1, "outcome": "failed"})
        self.kept("c6")
        self.assertEqual(len(remote.prune_results(self.base)), 3)
        # The two passing runs at c1 and the one at c4 are gone; the failed run's results, c6's and another lane's stay.
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 3)
        self.assertEqual(remote.pruned_runs(self.base, "check"), 0)
        self.assertTrue(failed.exists())
        # A receipt that cannot be read counts for nothing.
        (self.base / "c4" / "gate.json").write_text("[")
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 2)

    def test_results_stay_while_the_process_that_kept_them_lives(self):
        old = self.kept("c1", writer=os.getpid())
        self.kept("c2")
        self.assertEqual(json.loads((old.parent / "gate.json").read_text())["keptByProcess"], os.getpid())
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(old.exists())
        with patch.object(remote.lane_wait, "alive", return_value=False):
            self.assertEqual(remote.prune_results(self.base), [old])

    def test_a_failed_unmeasured_or_unreadable_runs_results_stay(self):
        stay = {"failed": {"exitStatus": 1, "outcome": "failed"},
                "unmeasured": {"exitStatus": 3, "outcome": "unmeasured"},
                "stopped": {**self.PASSED, "stopped": True},
                "judged": {**self.PASSED, "receipt": {"outcome": "failed"}}}
        folders = [self.kept(commit, result=result) for commit, result in stay.items()]
        # One kept with no process named, and one whose receipt cannot be read.
        for commit, text in [("unnamed", json.dumps({"result": self.PASSED})), ("unreadable", "{")]:
            folders.append(self.kept(commit))
            receipt = self.base / commit / "gate.json"
            stamp = receipt.stat().st_mtime
            receipt.write_text(text)
            os.utime(receipt, (stamp, stamp))
        self.kept("newest")
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(all(folder.exists() for folder in folders))

    def test_each_run_at_an_older_commit_is_judged_by_itself(self):
        self.kept("c1", result={"exitStatus": 1, "outcome": "failed"})
        self.kept("c1")
        latest = self.kept("c1")
        only = self.kept("c2")
        self.kept("c2")
        newest = self.kept("c3")
        self.kept("c3")
        attempts = self.base / "c1/gate.attempts"
        self.assertEqual(sorted(remote.prune_results(self.base)),
                         sorted([attempts / "2/results", latest, self.base / "c2/gate.attempts/1/results", only]))
        # The failed attempt keeps its number, and every attempt its receipt.
        self.assertEqual([number for number, _ in remote.kept_runs(attempts)], [1])
        self.assertTrue((attempts / "2/receipt.json").is_file())
        # A commit with no results left is no longer listed; the latest commit keeps every attempt.
        self.assertEqual(remote.all_kept_results(self.base)["gate"], [newest, attempts])
        self.assertEqual([number for number, _ in remote.kept_runs(newest)], [1, 2])

    def test_a_later_commit_that_kept_no_results_removes_none(self):
        old = self.kept("c1")
        self.kept("c2", results=False)
        self.assertEqual(remote.all_kept_results(self.base)["gate"], [old])
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(old.exists())

    def test_a_store_with_no_kept_results_prunes_nothing(self):
        self.assertEqual(remote.results_past_rule(self.base), [])
        self.kept("c1", results=False)
        self.assertEqual(remote.all_kept_results(self.base), {})
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue((self.base / "c1/gate.json").exists())


class AdmissionRecoveryThereTests(unittest.TestCase):
    """Recovery reaches the remote launcher through the existing login-shell transport (#145)."""

    def test_remote_launcher_uses_a_configured_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "shared checkouts"
            launcher = root / "queuekeeper/bin/qk"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('import json, sys\nprint(json.dumps(sys.argv[1:]))\n')
            def run(_host, script, **_options):
                return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
                                      env={**os.environ, offload_host.CHECKOUTS_VARIABLE: str(root)})
            with patch.object(remote, "ssh", side_effect=run), contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(remote.toolkit_qk("worker", ["devices", "status"], project=True), 0)
            self.assertEqual(json.loads(output.getvalue()), ["--project", str(root / "queuekeeper"), "devices", "status"])

    def test_listing_and_recovery_use_the_remote_login_shell_and_preserve_the_verdict(self):
        for owner, status in [(None, 0), ("56766", 1), ("a" * 32, 0), ("value; echo unsafe", 2)]:
            with self.subTest(owner=owner), \
                    patch.object(remote.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], status, stdout="remote listing or refusal\n", stderr="remote diagnostic\n")) as run, \
                    contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error, \
                    patch.object(resources, "recover", side_effect=AssertionError("local recovery")):
                arguments = ["admissions", "recover", "--host", "worker"] + ([] if owner is None else [owner])
                self.assertEqual(cli.main(arguments), status)
                self.assertEqual(output.getvalue(), "remote listing or refusal\n")
                self.assertEqual(error.getvalue(), "remote diagnostic\n")
                command = run.call_args.args[0]
                self.assertIn("BatchMode=yes", command)
                self.assertEqual(command[-2], "worker")
                script = ('case "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}" in /*) ;; '
                          '*) echo "QUEUEKEEPER_CHECKOUTS_DIR must be absolute" >&2; exit 1 ;; esac; '
                          'python3 "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper"/bin/qk admissions recover')
                if owner is not None: script += " " + shlex.quote(owner)
                self.assertEqual(command[-1], remote.login(script))
                options = run.call_args.kwargs
                self.assertEqual(options["stdin"], subprocess.DEVNULL)
                self.assertEqual(options["timeout"], remote.CENSUS_TIMEOUT)

    def test_a_failed_connection_does_not_recover_locally(self):
        for failure in [OSError("no ssh"), subprocess.TimeoutExpired("ssh", 60)]:
            with self.subTest(failure=failure), patch.object(remote, "ssh", side_effect=failure), \
                    patch.object(resources, "recover", side_effect=AssertionError("local recovery")), \
                    contextlib.redirect_stderr(StringIO()) as error:
                self.assertEqual(cli.main(["admissions", "recover", "--host", "worker"]), 2)
                self.assertIn("queuekeeper:", error.getvalue())

    def test_without_a_host_recovery_stays_local(self):
        with patch.object(resources, "recover", return_value=1) as recover, \
                patch.object(remote, "ssh", side_effect=AssertionError("asked remote host")):
            self.assertEqual(cli.main(["admissions", "recover", "56766"]), 1)
            recover.assert_called_once_with("56766")


class AdmissionLogThereTests(unittest.TestCase):
    """Another Mac's admission log, which `qk admissions usage` fetches over ssh as capacity_there asks."""

    def test_the_farm_mac_sends_its_lines_from_a_time_and_this_mac_reads_them(self):
        line = lambda moment, identity: json.dumps({"time": moment, "event": "admitted", "identity": identity, "pid": 1,
                                                    "kind": "heavy", "label": "Alpha gate", "slots": [0], "waited": 0})
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
            # Every generation, oldest first; a line too old is left out, and one without a readable time is
            # passed on for this Mac to count as unreadable.
            Path(directory, "admissions.2.jsonl").write_text(line("2026-11-06T09:15:00+00:00", "older") + "\n")
            # One last written before the time is not read.
            Path(directory, "admissions.3.jsonl").write_text("not read\n")
            os.utime(Path(directory, "admissions.3.jsonl"), (1, 1))
            Path(directory, "admissions.1.jsonl").write_text(line("2026-11-06T08:00:00+00:00", "old") + "\n"
                                                             + line("2026-11-06T09:30:00+00:00", "a") + "\n")
            Path(directory, "admissions.jsonl").write_text(line("2026-11-06T10:00:00+00:00", "b") + "\nnot json\n")
            since = datetime(2026, 11, 6, 9, tzinfo=timezone.utc)
            sent = offload_host.admission_log(since.timestamp())
        self.assertEqual([json.loads(each)["identity"] if each != "not json" else each for each in sent["lines"]],
                         ["older", "a", "b", "not json"])
        with patch.object(remote, "ask", return_value=sent) as asked:
            entries = remote.admission_log_there("worker", since)
        self.assertEqual(asked.call_args.args, ("worker", {"admissionLog": since.timestamp()}))
        self.assertEqual([entry["identity"] for entry in entries], ["older", "a", "b"])
        # The negative control: an answer without lines, from an older toolkit or a failure there, is unavailable.
        for answer in [{"error": "no log"}, None, {"lines": "x"}]:
            with self.subTest(answer=answer), patch.object(remote, "ask", return_value=answer), \
                    self.assertRaisesRegex(remote.Unavailable, "worker did not send its admission log"):
                remote.admission_log_there("worker", since)


class AdmissionsThereTests(unittest.TestCase):
    """Another Mac's `qk admissions now` reading: one bounded ssh request, and unknown when it fails (#342)."""

    def run_with(self, outcome):
        calls = []
        def run(command, **options):
            calls.append((command, options))
            if isinstance(outcome, BaseException): raise outcome
            return outcome(command) if callable(outcome) else outcome
        with patch.object(remote.subprocess, "run", side_effect=run), patch.object(remote, "rediscover") as searched:
            try: return remote.admissions_there("worker", budget=7), calls
            finally: searched.assert_not_called()

    def test_a_valid_reading_comes_back_from_one_bounded_request(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
            reading = offload_host.answer({"admissionsNow": offload_host.NOW_SCHEMA})
        self.assertEqual((reading["state"], reading["holders"], reading["waiters"]), ("observed", [], []))
        def there(command):
            # What runs there is offload_host itself, asked for its reading, in the login shell.
            self.assertIn('{"admissionsNow": 1}', command[-1])
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reading) + "\n", stderr="")
        found, calls = self.run_with(there)
        self.assertEqual(found, reading)
        (command, options), = calls
        self.assertEqual(options["timeout"], 7)
        self.assertIn("ConnectTimeout=7", command)
        self.assertNotIn(f"ConnectTimeout={remote.CONNECT_TIMEOUT}", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("worker", command)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_unreachable_slow_and_malformed_farm_macs_raise_unavailable(self):
        reply = lambda code, out="", err="": lambda command: subprocess.CompletedProcess(command, code, stdout=out, stderr=err)
        cases = [(subprocess.TimeoutExpired("ssh", 7), remote.Unreachable, "did not answer in 7s"),
                 (reply(255, err="ssh: connect to host worker port 22: Host is down"), remote.Unreachable, "Host is down"),
                 (reply(0, out="not json"), remote.Unavailable, "did not report its admissions"),
                 (reply(0, out=json.dumps({"schemaVersion": 2, "state": "observed", "reasons": []})), remote.Unavailable,
                  "did not report"),
                 (reply(0, out=json.dumps({"error": "this Mac's toolkit reads admissionsNow version 1"})),
                  remote.Unavailable, "reads admissionsNow version"),
                 (reply(0, out="x" * (remote.ADMISSIONS_BYTES + 1)), remote.Unavailable, "more than a reading's")]
        for outcome, kind, words in cases:
            with self.subTest(words=words), self.assertRaisesRegex(kind, words):
                self.run_with(outcome)
        # An older toolkit there answers the version it does not read with an error, which offload_host gives.
        self.assertIn("error", offload_host.answer({"admissionsNow": 2}))

    def test_a_reading_that_did_not_come_in_time_says_whether_the_ssh_port_still_answers(self):
        """#662: `qk admissions now` showed a Mac too loaded to answer as it shows one that is off."""
        def found(*outcomes, **more):
            return {"addresses": [{"address": "192.0.2.10", "seconds": 0.07, "outcome": outcome} for outcome in outcomes],
                    **more}
        silent = "worker did not answer in 7s, and nothing took a connection on its ssh port either"
        cases = [(found("No route to host", "connected"), "worker did not answer in 7s, though its ssh port took a "
                  "connection in 0.07 s, so it is there but busy or its link slow", "ssh worker uptime"),
                 (found("no answer in 1 s"), silent, "once it is awake"),
                 ({"unresolved": "nodename nor servname provided"}, silent, "once it is awake"),
                 ({"unchecked": "through a proxy"}, "worker did not answer in 7s", "once it is awake")]
        for reached, problem, fix in cases:
            with self.subTest(reached=reached), patch.object(remote, "connection", return_value=reached) as tried, \
                    self.assertRaises(remote.Unreachable) as raised:
                self.run_with(subprocess.TimeoutExpired("ssh", 7))
            self.assertEqual(raised.exception.problem, problem)
            self.assertIn(fix, raised.exception.fix)
            self.assertEqual(tried.call_args.args, ("worker", 1))

    def test_this_macs_reading_stands_when_the_farm_mac_is_unreachable(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}), \
                patch.object(remote.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 7)):
            found = resources.admissions_now(macs=lambda: [farm_fixture.mac("worker")])
        here, there = found["hosts"]
        self.assertEqual((here["role"], here["state"], here["waiters"]), ("here", "observed", []))
        self.assertEqual((there["name"], there["state"], there["holders"], there["waiters"]),
                         ("worker", "unknown", None, None))


class DispatchResultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "remote"

    def test_dropped_environment_needs_a_work_receipt_and_omits_the_xcode_selection_sent_in_the_plan(self):
        variable = "PROJECT_SIM_RUNTIME"
        developer = "/Applications/Xcode.app/Contents/Developer"
        config = {"lanes": {"wrapper": {"command": ["./wrapper"],
                                       "environmentInputs": [variable, "DEVELOPER_DIR"]}}}
        with patch.dict(os.environ, {variable: "runtime", "DEVELOPER_DIR": developer}):
            receipt = {"outcome": "passed"}
            matches = [{"environment": {"DEVELOPER_DIR": developer}}]
            self.assertEqual(remote.dropped_environment(config, "wrapper", {"stage": "work", "receipt": receipt},
                                                         matches), [variable])
            self.assertEqual(remote.dropped_environment(config, "wrapper", {"stage": "work", "receipt": receipt}),
                             ["DEVELOPER_DIR", variable])
            early = ({"stage": "provision", "receipt": receipt}, {"stage": "work"},
                     {"stage": "work", "receipt": {"outcome": "not-started"}})
            for result in early:
                with self.subTest(result=result):
                    self.assertEqual(remote.dropped_environment(config, "wrapper", result, matches), [])

    def staged(self, label):
        staging = self.base / f".admit.{label}"
        staging.mkdir(parents=True)
        (staging / "output.log").write_text(f"ran {label}\n")
        return staging

    def test_dispatches_of_one_name_file_their_results_in_turn_and_each_keeps_its_own(self):
        inside, release, copying = threading.Event(), threading.Event(), shutil.copytree

        def copy(source, destination, **options):
            # The first dispatch to copy its results holds there, inside the lock, until released.
            if not inside.is_set():
                inside.set()
                release.wait(stretched(30))
            return copying(source, destination, **options)
        filed = {}
        filing = lambda label: filed.__setitem__(label, remote.file_results(
            self.base, "admit", f"20261029T120000Z-{label}", self.staged(label), {"run": label}))
        with patch.object(remote.shutil, "copytree", side_effect=copy):
            first = threading.Thread(target=filing, args=("first",))
            first.start()
            self.assertTrue(inside.wait(stretched(30)))
            second = threading.Thread(target=filing, args=("second",))
            second.start()
            time.sleep(0.5)
            # The second waits for the first, whose results are not yet the latest. Fixed: a window in which
            # nothing may happen, which load can only make pass.
            self.assertTrue(second.is_alive())
            self.assertNotIn("second", filed)
            self.assertFalse((self.base / "admit").exists())
            release.set()
            for thread in (first, second): thread.join(stretched(30))
        for label in ("first", "second"):
            self.assertEqual((filed[label] / "output.log").read_text(), f"ran {label}\n")
            self.assertEqual(json.loads((filed[label] / "source.json").read_text()), {"run": label})
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()),
                         sorted([remote.DISPATCHES, ".admit.lock", "admit"]))
        # A record of a dispatch that ran nothing leaves the latest as it was.
        record = remote.file_results(self.base, "admit", "20261029T120001Z-third", receipt={"run": "third"}, latest=False)
        self.assertEqual(json.loads((record / "source.json").read_text()), {"run": "third"})
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")

    def filed(self, stamp, result, latest=True, live=()):
        """A dispatch of admit named for stamp and process 100, filed with a receipt whose result is result (none
        when it is None) while the processes live still run; its directory."""
        receipt = None if result is None else {"lane": "admit", "result": result}
        with patch.object(remote.lane_wait, "alive", side_effect=lambda pid: pid in live):
            return remote.file_results(self.base, "admit", stamp, None if not latest else self.staged(stamp),
                                       receipt, latest=latest)

    def kept(self):
        return sorted(path.name for path in (self.base / remote.DISPATCHES / "admit").iterdir())

    def test_a_passing_dispatch_goes_once_a_later_one_files_and_a_failed_one_stays_until_the_worktree_goes(self):
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        failures = {"failed": {"exitStatus": 1, "receipt": {"outcome": "failed"}},
                    "unmeasured": {"exitStatus": lane_results.UNMEASURED, "receipt": {"outcome": "unmeasured"}},
                    "stopped": {"exitStatus": 0, "stopped": True},
                    "judged": {"exitStatus": 0, "receipt": {"outcome": "failed", "error": "ran fewer tests"}},
                    "provision": {"exitStatus": 0, "stage": "provision"}}
        with contextlib.redirect_stderr(StringIO()) as error:
            first = self.filed("20261029T120000Z-100", passing)
            for number, result in enumerate(failures.values(), start=1):
                self.filed(f"20261029T12000{number}Z-100", result)
            self.filed("20261029T120006Z-100", None)  # lost: its log, and no receipt
            self.filed("20261029T120007Z-100", passing)
            # A record of a dispatch that ran nothing is no later result: the pass before it stays.
            self.filed("20261029T120008Z-100", {"exitStatus": 1}, latest=False)
            self.assertIn("20261029T120007Z-100", self.kept())
            self.filed("20261029T120009Z-100", passing)
        self.assertEqual(self.kept(), [f"20261029T12000{number}Z-100" for number in (1, 2, 3, 4, 5, 6, 8, 9)])
        self.assertIn(f"remote: removed {first}: it passed, and 20261029T120001Z-100 has filed its results since",
                      error.getvalue())
        self.assertIn("removed " + str(first.with_name("20261029T120007Z-100")), error.getvalue())
        self.assertEqual(error.getvalue().count("remote: removed"), 2)
        # The latest is the newest filed, whatever became of the others.
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran 20261029T120009Z-100\n")

    def test_a_passing_dispatch_stays_while_the_process_that_sent_it_runs(self):
        # Overlapping dispatches of one lane: the older passes and files while the newer runs, then the newer files
        # while the older's process still reads its own (lane_report); it goes at the next filing after that process.
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120000Z-101", passing, live={101, 102})
            self.filed("20261029T120001Z-102", passing, live={101, 102})
            self.assertEqual(self.kept(), ["20261029T120000Z-101", "20261029T120001Z-102"])
            # The newer, filed second, is the latest; the older, its process ended, goes when a third files.
            self.filed("20261029T120002Z-103", {"exitStatus": 1}, live={103})
        self.assertEqual(self.kept(), ["20261029T120002Z-103"])
        # A name that says no process, or a receipt that cannot be read, stays.
        with contextlib.redirect_stderr(StringIO()):
            odd = self.filed("20261029T120003Z-later", passing)
            unread = self.filed("20261029T120004Z-104", passing)
            (unread / "source.json").write_text("{")
            self.filed("20261029T120005Z-105", passing)
        self.assertEqual(self.kept(), ["20261029T120002Z-103", odd.name, unread.name, "20261029T120005Z-105"])

    def test_selected_dispatches_keep_receipts_and_returned_results_until_released(self):
        root = Path(self.temp.name) / "project"
        self.base = root / ".build/queuekeeper/remote"
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        with contextlib.redirect_stderr(StringIO()) as error:
            with patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: "1"}):
                first = self.filed("20261029T120000Z-101", passing)
                (first / "results").mkdir()
                (first / "results/evidence.json").write_text('{"tests": 15}\n')
                second = self.filed("20261029T120001Z-102", passing)
            ordinary = self.filed("20261029T120002Z-103", passing)
            self.filed("20261029T120003Z-104", passing)
        self.assertFalse(ordinary.exists())
        self.assertEqual(json.loads((first / "source.json").read_text())["result"], passing)
        self.assertEqual((first / "results/evidence.json").read_text(), '{"tests": 15}\n')
        self.assertTrue((second / "source.json").is_file())
        self.assertIn(f"qk remote release-results admit {first.name}", error.getvalue())
        arguments = ["--project", str(root), "remote", "release-results", "admit", first.name]
        with contextlib.redirect_stdout(StringIO()) as said:
            self.assertEqual(cli.main(arguments), 0)
            self.assertEqual(cli.main(arguments), 0)
        self.assertIn("ordinary state-based cleanup", said.getvalue())
        self.assertTrue(first.exists())  # Releasing preservation does not delete evidence.
        self.assertFalse((first / remote.PRESERVE_RESULTS).exists())
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120004Z-105", passing)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran 20261029T120004Z-105\n")

    def test_preservation_is_marked_before_overlapping_dispatches_publish_and_prune(self):
        inside, release, second_started = threading.Event(), threading.Event(), threading.Event()
        copying = shutil.copytree
        passing = {"result": {"exitStatus": 0, "receipt": {"outcome": "passed"}}}

        def copy(source, destination, **options):
            if source.name == "20261029T120000Z-101":
                self.assertTrue((source / remote.PRESERVE_RESULTS).is_file())
                inside.set()
                self.assertTrue(release.wait(stretched(30)))
            return copying(source, destination, **options)

        def file_second():
            second_started.set()
            return remote.file_results(self.base, "admit", "20261029T120001Z-102", self.staged("second"),
                                       passing, preserve=False)

        with patch.object(remote.shutil, "copytree", side_effect=copy), \
                patch.object(remote.lane_wait, "alive", return_value=False), \
                contextlib.redirect_stderr(StringIO()), ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(remote.file_results, self.base, "admit", "20261029T120000Z-101",
                                    self.staged("first"), passing, preserve=True)
            try:
                self.assertTrue(inside.wait(stretched(30)))
                second = executor.submit(file_second)
                self.assertTrue(second_started.wait(stretched(30)))
            finally:
                release.set()
            first, second = first.result(stretched(30)), second.result(stretched(30))
        self.assertEqual((first / "output.log").read_text(), "ran first\n")
        self.assertEqual(json.loads((first / "source.json").read_text()), passing)
        self.assertEqual((second / "output.log").read_text(), "ran second\n")
        self.assertFalse((second / remote.PRESERVE_RESULTS).exists())
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")

    def test_a_sender_lost_just_after_filing_a_returned_receipt_leaves_selected_evidence_preserved(self):
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        staging = self.staged("interrupted")
        (staging / "source.json").write_text(json.dumps({"result": passing}))
        rename = Path.rename

        def interrupted(source, destination):
            result = rename(source, destination)
            if source == staging: raise RuntimeError("sender ended after rename")
            return result

        with patch.object(Path, "rename", new=interrupted), self.assertRaisesRegex(RuntimeError, "sender ended"):
            remote.file_results(self.base, "admit", "20261029T120000Z-101", staging, preserve=True)
        own = self.base / remote.DISPATCHES / "admit/20261029T120000Z-101"
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120001Z-102", passing)
        self.assertEqual(json.loads((own / "source.json").read_text()), {"result": passing})
        self.assertEqual((own / "output.log").read_text(), "ran interrupted\n")

    def test_preservation_validates_the_caller_setting_before_sending_any_work(self):
        for value, expected in [("0", False), ("1", True)]:
            with self.subTest(value=value), patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: value}):
                self.assertIs(remote.preserve_results(), expected)
        for value in ("", "true", "yes", "2"):
            with self.subTest(value=value), patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: value}), \
                    patch.object(remote, "git", side_effect=AssertionError("prepared a commit")), \
                    patch.object(remote, "ssh", side_effect=AssertionError("contacted another Mac")):
                with self.assertRaisesRegex(ValueError, "must be 0 or 1"):
                    remote.execute(Path(self.temp.name), {}, "fake", ["true"])

    def test_release_rejects_other_paths_and_does_not_follow_a_dispatch_link(self):
        root = Path(self.temp.name) / "project"
        base = root / ".build/queuekeeper/remote"
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        marker = outside / remote.PRESERVE_RESULTS
        marker.touch()
        runs = base / remote.DISPATCHES / "admit"
        runs.mkdir(parents=True)
        (runs / "linked").symlink_to(outside, target_is_directory=True)
        for lane, dispatch in [("../outside", "one"), ("admit", "../outside"), ("admit", "."),
                               ("admit", "linked"), ("admit", "missing")]:
            with self.subTest(lane=lane, dispatch=dispatch), self.assertRaises(ValueError):
                remote.release_results(root, lane, dispatch)
        self.assertTrue(marker.is_file())

    def test_two_dispatches_in_one_second_of_one_process_each_keep_their_own(self):
        with contextlib.redirect_stderr(StringIO()):
            first = remote.file_results(self.base, "admit", "20261029T130000Z-1", self.staged("a"))
            second = remote.file_results(self.base, "admit", "20261029T130000Z-1", self.staged("b"))
        self.assertNotEqual(first, second)
        self.assertEqual((second / "output.log").read_text(), "ran b\n")


class PushRecordTests(unittest.TestCase):
    def test_a_push_record_reads_each_phase_and_what_git_reports(self):
        lines = [(0.035, "Enumerating objects: 3, done."), (0.035, "Counting objects: 100% (3/3), done."),
                 (0.036, "Writing objects:  33% (1/3)"),
                 (0.470, "Writing objects: 100% (3/3), 24.01 MiB | 55.24 MiB/s, done."),
                 (0.470, "Total 3 (delta 0), reused 0 (delta 0), pack-reused 0 (from 0)"),
                 (0.954, "To fake:Development/build-host/repositories/source.git"),
                 (0.954, " * [new reference]   19ddd2a5 -> refs/queuekeeper/hosts/19ddd2a5")]
        found = remote.pushed(lines)
        self.assertEqual(found["phases"], {"connect": 0.035, "pack": 0.001, "transfer": 0.434, "receiver": 0.484})
        self.assertEqual((found["objects"], found["reused"], found["written"], found["bytes"]),
                         (3, 0, "24.01 MiB", round(24.01 * (1 << 20))))
        self.assertEqual((found["said"], found["negotiationFailed"]), ([], False))
        # A push that found the commit there writes no pack; one whose negotiation failed says so.
        found = remote.pushed([(0.026, "Everything up-to-date")])
        self.assertEqual((found["phases"], found["said"]), ({}, ["Everything up-to-date"]))
        self.assertNotIn("bytes", found)
        said = ["warning: --negotiate-only requires protocol v2", "fatal: the remote end hung up unexpectedly",
                "warning: push negotiation failed; proceeding anyway with push"]
        found = remote.pushed([(0.01 * index, line) for index, line in enumerate(said)]
                              + [(0.05, "Writing objects: 100% (6/6), 282 bytes | 282.00 KiB/s, done."),
                                 (0.05, "Total 6 (delta 0), reused 0 (delta 0)")])
        self.assertEqual((found["said"], found["negotiationFailed"], found["bytes"]), (said, True, 282))
        # The phases stop at the first mark the lines lack: a push cut off while it wrote.
        found = remote.pushed([(0.03, "Enumerating objects: 3, done."), (0.04, "Writing objects:  33% (1/3)")])
        self.assertEqual(found["phases"], {"connect": 0.03, "pack": 0.01})


if __name__ == "__main__":
    unittest.main()


# Another Mac's Homebrew, in a prefix of its own: it records what it installs, links a python3
# when python is installed, and answers `brew info --json=v2` from those records.
FAKE_BREW = """#!/bin/sh
prefix=$(cd "$(dirname "$0")/.." && pwd)
case "$1" in
    shellenv) echo "export PATH=\\"$prefix/bin:\\$PATH\\"" ;;
    --prefix) echo "$prefix" ;;
    --cellar) echo "$prefix/Cellar" ;;
    install)
        shift
        if [ "$1" = --dry-run ]; then shift; echo "==> Would install $# formulae"; echo "$*"; exit 0; fi
        echo "$*" >> "$prefix/installs.log"
        for formula in "$@"; do
            echo '{"formulae": [{"installed": [{"version": "1"}]}]}' > "$prefix/installed-$formula"
            if [ "$formula" = python ]; then ln -sf "$FAKE_PYTHON" "$prefix/bin/python3"; fi
        done ;;
    info)
        if [ -e "$prefix/installed-$3" ]; then cat "$prefix/installed-$3"
        else echo '{"formulae": [{"installed": []}]}'; fi ;;
    *) exit 1 ;;
esac
"""


# ssh to another Mac whose PATH holds only the system's tools, as a fresh Mac's does, so this
# Mac's own Homebrew is never reached.
SETUP_SSH = FAKE_SSH.replace('HOME="$FAKE_HOME"', 'PATH="$FAKE_PATH" HOME="$FAKE_HOME"')


# A login shell that reads ~/.zprofile, as zsh's does.
PROFILE_SHELL = """#!/bin/sh
if [ "$1" = -l ]; then shift; if [ -f "$HOME/.zprofile" ]; then . "$HOME/.zprofile"; fi; fi
exec /bin/sh "$@"
"""


class RemoteSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.home = base / "second-mac-home"
        self.home.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", SETUP_SSH), ("login-shell", PROFILE_SHELL)]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        self.prefix = base / "homebrew"
        self.brew = self.prefix / "bin/brew"
        self.local_prefix = base / "local-homebrew"
        self.install_homebrew(self.local_prefix / "bin/brew")
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        self.environment = patch.dict(os.environ, {
            "PATH": f"{self.local_prefix}/bin:{tools}:{os.environ['PATH']}", "FAKE_HOME": str(self.home),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "FAKE_PYTHON": sys.executable})
        self.environment.start()
        self.patches = [patch.object(remote, "BREW", [str(self.brew)]),
                        patch.object(plugins, "REMOTE_SETUP_CHECKS", [])]
        for item in self.patches: item.start()

    def tearDown(self):
        for item in self.patches: item.stop()
        self.environment.stop()
        self.temp.cleanup()

    def install_homebrew(self, brew=None):
        brew = brew or self.brew
        brew.parent.mkdir(parents=True)
        brew.write_text(FAKE_BREW)
        host_isolation.executable(brew)

    def formula_inventory(self, prefix, **versions):
        for formula, installed in versions.items():
            (prefix / f"installed-{formula}").write_text(json.dumps({
                "formulae": [{"installed": [{"version": version} for version in installed]}]}))

    def setup_version_checks(self):
        self.install_homebrew()
        self.brew.with_name("python3").symlink_to(sys.executable)
        self.formula_inventory(self.prefix, **dict.fromkeys(remote.formulae(), ["1"]))
        self.profile = self.home / ".zprofile"
        self.profile.write_text(f'eval "$({self.brew} shellenv)"\n')

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), "remote", "setup", "--host", "fake", *arguments])
        return status, output.getvalue(), error.getvalue()

    def installs(self):
        log = self.prefix / "installs.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_reviewed_script_and_python_check_share_a_pinned_toolchain_across_retries(self):
        # Exercise the sender, login shell, staged receiver and provider together. The
        # test admission already owns a slot. Stand in for the remote admission only.
        checkout = self.home / "Development" / "queuekeeper"
        (checkout / "bin").mkdir(parents=True)
        (checkout / "bin" / "qk").write_text(
            "import os, sys\n"
            "assert sys.argv[3:6] == ['admit', '--here', '--exclusive']\n"
            "command = sys.argv[sys.argv.index('--') + 1:]\n"
            "os.execv(command[0], command)\n")
        tools = self.home / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        os.environ.update(FAKE_PATH=f"{tools}:/usr/bin:/bin", FAKE_SLOTS=str(self.home / "slots"),
                          QUEUEKEEPER_CHECKOUTS_DIR=str(checkout.parent))
        script = self.project / "prepare demo.sh"
        marker = self.home / "prepared"
        host_isolation.executable(script, '#!/bin/sh\necho reviewed >> "$HOME/prepared"\n')
        declaration = {"schemaVersion": 1, "name": "Example", "toolchains": {"demo": {"tools": {
            "stdlib": {"verify": {"python": "python3", "imports": ["json", "xml.etree"]}},
            "demo": {"provider": "script", "script": script.name, "after": ["stdlib"],
                     "verify": {"path": "~/prepared"}}
        }}}}
        (self.project / "queuekeeper.json").write_text(json.dumps(declaration))
        git(self.project, "init", "-q", "-b", "main")
        commit_all(self.project)
        revision = git(self.project, "rev-parse", "HEAD")
        args = ["--toolchain", "demo", "--rev", revision, "--json"]
        status, output, error = self.qk("--plan", *args)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads(output)["revision"], revision)
        self.assertFalse(marker.exists())
        script.write_text('#!/bin/sh\necho newer >> "$HOME/prepared"\n')
        commit_all(self.project)
        status, output, error = self.qk(*args)
        self.assertEqual(status, 1, output + error)
        self.assertEqual(json.loads(output)["toolchains"]["demo"]["demo"]["action"], "refused")
        self.assertFalse(marker.exists())
        # Once it passes, nothing runs and nothing needs approval.
        for action, approved in (("installed", ["--allow-shared-changes"]), ("already verified", [])):
            status, output, error = self.qk(*args, *approved)
            self.assertEqual(status, 0, output + error)
            report = json.loads(output)
            self.assertEqual(report["revision"], revision)
            self.assertEqual(report["toolchains"]["demo"]["demo"]["action"], action)
            self.assertEqual(marker.read_text(), "reviewed\n")
        self.assertFalse((self.home / ".zprofile").exists())

    def test_a_farm_mac_without_homebrew_is_left_unchanged_and_the_owner_told_to_install_it(self):
        status, output, error = self.qk("numpy")
        self.assertEqual(status, 1)
        self.assertIn("Homebrew is not installed on fake", output)
        self.assertIn("https://brew.sh", output)
        self.assertFalse((self.home / ".zprofile").exists())
        self.assertNotIn("ready", output)

    def test_setup_puts_homebrew_on_the_login_path_installs_and_checks_from_a_new_login_shell(self):
        self.install_homebrew()
        status, output, error = self.qk("numpy", "epubcheck")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.installs(), [" ".join([*remote.formulae(), "numpy", "epubcheck"])])
        profile = (self.home / ".zprofile").read_text()
        self.assertEqual(profile.count(f'eval "$({self.brew} shellenv)"'), 1)
        for line in ["ok      Homebrew at", f"ok      python3 is {self.prefix}/bin/python3", "ok      numpy",
                     "ok      epubcheck", "fake is ready for qk remote"]:
            self.assertIn(line, output)
        self.assertNotIn("numpy: this Mac", output)
        # Again: the PATH line is not written twice, and what is installed stays installed.
        status, output, error = self.qk("numpy", "epubcheck")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((self.home / ".zprofile").read_text(), profile)

    def test_homebrew_after_the_system_on_the_path_is_put_first(self):
        # brew is found, but /usr/bin's python3 comes first.
        self.install_homebrew()
        with patch.dict(os.environ, {"FAKE_PATH": f"/usr/bin:/bin:/usr/sbin:/sbin:{self.prefix}/bin"}):
            status, output, error = self.qk("--check")
            self.assertEqual(status, 1)
            self.assertIn("MISSING Homebrew's python3 first on the login shell's PATH (found /usr/bin/python3)", output)
            status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("setup: put Homebrew first on the login shell's PATH in ~/.zprofile", output)
        self.assertIn(f"ok      python3 is {self.prefix}/bin/python3", output)

    def test_check_installs_nothing_and_names_what_is_missing(self):
        self.install_homebrew()
        status, output, _ = self.qk("--check", "numpy")
        self.assertEqual(status, 1)
        self.assertEqual(self.installs(), [])
        self.assertIn("MISSING Homebrew on the login shell's PATH", output)
        self.assertIn("fake is not ready", output)
        # On the PATH but with nothing installed, every formula is named.
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n')
        status, output, _ = self.qk("--check", "numpy")
        self.assertEqual(status, 1)
        for line in ["MISSING Homebrew's python3 first", "MISSING numpy"]:
            self.assertIn(line, output)

    def test_a_mac_without_a_checkout_installs_with_temporary_admission(self):
        self.install_without_checkout(bootstrap=True)

    def test_a_registered_mac_without_a_checkout_installs_with_temporary_admission(self):
        self.install_without_checkout(bootstrap=False)

    def install_without_checkout(self, *, bootstrap):
        self.setup_version_checks()
        checkouts = self.home / "Development"
        os.environ.update(FAKE_SLOTS=str(self.home / "slots"), FAKE_GATE=str(self.home / "gate"),
                          QUEUEKEEPER_CHECKOUTS_DIR=str(checkouts))
        host_isolation.executable(self.project / "prepare.sh", '#!/bin/sh\necho prepared >> "$HOME/prepared"\n')
        declaration = {"schemaVersion": 1, "name": "Example", "toolchains": {"demo": {"tools": {
            "demo": {"provider": "script", "script": "prepare.sh", "verify": {"path": "~/prepared"}}
        }}}}
        (self.project / "queuekeeper.json").write_text(json.dumps(declaration))
        git(self.project, "init", "-q", "-b", "main")
        commit_all(self.project)
        revision = git(self.project, "rev-parse", "HEAD")
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(output):
            status = toolchain_install.install(self.project, "fake", ["demo"], revision, approved=True, bootstrap=bootstrap)
        self.assertEqual(status, 0, output.getvalue())
        self.assertEqual((self.home / "prepared").read_text(), "prepared\n")
        self.assertFalse((checkouts / "queuekeeper").exists())

    def test_a_partial_report_cannot_qualify_a_new_mac(self):
        absent = lambda: ("platform ", ":", lambda _: ("ok", True))
        answer = "\n".join(["ok      python3 is 3.14 or newer", *(f"ok      {name}" for name in remote.formulae())])
        with patch.object(plugins, "REMOTE_SETUP_CHECKS", [absent]), contextlib.redirect_stdout(StringIO()), \
                contextlib.redirect_stderr(StringIO()) as errors, \
                patch.object(remote, "ssh", return_value=Mock(returncode=0, stdout=answer)):
            self.assertEqual(remote.setup("fake", [], True, missing_only=True), 1)
        self.assertIn("incomplete setup checks", errors.getvalue())

    def older_python(self):
        self.setup_version_checks()
        # The fields Homebrew reported after the python alias moved, on a Mac still using 3.14.5.
        for formula, entry in {
            "python": {"name": "python@3.15", "aliases": ["python", "python3", "python@3"],
                       "installed": [], "linked_keg": None},
            "python@3.14": {"name": "python@3.14", "aliases": [], "installed": [{"version": "3.14.5"}],
                            "linked_keg": "3.14.5"},
        }.items():
            (self.prefix / f"installed-{formula}").write_text(json.dumps({"formulae": [entry]}))
        binary = self.prefix / "Cellar/python@3.14/3.14.5/bin/python3"
        binary.parent.mkdir(parents=True)
        host_isolation.executable(binary, '#!/bin/sh\nexec "$FAKE_PYTHON" "$@"\n')
        link = self.brew.with_name("python3")
        link.unlink()
        link.symlink_to(binary)
        return binary

    def test_setup_keeps_a_supported_homebrew_python_when_the_alias_moves(self):
        self.older_python()
        with contextlib.redirect_stdout(StringIO()) as output:
            plan = remote.setup("fake", [], True, missing_only=True)
            install = remote.setup("fake", [], False, missing_only=True)
        self.assertEqual((plan, install, self.installs()), (0, 0, []), output.getvalue())
        status, report, error = self.qk("--check")
        self.assertEqual(status, 0, report + error)
        self.assertEqual(self.qk("--check", "python")[0], 1, "a requested formula still checks the alias")
        status, report, error = self.qk()
        self.assertEqual(status, 0, report + error)
        self.assertNotIn("python", self.installs()[-1].split())
        self.assertEqual(self.qk("python")[0], 0)
        self.assertIn("python", self.installs()[-1].split())

    def test_a_different_keg_or_an_unsupported_interpreter_does_not_satisfy_setup(self):
        binary = self.older_python()
        self.formula_inventory(self.prefix, **{"python@3.14": ["3.14.4"]})
        self.assertEqual(self.qk("--check")[0], 1)
        self.formula_inventory(self.prefix, **{"python@3.14": ["3.14.5"]})
        host_isolation.executable(binary, "#!/bin/sh\nexit 1\n")
        self.assertEqual(self.qk("--check")[0], 1)

    def test_setup_before_adding_installs_only_missing_formulae_even_with_a_platform_mismatch(self):
        self.setup_version_checks()
        (self.prefix / "installed-uv").unlink()
        mismatch = lambda: ("platform ", 'echo "platform wrong"', lambda line: ("MISSING expected version", False))
        with patch.object(plugins, "REMOTE_SETUP_CHECKS", [mismatch]), contextlib.redirect_stdout(StringIO()) as output:
            for _ in range(2):
                self.assertEqual(remote.setup("fake", [], False, missing_only=True), 1)
        self.assertIn("MISSING expected version", output.getvalue())
        self.assertEqual(self.installs(), ["uv"])
        self.assertEqual(remote.setup("fake", [], True), 0)

    def test_check_reports_named_formula_versions_and_only_warns_when_they_differ(self):
        self.setup_version_checks()
        profile = self.profile.read_text()
        self.formula_inventory(self.local_prefix, **{"mupdf-tools": ["1.28.2"], "poppler": ["26.04.0", "25.12.0"]})
        self.formula_inventory(self.prefix, **{"mupdf-tools": ["1.28.7"], "poppler": ["25.12.0", "26.04.0"]})
        status, output, error = self.qk("mupdf-tools", "poppler", "--check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("mupdf-tools: this Mac 1.28.2, fake 1.28.7", output)
        self.assertIn("poppler: this Mac 25.12.0, 26.04.0, fake 25.12.0, 26.04.0", output)
        self.assertIn("fake is ready for qk remote", output)
        self.assertNotIn("python: this Mac", output)
        self.assertEqual(error, "setup: warning: mupdf-tools versions differ (this Mac 1.28.2, fake 1.28.7)\n")
        self.assertEqual(self.installs(), [])
        self.assertFalse((self.local_prefix / "installs.log").exists())
        self.assertEqual(self.profile.read_text(), profile)

    def test_check_reports_unavailable_versions_and_preserves_remote_readiness(self):
        self.setup_version_checks()
        self.formula_inventory(self.prefix, qpdf=["12.4.0"])
        status, output, error = self.qk("--check", "qpdf")
        self.assertEqual(status, 0, output + error)
        self.assertIn("qpdf: this Mac unavailable, fake 12.4.0", output)
        self.assertNotIn("versions differ", error)

        self.formula_inventory(self.local_prefix, poppler=["26.04.0"])
        status, output, error = self.qk("--check", "poppler")
        self.assertEqual(status, 1, output + error)
        self.assertIn("MISSING poppler", output)
        self.assertIn("poppler: this Mac 26.04.0, fake unavailable", output)
        self.assertNotIn("versions differ", error)

    def test_the_apple_doctor_registers_with_and_without_the_inventory_hook(self):
        callbacks = ("REMOTE_SETUP_CHECKS", "REQUIRED_COMMANDS", "HOST_FIXES", "DOCTOR", "DOCTOR_WITHOUT_REPAIRS")
        with contextlib.ExitStack() as isolated:
            for name in callbacks:
                isolated.enter_context(patch.object(plugins, name, getattr(plugins, name).copy()))
            isolated.enter_context(patch.object(plugins, "HOST_INVENTORY_CHECKS", []))
            isolated.enter_context(patch.object(plugins, "HOST_INVENTORY_READS", []))
            del plugins.HOST_INVENTORY_CHECKS, plugins.HOST_INVENTORY_READS
            apple_doctor.register()
            self.assertIn(apple_doctor.remote_setup_xcode, plugins.REMOTE_SETUP_CHECKS)

            plugins.HOST_INVENTORY_CHECKS = []
            apple_doctor.register()
            apple_doctor.register()
            self.assertEqual(plugins.HOST_INVENTORY_CHECKS, [apple_doctor.compare_toolchains])
            self.assertFalse(hasattr(plugins, "HOST_INVENTORY_READS"))

            # A core that has the read hook has the plugin read the inventory, which that core no longer reports.
            plugins.HOST_INVENTORY_READS = []
            apple_doctor.register()
            apple_doctor.register()
            self.assertEqual(plugins.HOST_INVENTORY_READS, [apple_doctor.read_inventory])

    def test_the_apple_plugin_checks_the_farm_macs_xcode_at_the_selected_developer_directory(self):
        self.install_homebrew()
        developer = self.project / "Xcode Test.app/Contents/Developer"
        developer.mkdir(parents=True)
        version = developer / "remote-version"
        version.write_text("Xcode 99.0\nBuild version 99A2\n")
        xcrun = self.brew.with_name("xcrun")
        xcrun.write_text('#!/bin/sh\n[ "$*" = "xcodebuild -version" ] && cat "$DEVELOPER_DIR/remote-version"\n')
        host_isolation.executable(xcrun)
        # This project has no platform plugin, even though the sender has an Xcode.
        with patch.object(remote, "developer_directory", return_value=str(developer)) as selected, \
                patch.object(apple_host_hooks, "xcode_at", return_value="Xcode 99.0\nBuild version 99A1") as read:
            status, output, error = self.qk()
            self.assertEqual(status, 0, output + error)
            self.assertNotIn("Xcode", output)
            selected.assert_not_called()
            read.assert_not_called()

            # The Apple plugin reads this Mac's version and sends a probe that needs no remote plugin.
            (self.project / "queuekeeper.json").write_text(json.dumps({
                "schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"]}))
            loaded = [name for name in plugins.LOADED if name != "queuekeeper_apple"]
            with patch.object(plugins, "LOADED", loaded):
                status, output, error = self.qk("--check")
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"MISSING Xcode 99.0 Build version 99A1 at {developer}, "
                              "as on this Mac (found Xcode 99.0 Build version 99A2)", output)
                version.write_text("Xcode 99.0\nBuild version 99A1\n")
                status, output, error = self.qk("--check")
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"ok      Xcode 99.0 Build version 99A1 at {developer}", output)

    def sibling_project(self, url="https://github.com/example/kit.git"):
        """A project whose plugins load from ../kit, whose origin is url, and ../tools, which the other Mac has."""
        self.install_homebrew()
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n')
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "kit.plugin", "path": "../kit/src"}, {"module": "tools.plugin", "path": "../tools"}]}))
        kit = self.project.parent / "kit"
        kit.mkdir()
        git(kit, "init", "--quiet", "-b", "main")
        git(kit, "remote", "add", "origin", url)
        (self.home / "Development/tools/.git").mkdir(parents=True)
        # The plugins themselves are not loaded here: only where they load from is read.
        self.patches.append(patch.object(cli, "load_plugins"))
        self.patches[-1].start()
        return kit

    def served(self, kit):
        """Have the other Mac's Git find https://github.com/example/ in a folder that holds kit.git."""
        (kit / "src").mkdir()
        (kit / "src/plugin.py").write_text("")
        commit_all(kit)
        store = self.project.parent / "github"
        store.mkdir()
        git(store, "clone", "--quiet", "--bare", str(kit), "kit.git")
        (self.home / ".gitconfig").write_text(f'[url "file://{store}/"]\n\tinsteadOf = https://github.com/example/\n')
        return git(kit, "rev-parse", "HEAD")

    def leftovers(self):
        return [path.name for path in (self.home / "Development").iterdir() if path.name.startswith(".")]

    def test_setup_clones_a_sibling_folder_the_farm_mac_lacks_and_a_check_only_names_it(self):
        url = "https://github.com/example/kit.git"
        kit = self.sibling_project(url)
        commit = self.served(kit)
        there = self.home / "Development/kit"
        self.qk()  # The formulae are there from now on, so that only the folder is missing.
        shutil.rmtree(there)
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        self.assertIn("ok      checkout tools", output)
        self.assertIn("MISSING checkout kit, which the project loads from there: setup without --check or --plan clones "
                      f"it, or make it there with git clone {url}", output)
        self.assertFalse(there.exists())
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"setup: git clone {url} into {there}", output)
        self.assertIn("ok      checkout kit", output)
        self.assertEqual(git(there, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(there, "config", "remote.origin.url"), url)
        self.assertEqual(list((self.home / "Development/tools").iterdir()), [self.home / "Development/tools/.git"])
        self.assertEqual(self.leftovers(), [])
        # Again: what is there stays as it is.
        (there / "src/plugin.py").write_text("mine")
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("git clone", output)
        self.assertEqual((there / "src/plugin.py").read_text(), "mine")

    def test_a_clone_that_fails_leaves_nothing_and_says_why(self):
        kit = self.sibling_project()
        self.served(kit)
        shutil.rmtree(self.project.parent / "github/kit.git")
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn("does not appear to be a git repository", output)
        self.assertIn("setup: kit was not cloned", output)
        self.assertIn("MISSING checkout kit", output)
        self.assertIn("fake is not ready", output)
        self.assertFalse((self.home / "Development/kit").exists())
        self.assertEqual(self.leftovers(), [])

    def test_an_origin_with_a_credential_or_on_this_mac_is_never_sent(self):
        kit = self.sibling_project()
        for url, why in (("https://someone:hunter2@github.com/example/kit.git", "its origin here holds a credential"),
                         ("https://hunter2@github.com/example/kit.git", "its origin here holds a credential"),
                         (str(self.project.parent / "elsewhere"), "its origin here is a folder of this Mac")):
            with self.subTest(url=url), patch.object(remote.detached, "run", wraps=remote.detached.run) as run:
                git(kit, "remote", "set-url", "origin", url)
                status, output, error = self.qk()
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"setup does not clone it, as {why}", output)
                self.assertNotIn("hunter2", output + error)
                self.assertNotIn("kit", str(run.call_args_list))
                self.assertFalse((self.home / "Development/kit").exists())
        for url in ("git@github.com:example/kit.git", "ssh://git@github.com/example/kit.git"):
            git(kit, "remote", "set-url", "origin", url)
            self.assertEqual(remote.sibling_sources(self.project, ["kit"]), [("kit", remote.sibling_clone(self.project, "kit"), url, None)])

    def test_a_folder_that_holds_only_moved_evidence_is_kept_and_setup_says_how_to_make_it_a_checkout(self):
        url = "https://github.com/example/kit.git"
        self.served(self.sibling_project(url))
        # #461: it is no checkout, and neither a clone nor a clean may touch it.
        (self.home / "Development/kit").mkdir()
        (self.home / "Development/kit/evidence.txt").write_text("keep")
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn("MISSING checkout kit has no .git", output)
        self.assertIn(f"git init -b main; git remote add origin {url}; git fetch origin; git checkout main", output)
        self.assertIn("git remote set-head origin -a", output)
        self.assertIn("`git clone` refuses a folder that is not empty and `git clean -x` would delete", output)
        self.assertEqual([path.name for path in (self.home / "Development/kit").iterdir()], ["evidence.txt"])

    def test_setup_checks_the_configured_checkout_directory(self):
        self.setup_version_checks()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "kit.plugin", "path": "../kit/src"}]}))
        directory = self.home / "shared checkouts"
        (directory / "kit/.git").mkdir(parents=True)
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n'
                                             f'export {offload_host.CHECKOUTS_VARIABLE}={shlex.quote(str(directory))}\n')
        with patch.object(cli, "load_plugins"):
            status, output, error = self.qk("--check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("ok      checkout kit", output)

    def test_names_that_are_not_formulae_are_refused_before_anything_runs(self):
        self.install_homebrew()
        status, _, error = self.qk("numpy; rm -rf ~")
        self.assertEqual(status, 2, error)
        self.assertEqual(self.installs(), [])


# Two Macs on one file system, for qk doctor: FAKE_MAC names the Mac a command runs on. An Xcode is
# a directory whose version.MAC and runtimes.MAC.json say what that Mac has at its path, and
# FAKE_XCODES/default.MAC is that Mac's `xcode-select -p`.
FAKE_XCODE_SELECT = """#!/bin/sh
[ "$1" = -p ] && exec cat "$FAKE_XCODES/default.$FAKE_MAC"
exit 1
"""


FAKE_XCRUN = """#!/bin/sh
developer=${DEVELOPER_DIR:-$(xcode-select -p)}
case "$1" in
    xcodebuild) exec cat "$developer/version.$FAKE_MAC" ;;
    simctl) exec cat "$developer/runtimes.$FAKE_MAC.json" ;;
esac
exit 1
"""


# Another Mac is another Mac.
DOCTOR_SSH = FAKE_SSH.replace('HOME="$FAKE_HOME"', 'FAKE_MAC=there HOME="$FAKE_HOME"')


RELEASE = "Xcode 27.1\nBuild version 27A9275"


BETA = "Xcode 27.2\nBuild version 27B5028f"


RUNTIMES = [("iOS 27.1", "24B5070a"), ("macOS 27.1", "26B5091g")]


# offload_host.py itself, which FarmMacDoctorTests replaces as the text that ssh sends the fake other Mac.
OFFLOAD_HOST = Path(offload_host.__file__)


def stretched_host(path, clock="", limit=None):
    """Write offload_host.py to path, and return path's name, with its clocks, time.monotonic and subprocess's own,
    made waiting.stretched_clock's: then every limit that only catches a hang in what the fake other Mac runs of it
    for `qk doctor`, its commands' 60 s, ps and lsof among them, and the toolkit update's deadline and fetch,
    lengthens while the load during it lasts. The real file's limits are another Mac's own, for work on a Mac the
    gate does not load; the fake does that work here, and it gets the text, so nothing patched in this process
    reaches it. Those limits stretched once, as the test began, kept the factor of a moment before the load rose
    (#306 to #309). The clock is set on the file's first line, ahead of its docstring, so that its functions' default
    clocks are that one too and a traceback from it still names the file's own lines.

    clock, the text of stretched_clock's further arguments, such as a factor in place of stretch_reading's, and limit,
    which replaces the fake Mac's commands' 60 s, are for a test of that clock; a 60 s no longer found fails it."""
    source = OFFLOAD_HOST.read_text()
    if limit is not None:
        source, count = re.subn(r"timeout=60\b", f"timeout={limit}", source)
        if not count: raise AssertionError("offload_host.py no longer holds timeout=60")
    package = str(Path(waiting.__file__).parents[1])
    clock = f"_waiting.stretched_clock(time.monotonic{f', {clock}' if clock else ''})"
    path.write_text(f"import sys; sys.path.insert(0, {package!r}); from queuekeeper import waiting as _waiting; "
                    f"sys.path.remove({package!r}); import subprocess, time; time.monotonic = subprocess._time = {clock}; "
                    + source)
    return str(path)


class FarmMacDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        home = base / "second-mac-home"
        home.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", DOCTOR_SSH), ("login-shell", FAKE_SHELL), ("xcode-select", FAKE_XCODE_SELECT),
                           ("xcrun", FAKE_XCRUN)]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        (tools / "python3").symlink_to(sys.executable)
        self.xcodes = base / "xcodes"
        self.xcodes.mkdir()
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                   "integration": "direct-main",
                                                                   "plugins": ["queuekeeper_apple"]}))
        self.home = home
        (base / "second-mac-tmp").mkdir()
        # Each Mac's device record; another Mac's defers physical devices to this Mac, as a run makes it.
        records = durable_scratch()
        self.addCleanup(records.cleanup)
        self.record_here = devices.Record(Path(records.name) / "here" / "device-handoff.json")
        self.record_there = devices.Record(Path(records.name) / "there" / "device-handoff.json")
        self.record_there.defer(offload_host.mac_name())
        self.environment = patch.dict(os.environ, {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_HOME": str(home),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_XCODES": str(self.xcodes), "FAKE_MAC": "here",
            "FAKE_SLOTS": str(base / "second-mac-slots"),
            "FAKE_GATE": str(base / "second-mac-gate"), "FAKE_TMPDIR": str(base / "second-mac-tmp"),
            devices.OVERRIDE: str(self.record_here.path), "FAKE_DEVICE_RECORD": str(self.record_there.path)})
        self.environment.start()
        farm_fixture.use(self, "fake")
        os.environ.pop("DEVELOPER_DIR", None)
        # The Macs select the same Xcode 27.1, with the same runtimes.
        self.release = self.xcode("Xcode.app", here=(RELEASE, RUNTIMES), there=(RELEASE, RUNTIMES))
        self.select(here=self.release, there=self.release)
        # The fake other Mac is no address; ConnectionTests measure real ones.
        self.reached = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                        "addresses": [{"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}]}
        self.connection = patch.object(remote, "connection", side_effect=lambda host: self.reached)
        self.connection.start()
        # Another Mac's work runs on this Mac here, in the gate beside other lanes, where fixed limits ran out on
        # 2026-11-07 (#251, #265), so they stretch with load as the tests' other bounds do. Every limit doctor sets in
        # this process is a subprocess.run's timeout, among them a literal 60 and ask's default, which no patch of
        # SURVEY_TIMEOUT reaches; REACH_TIMEOUT is none, since connection is faked and the fake ssh skips ConnectTimeout.
        # They are measured on subprocess's clock, which runs slower by the load read as they wait: stretched once as
        # they began, at a load of 15 to 25 on 18 cores, they ran out when it read 547 a minute later (#306 to #309).
        for stretching in [patch.object(subprocess, "_time", waiting.stretched_clock()),
                           patch.object(offload_host, "__file__", stretched_host(base / "offload_host.py"))]:
            stretching.start()
            self.addCleanup(stretching.stop)

    def tearDown(self):
        self.connection.stop()
        self.environment.stop()
        self.temp.cleanup()

    def xcode(self, name, **macs):
        """An Xcode at name, with the version and runtimes each Mac named has at that path."""
        developer = Path(self.temp.name).resolve() / name / "Contents/Developer"
        developer.mkdir(parents=True, exist_ok=True)
        for mac, (version, runtimes) in macs.items():
            (developer / f"version.{mac}").write_text(version + "\n")
            (developer / f"runtimes.{mac}.json").write_text(json.dumps({"runtimes": [
                {"name": runtime, "buildversion": build, "isAvailable": True} for runtime, build in runtimes]}))
        return developer

    def select(self, **macs):
        for mac, developer in macs.items():
            (self.xcodes / f"default.{mac}").write_text(f"{developer}\n")

    def doctor(self):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()):
            status = cli.main(["--project", str(self.project), "doctor"])
        report = json.loads(output.getvalue())
        self.assertEqual(report["project"], "Example")
        # Its section was buildHost until historical issue 58, and no script reads the report.
        self.assertNotIn("buildHost", report)
        # One comparison for each of the farm's Macs: these tests have one, or none.
        self.assertEqual(len(report["farm"]), 1)
        return status, report["farm"][0]

    def test_doctors_update_of_the_farm_macs_toolkit_checkout_reaches_it_and_fetches(self):
        _origin, seed, checkout = toolkit_clone(Path(self.temp.name) / "kit-origin", self.home)
        start, tip = git(checkout, "rev-parse", "HEAD"), land(seed)
        found, missing = remote.update_there("fake")
        self.assertEqual((found["state"], found["head"], found["to"], found["fetched"]), ("updated", start, tip, True),
                         found)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), tip)
        self.assertIsNone(missing)
        # On the same connection, which folder a plugin loads from it has no checkout of (#117).
        (self.home / "Development/kit").mkdir(parents=True)
        found, missing = remote.update_there("fake", ["kit", "absent"])
        self.assertEqual((found["state"], missing), ("current", ["absent"]), found)
        self.assertEqual(found["bareSiblings"], ["kit"])  # a folder with no .git is no checkout (#461)
        self.assertFalse((self.home / "Development/absent").exists())
        # Another Mac that cannot be reached is unchecked, and nothing is searched for or changed.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}), patch.object(remote, "rediscover", return_value=None):
            found, missing = remote.update_there("fake", ["absent"])
        self.assertEqual((found["state"], missing), ("unchecked", None), found)
        self.assertIn("Could not resolve hostname", found["reason"])

    def test_matching_macs_pass(self):
        status, found = self.doctor()
        self.assertEqual((status, found["errors"], found["unchecked"], found["leftovers"]), (0, [], [], []), found)
        self.assertEqual(found["host"], "fake")
        for side in ["local", "remote"]:
            self.assertEqual(found[side]["defaultDeveloperDir"], str(self.release))
            self.assertEqual(found[side]["xcode"], RELEASE)
            self.assertEqual(found[side]["runtimes"], ["iOS 27.1 (24B5070a)", "macOS 27.1 (26B5091g)"])

    def test_a_differing_default_or_selected_xcode_or_runtime_is_an_error(self):
        with self.subTest("default"):
            # As on 2026-10-26: the build host has this Mac's Xcode, but selects a beta by default.
            beta = self.xcode("Xcode-beta.app", there=(BETA, RUNTIMES))
            self.select(there=beta)
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"`xcode-select -p` is {self.release} (Xcode 27.1, Build version 27A9275) on this Mac and "
                          f"{beta} (Xcode 27.2, Build version 27B5028f) on fake", found["errors"][0])
            self.assertIn("sudo xcode-select -s", found["errors"][0])
            self.select(there=self.release)
        with self.subTest("selected"):
            # The Xcode a run there uses differs: one error says so, not a second for the default.
            self.xcode("Xcode.app", there=(BETA, RUNTIMES))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"the Xcode at this Mac's developer directory, {self.release}, is Xcode 27.1, Build version "
                          "27A9275 on this Mac and Xcode 27.2, Build version 27B5028f on fake", found["errors"][0])
            self.assertIn("qk remote refuses", found["errors"][0])
            self.xcode("Xcode.app", there=(RELEASE, RUNTIMES))
        with self.subTest("runtimes"):
            self.xcode("Xcode.app", here=(RELEASE, [*RUNTIMES, ("iOS 27.2", "24C5028f")]))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn("only this Mac has iOS 27.2 (24C5028f)", found["errors"][0])
            self.assertRegex(found["errors"][0], "to fix it, run `.*remote setup --runtimes`, which downloads each "
                             "missing runtime from Apple, several GB each")
            self.assertNotIn("runtimesDiffer", found)

    def test_a_legacy_remote_inventory_can_report_xcode_without_runtimes(self):
        legacy = {"xcode": RELEASE, "defaultDeveloperDir": str(self.release), "defaultXcode": RELEASE,
                  "deviceRecord": {"deferredTo": offload_host.mac_name(), "physical": []},
                  "hostHealth": {}}
        # The Apple host program, which another Mac is sent whole, lists the default Xcode but no runtimes there.
        inventory = {"defaultDeveloperDir": str(self.release), "defaultXcode": RELEASE, "runtimes": None}
        legacy = {key: value for key, value in legacy.items() if key not in inventory}
        with patch.object(remote, "survey", return_value=legacy), \
                patch.object(remote, "ask", return_value=inventory):
            status, found = self.doctor()
        self.assertEqual((status, found["errors"]), (0, []), found)
        self.assertIn("the simulator runtimes, which simctl did not list on fake", found["unchecked"])

    def test_device_records_that_do_not_keep_physical_devices_here_alone_are_errors(self):
        devices.platforms.discover()
        name = offload_host.mac_name()
        self.assertEqual(self.doctor()[1]["remote"]["deviceRecord"]["deferredTo"], name)
        release_by = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        with self.subTest("not yet deferred"):
            self.record_there.defer(None)
            status, found = self.doctor()
            self.assertEqual((status, found["errors"]), (0, []), found)
            self.assertEqual(found["unchecked"], ["whether fake's device record refuses physical devices: it defers "
                                                  "them to no Mac until the next qk remote run there"])
        with self.subTest("held there"):
            self.record_there.reserve("iPhone", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device=PHONE)
            self.record_there.reserve("AndroidPhone", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device=ANDROID_PHONE)
            self.record_there.reserve("Pool 1", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device="avd:Pool_1")
            # The farm still recognizes an Apple entry written before the record marked physical devices.
            record = self.record_there.load()
            del record["devices"]["iPhone"][offload_host.PHYSICAL_DEVICE]
            self.record_there.path.write_text(json.dumps(record))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(found["remote"]["deviceRecord"]["physical"], ["AndroidPhone", "iPhone"])
            self.assertIn("fake's device record holds the physical device of AndroidPhone, iPhone", found["errors"][0])
            self.record_there.release("iPhone", owner="there", revision=1, outcome="o", restoration="r")
            self.record_there.release("AndroidPhone", owner="there", revision=1, outcome="o", restoration="r")
        with self.subTest("physical device stays marked without its plugin"):
            # Reserved by a project that has the plugin: one without it cannot reserve (vocaro/queuekeeper#664).
            self.record_there.reserve("AndroidPhone", owner="there", revision=2, purpose="p", release_by=release_by)
            with patch.object(devices.platforms, "PLATFORMS", []):
                with self.assertRaisesRegex(devices.Refused, "AndroidPhone holds a physical device"):
                    self.record_there.defer(name)
                entry = self.record_there.release("AndroidPhone", owner="there", revision=3, outcome="o",
                                                  restoration="r")
                self.assertIs(entry[offload_host.PHYSICAL_DEVICE], True)
                self.record_there.defer(name)
                with self.assertRaisesRegex(devices.Refused, "reserved in .+'s device record"):
                    self.record_there.reserve("AndroidPhone", owner="there", revision=4, purpose="p",
                                              release_by=release_by)
                self.record_there.defer(None)
        with self.subTest("deferred elsewhere"):
            self.record_there.defer("another-mac")
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"defers physical devices to another-mac, not this Mac ({name})", found["errors"][0])
            self.assertIn(f"`devices defer {name} --replace` there", found["errors"][0])
            self.record_there.defer(name, replace=True)
        with self.subTest("this Mac deferring"):
            self.record_here.defer("another-mac")
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn("this Mac's device record defers physical devices to another-mac", found["errors"][0])
            self.record_here.defer(None)
        self.assertEqual(self.doctor()[0], 0)

    def test_a_process_left_in_a_checkout_is_listed_and_is_no_error(self):
        checkout = self.home / remote.ROOT / "checkouts/Example/0/Example"
        checkout.mkdir(parents=True)
        left = subprocess.Popen(["sleep", "60"], cwd=checkout)
        # The owner's own process elsewhere is not the toolkit's.
        other = subprocess.Popen(["sleep", "61"], cwd=self.home)
        try:
            status, found = self.doctor()
            start = " ".join(resources.process_start(left.pid).split())
        finally:
            for process in [left, other]:
                process.kill()
                process.wait()
        self.assertEqual((status, found["errors"], found["unchecked"]), (0, [], []), found)
        self.assertEqual([(row["pid"], row["start"], row["command"], row["place"], row["path"])
                          for row in found["leftovers"]], [(left.pid, start, "sleep 60", "checkout", str(checkout.resolve()))])

    def test_an_unreachable_or_unconfigured_farm_mac_is_named_with_what_was_not_checked(self):
        # As when this Mac is away from another Mac's network: work then runs here, so it is no error.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, found = self.doctor()
        self.assertEqual((status, found["errors"]), (0, []), found)
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn("fake, which cannot be reached, so work runs on this Mac until it can: fake cannot be reached: "
                      "ssh: Could not resolve hostname fake", found["unchecked"][0])
        # This Mac's side is still reported.
        self.assertEqual(found["local"]["xcode"], RELEASE)
        # Another Mac that answers but refuses the login is misconfigured, and an error.
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, found = self.doctor()
        self.assertEqual(status, 1)
        self.assertEqual(len(found["errors"]), 1, found)
        self.assertIn("ssh reached fake but could not log in: someone@fake: Permission denied", found["errors"][0])
        self.assertIn("fake's default Xcode, its Xcode at this Mac's developer directory and its simulator runtimes",
                      found["unchecked"][0])
        with farm_fixture.only():
            status, found = self.doctor()
        self.assertEqual((status, found["host"], found["errors"]), (0, None, []), found)
        self.assertIn("the farm has no Mac that takes work now", found["unchecked"][0])

    def test_first_addresses_that_keep_each_connection_waiting_are_an_error(self):
        # As until 2026-10-27: the .local name resolved first to a link-local IPv6 address that never
        # answered, so each connection waited 10 s before trying IPv4.
        dead = {"address": "fe80::1%en0", "seconds": 10.001, "outcome": "no answer in 10 s"}
        used = {"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}
        later = {"address": "2001:db8::7", "outcome": "not tried: ssh connects to the one before it"}
        self.reached["addresses"] = [dead, used, later]
        status, found = self.doctor()
        self.assertEqual(status, 1)
        self.assertEqual(found["connection"], self.reached)
        self.assertEqual(len(found["errors"]), 1, found)
        for text in ["ssh tries 1 address of fake.local that does not answer before 192.0.2.7, which answered in 0.00 s: "
                     "fe80::1%en0, no answer in 10 s (10.0 s)", "up to ConnectTimeout's 10 s for it",
                     "add `AddressFamily inet` under `Host fake` in ~/.ssh/config, so ssh tries only IPv4"]:
            self.assertIn(text, found["errors"][0])
        # The rest of the comparison still runs, and passes.
        self.assertEqual((found["unchecked"], found["leftovers"]), ([], []), found)
        with self.subTest("the same family"):
            self.reached["addresses"] = [{**dead, "address": "192.0.2.9"}, used]
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertIn("ssh tries 1 address of fake.local that does not answer before 192.0.2.7", found["errors"][0])
            self.assertIn("make those addresses answer, or name in `Host fake`", found["errors"][0])
            self.assertNotIn("AddressFamily", found["errors"][0])
        with self.subTest("refused at once"):
            # ssh moves on from a refusal at once, so it costs nothing.
            self.reached["addresses"] = [{**dead, "seconds": 0.001, "outcome": "Connection refused"}, used]
            self.assertEqual(self.doctor()[0], 0)
        with self.subTest("the first answers"):
            self.reached["addresses"] = [used, later]
            self.assertEqual(self.doctor()[0], 0)
        with self.subTest("none answers"):
            # The comparison that connects says what is wrong; this adds nothing.
            self.reached["addresses"] = [dead, {**dead, "address": "192.0.2.7"}]
            status, found = self.doctor()
            self.assertEqual((status, found["errors"]), (0, []), found)
        with self.subTest("through a proxy"):
            self.reached = {"hostname": "fake", "port": 22, "addressFamily": "any",
                            "unchecked": "how ssh connects to fake, which it reaches through jump"}
            status, found = self.doctor()
            self.assertEqual((status, found["errors"], found["unchecked"]),
                             (0, [], ["how ssh connects to fake, which it reaches through jump"]), found)

    def test_the_limits_doctor_runs_under_here_stretch_with_load_and_still_end(self):
        # A ps that outlasted the fake other Mac's limit gave the failures of #265: no census, so no leftovers.
        temp = Path(self.temp.name)
        ps = temp / "bin/ps"
        ps.write_text('#!/bin/sh\nsleep 1\nexec /bin/ps "$@"\n')
        host_isolation.executable(ps)
        self.assertEqual(Path(offload_host.__file__).parent, temp)
        # #306 to #309: each limit was set at a factor of 1 and the load rose while it ran. A stretch read once at
        # the start, 1, and at every later look, 1000, as such a load gives, lets a limit shorter than the work last.
        rising = lambda: itertools.chain([1], itertools.repeat(1000)).__next__
        with patch.object(subprocess, "_time", waiting.stretched_clock(factor=rising(), every=0)):
            self.assertEqual(subprocess.run(["sleep", "1"], timeout=0.2).returncode, 0)
        # The stretch is finite and only load makes it: a limit on an idle host stays as it is, and it still ends.
        with patch.object(subprocess, "_time", waiting.stretched_clock(factor=lambda: 1, every=0)), \
                self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run(["sleep", "1"], timeout=0.2)
        # What the fake runs is the file on that clock, line for line: a limit shorter than ps loses the census at a
        # factor of 1, and the same limit keeps it when the load rises as ps runs.
        sent = Path(stretched_host(temp / "sent.py")).read_text().splitlines()
        original = OFFLOAD_HOST.read_text().splitlines()
        self.assertEqual((sent[0].endswith(original[0]), sent[1:]), (True, original[1:]))
        self.assertIn("time.monotonic = subprocess._time = _waiting.stretched_clock(time.monotonic); ", sent[0])
        with patch.object(offload_host, "__file__", stretched_host(temp / "idle.py", "lambda: 1, every=0", limit=0.2)):
            self.assertEqual(remote.leftover_census("fake"), (None, "ps listed no processes"))
        risen = "__import__('itertools').chain([1], __import__('itertools').repeat(1000)).__next__, every=0"
        with patch.object(offload_host, "__file__", stretched_host(temp / "risen.py", risen, limit=0.2)):
            census, missing = remote.leftover_census("fake")
        self.assertIsNone(missing)
        self.assertIsInstance(census["leftovers"], list)


# `ssh -G` for ConnectionTests: the settings FAKE_SETTINGS names, one per line.
SETTINGS_SSH = """#!/bin/sh
[ "$1" = -G ] || exit 255
printf '%b' "$FAKE_SETTINGS"
"""


class ConnectionTests(unittest.TestCase):
    """remote.connection over real sockets on this Mac: a port that listens and one that refuses, with
    getaddrinfo answering for another Mac's name."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        tools = Path(self.temp.name) / "bin"
        tools.mkdir()
        (tools / "ssh").write_text(SETTINGS_SSH)
        host_isolation.executable(tools / "ssh")
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed.bind(("127.0.0.1", 0))
        self.closed = closed.getsockname()[1]
        closed.close()
        self.environment = patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                                                   "FAKE_SETTINGS": f"hostname fake.local\\nport {self.port}\\n"})
        self.environment.start()
        self.asked = []

    def tearDown(self):
        self.environment.stop()
        self.listener.close()
        self.temp.cleanup()

    def resolving(self, *ports):
        """getaddrinfo for fake.local: 127.0.0.1 at each of ports, in order."""
        def resolve(name, port, family=0, kind=0, *rest):
            self.asked.append((name, port, family, kind))
            if name != "fake.local": raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", each)) for each in ports]
        return patch.object(remote.socket, "getaddrinfo", side_effect=resolve)

    def test_addresses_are_connected_to_in_order_until_one_answers_as_ssh_does(self):
        with self.resolving(self.closed, self.port, self.port):
            found = remote.connection("worker")
        self.assertEqual(self.asked, [("fake.local", self.port, socket.AF_UNSPEC, socket.SOCK_STREAM)])
        self.assertEqual((found["hostname"], found["port"], found["addressFamily"]), ("fake.local", self.port, "any"))
        outcomes = [(entry["address"], entry["outcome"]) for entry in found["addresses"]]
        self.assertEqual(outcomes, [("127.0.0.1", "Connection refused"), ("127.0.0.1", "connected"),
                                    ("127.0.0.1", "not tried: ssh connects to the one before it")])
        self.assertNotIn("seconds", found["addresses"][2])
        # A refusal costs ssh nothing, so it is no error.
        self.assertIsNone(remote.slow_connection("worker", found))

    def test_an_address_that_does_not_answer_keeps_ssh_waiting_for_its_connect_timeout(self):
        real = remote.reach
        def reach(address, family, timeout):
            # The first address takes no connection and sends no refusal, as a link-local address
            # that nothing on the network carries does.
            if address[1] == self.closed: return timeout, f"no answer in {timeout} s"
            return real(address, family, timeout)
        with self.resolving(self.closed, self.port), patch.object(remote, "reach", side_effect=reach):
            found = remote.connection("worker")
        self.assertEqual([entry["outcome"] for entry in found["addresses"]], ["no answer in 10 s", "connected"])
        self.assertIn("ssh tries 1 address of fake.local that does not answer before 127.0.0.1",
                      remote.slow_connection("worker", found))

    def test_reach_times_a_connection_and_names_a_refusal_or_silence(self):
        seconds, failure = remote.reach(("127.0.0.1", self.port), socket.AF_INET, stretched(5))
        self.assertIsNone(failure)
        self.assertLess(seconds, stretched(5))
        self.assertEqual(remote.reach(("127.0.0.1", self.closed), socket.AF_INET, 5)[1], "Connection refused")
        with patch.object(socket.socket, "connect", side_effect=socket.timeout("timed out")):
            self.assertEqual(remote.reach(("127.0.0.1", self.port), socket.AF_INET, 3)[1], "no answer in 3 s")

    def test_ssh_settings_choose_the_family_and_a_proxy_or_unresolved_name_is_reported(self):
        with self.subTest("AddressFamily inet"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": f"hostname fake.local\\nport {self.port}\\naddressfamily inet\\n"}), \
                    self.resolving(self.port):
                found = remote.connection("worker")
            self.assertEqual(self.asked[-1][2], socket.AF_INET)
            self.assertEqual(found["addresses"][0]["outcome"], "connected")
        with self.subTest("a proxy"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": "hostname fake.local\\nproxyjump gateway\\n"}), \
                    self.resolving(self.port):
                asked = len(self.asked)
                found = remote.connection("worker")
            self.assertEqual(found["unchecked"], "how ssh connects to worker, which it reaches through gateway")
            self.assertNotIn("addresses", found)
            self.assertEqual(len(self.asked), asked)
        with self.subTest("unresolved"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": "hostname gone.local\\n"}), self.resolving(self.port):
                found = remote.connection("worker")
            self.assertEqual((found["hostname"], found["port"]), ("gone.local", 22))
            self.assertIn("nodename nor servname provided", found["unresolved"])
            self.assertIsNone(remote.slow_connection("worker", found))
        with self.subTest("no settings"):
            # ssh that says nothing leaves the host's own name.
            with patch.dict(os.environ, {"FAKE_SETTINGS": ""}), self.resolving(self.port):
                found = remote.connection("fake.local")
            self.assertEqual((found["hostname"], found["port"], found["addressFamily"]), ("fake.local", 22, "any"))

    def test_an_unresolved_local_name_is_named_as_multicast_dns(self):
        local = remote.unreachable("worker", "ssh: Could not resolve hostname mac.local: nodename nor servname "
                                                 "provided, or not known")
        self.assertIn("worker cannot be reached: ssh: Could not resolve hostname mac.local", local.problem)
        self.assertIn("mac.local is a multicast DNS name, which resolves only while the Macs are awake on one network",
                      local.fix)
        self.assertIn("`dscacheutil -q host -a name mac.local`", local.fix)
        self.assertIn("until `ssh worker true` succeeds without a prompt", local.fix)
        for detail in ["ssh: Could not resolve hostname mac.example.com: nodename nor servname provided, or not known",
                       "ssh: connect to host mac.local port 22: Operation timed out", None]:
            with self.subTest(detail):
                other = remote.unreachable("worker", detail)
                self.assertNotIn("multicast", other.fix)
                self.assertIn("wake worker and connect it to the network", other.fix)

    def test_a_timeout_says_whether_the_address_answered_and_whether_this_mac_slept_meanwhile(self):
        # ssh's lines for each phase, as OpenSSH 10.3p1 said them against a listener on 127.0.0.1.
        silent = "Connection to 192.0.2.7 port 22 timed out"
        made = "ssh's TCP connection was made, so the address answered, and then"
        cases = [
            ("no answer", "ssh: connect to host 192.0.2.7 port 22: Operation timed out", 1000.0, 1000.0,
             ["nothing answered ssh's TCP connection in ConnectTimeout's 10 s"], ["wake worker and connect it"],
             made),
            ("no banner", f"{remote.NO_BANNER}\n{silent}", 1000.0, 1000.0,
             [f"{silent}; {made} no SSH banner came in ConnectTimeout's 10 s"],
             ["see whether worker is overloaded or its sshd is stuck"], "wake worker"),
            ("silent", silent, 1000.0, 1000.0 + remote.SLEEP_NOTED - 0.5, [f"{made} the SSH exchange timed out"],
             ["see whether worker is overloaded", "until `ssh worker true` succeeds"], "slept"),
            ("slept", silent, 1000.0, 1210.0,
             [f"{made} the SSH exchange timed out; this Mac slept for 210 s while ssh waited, and a Mac asleep "
              "answers nothing, so the timeout says nothing of worker"],
             ["keep this Mac awake while queuekeeper connects to worker", "`ssh worker true` shows whether"],
             "wake worker"),
            ("slept resolving", "ssh: Could not resolve hostname mac.local: nodename nor servname provided, or not "
             "known", 1000.0, 1300.0, ["this Mac slept for 300 s while ssh waited"], ["keep this Mac awake"],
             "multicast"),
            ("unread", silent, None, 1210.0, [f"{made} the SSH exchange timed out"], ["see whether"], "slept"),
            ("unreadable", silent, 1000.0, None, [f"{made} the SSH exchange timed out"], ["see whether"], "slept"),
        ]
        for name, detail, before, after, problem, fix, absent in cases:
            with self.subTest(name), patch.object(remote, "asleep", return_value=after) as clock:
                found = remote.unreachable("worker", detail, before)
            self.assertTrue(found.problem.startswith("worker cannot be reached: "), found.problem)
            for text in problem: self.assertIn(text, found.problem)
            for text in fix: self.assertIn(text, found.fix)
            self.assertNotIn(absent, found.problem + found.fix)
            # Without a reading from when ssh started, there is nothing to compare.
            if before is None: clock.assert_not_called()


# Starts as a fake ps listing prints them: the day of the month is padded, which a guard's record
# and a slot lock's are not.
EARLY, LATER, PADDED = "Mon Oct 26 03:12:45 2026", "Tue Oct 27 10:40:01 2026", "Wed Oct  7 09:05:03 2026"


# When a run admitted at LATER booted its simulator, and when its test run's xcodebuild started DTServiceHub.
BOOTED, TESTING = "Tue Oct 27 10:40:03 2026", "Tue Oct 27 10:43:12 2026"


DTSERVICEHUB = "/Applications/Xcode.app/Contents/SharedFrameworks/DVTInstrumentsFoundation.framework/Resources/DTServiceHub"


DEVICE = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"


class LeftoverCensusTests(unittest.TestCase):
    """offload_host.leftovers over fake ps and lsof listings of another Mac whose home is a temporary
    directory, with its own admission guard and log."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.home = base / "home"
        self.checkout = self.home / remote.ROOT / "checkouts/Example/0/Example"
        self.checkout.mkdir(parents=True)
        self.slots = base / "slots"
        self.slots.mkdir()
        # As another Mac's TMPDIR names it; lsof names the same directory under /private.
        self.temporary = "/var/folders/zz/fake/T/"
        self.record = base / "device-handoff.json"
        self.environment = patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": self.temporary,
                                                   "HEAVY_SLOT_DIR": str(self.slots), "QUEUEKEEPER_GATE_LOCK_FILE": str(base / "gate"),
                                                   "QUEUEKEEPER_DEVICE_RECORD": str(self.record)})
        self.environment.start()
        self.guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        self.log = self.slots / "admissions.jsonl"
        self.uid = os.getuid()
        self.table, self.directories, self.writes = {}, {}, {}

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def process(self, pid, parent, args, cwd=None, start=EARLY, uid=None, written=0):
        self.table[pid] = (parent, self.uid if uid is None else uid, start, args)
        if cwd is None: self.directories.pop(pid, None)
        else: self.directories[pid] = cwd
        self.writes[pid] = written

    def listed(self, command):
        if command[0] == "ps":
            return "".join(f"{pid:>6} {parent:>6} {uid:>5} {start} {args}\n"
                           for pid, (parent, uid, start, args) in self.table.items())
        if command[0] == "lsof":
            # lsof lists the census's own process too.
            return "".join(f"p{pid}\nfcwd\nn{cwd}\n" for pid, cwd in [(os.getpid(), self.home), *self.directories.items()])
        return None

    def census(self):
        found = offload_host.leftovers(remote.ROOT, listed=self.listed, written=self.writes.get)
        self.assertEqual(found["unchecked"], [])
        return {row["pid"]: row for row in found["leftovers"]}

    def owner(self, pid, start):
        self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: {
            "pid": pid, "start": start, "label": "swift build", "exclusive": False, "model": False}}}))

    def admission(self, pid, start, *events):
        """The admission log's lines for pid's admission, each event that many seconds after start."""
        lines = [{"time": datetime.fromtimestamp(offload_host.started(start) + after, timezone.utc).isoformat(timespec="seconds"),
                  "event": event, "identity": "c" * 32, "pid": pid, "kind": "heavy", "label": "Example ios-tests",
                  **({"slots": [0], "waited": 0.01} if event == "admitted" else
                     {"outcome": "released", "slots": [0], "held": 400.0})} for event, after in events]
        self.log.write_text("".join(json.dumps(line) + "\n" for line in lines))

    def reserve(self, udid, **entry):
        """A device record whose pool member udid is reserved, as simulators/pool.py reserves it."""
        self.record.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {"Example iPhone 17 Pro 1": {
            "revision": 1, "device": udid, "ownerChatID": "simulator-tests-1", "state": "reserved", "activeRun": False,
            "purpose": "qk apple simulator-tests Example", **entry}}}))

    def ios_tests(self):
        """An ios-tests lane's run in the checkout, admitted at LATER, as another Mac runs one: qk
        apple simulator-tests names its devices by their kind, and CoreSimulator starts the reserved member's
        launchd_sim under launchd, with the simulator's processes below it."""
        self.process(5000, 900, f"/usr/bin/python3 {self.checkout.parent}/example-project/bin/qk --project "
                     f"{self.checkout} run ios-tests", cwd=str(self.checkout), start=LATER)
        self.process(5010, 5000, "/usr/bin/python3 scripts/qk apple simulator-tests --scheme Example --runtime "
                     "com.apple.CoreSimulator.SimRuntime.iOS-27-0 --device iPhone-17-Pro", cwd=str(self.checkout), start=LATER)
        devices = self.home / offload_host.DEVICES
        self.process(7000, 1, f"launchd_sim {devices}/{DEVICE}/data/var/run/launchd_bootstrap.plist", start=BOOTED)
        self.process(7001, 7000, "/Library/Developer/CoreSimulator/Volumes/iOS_24B5070a/Library/Developer/"
                     "CoreSimulator/Profiles/Runtimes/iOS 27.0.simruntime/Contents/Resources/RuntimeRoot/System/Library/"
                     "CoreServices/SpringBoard.app/SpringBoard", start=BOOTED)
        self.process(7002, 7000, f"{devices}/{DEVICE}/data/Containers/Bundle/Application/X/Example.app/Example",
                     start=BOOTED, written=1 << 20)
        # The test runner in the simulator names the bundle the run built in its checkout.
        self.process(7003, 7000, f"xctest {self.checkout}/.build/ios-validation/Build/Products/Debug-iphonesimulator/"
                     "ExampleTests.xctest", start=BOOTED)
        self.admission(5000, LATER, ("admitted", 1))

    def test_an_orphan_is_listed_with_its_start_command_and_writes_unless_a_live_run_holds_it(self):
        self.process(4242, 1, "python3 -m unittest discover -s tests", cwd=str(self.checkout), written=1_700_000_000_000)
        self.process(4250, 4242, "/usr/bin/python3 writer.py", cwd="/private/tmp", written=3 << 30)
        # Named by its command line alone, as a compiler names its sources.
        self.process(4300, 1, f"/usr/bin/swift-frontend -frontend -c {self.checkout}/Sources/A.swift -o A.o")
        rows = self.census()
        self.assertEqual(list(rows), [4242, 4300])
        row = rows[4242]
        self.assertEqual((row["parent"], row["start"], row["command"], row["place"], row["path"], row["written"]),
                         (1, EARLY, "python3 -m unittest discover -s tests", "checkout", str(self.checkout),
                          1_700_000_000_000))
        self.assertEqual(row["descendants"], [{"pid": 4250, "command": "/usr/bin/python3 writer.py", "written": 3 << 30}])
        self.assertEqual((rows[4300]["path"], rows[4300]["cwd"]), (f"{self.checkout}/Sources/A.swift", None))
        # Negative control: under a live run of offload_host.py, which its checkout's slot lock records.
        self.process(900, 1, "python3 -c SOURCE PLAN", cwd=str(self.home))
        self.process(4242, 900, "python3 -m unittest discover -s tests", cwd=str(self.checkout))
        self.process(4300, 4242, f"/usr/bin/swift-frontend -frontend -c {self.checkout}/Sources/A.swift -o A.o")
        record = self.checkout.parents[1] / "0.lock"
        record.write_text(json.dumps({"pid": 900, "start": EARLY}) + "\n")
        self.assertEqual(self.census(), {})
        # A record whose PID another process now has is no live run's.
        record.write_text(json.dumps({"pid": 900, "start": LATER}) + "\n")
        self.assertEqual(list(self.census()), [4242])

    def test_an_admitted_runs_processes_are_not_listed_until_its_admission_ends(self):
        self.process(5000, 1, f"/usr/bin/python3 {self.checkout.parent}/example-project/bin/qk admit -- swift build",
                     cwd=str(self.checkout), start=PADDED)
        self.process(5001, 5000, f"swift-build --package-path {self.checkout}", start=PADDED, written=5 << 30)
        with self.subTest("guard"):
            self.owner(5000, "Wed Oct 7 09:05:03 2026")
            self.assertEqual(self.census(), {})
            # Negative control: an owner whose PID another process took over accounts for nothing.
            self.owner(5000, "Wed Oct 7 09:05:04 2026")
            rows = self.census()
            self.assertEqual(list(rows), [5000])
            self.assertEqual([descendant["pid"] for descendant in rows[5000]["descendants"]], [5001])
            self.guard.unlink()
        with self.subTest("log"):
            began = offload_host.started("Wed Oct 7 09:05:03 2026")
            def line(event, after, **fields):
                moment = datetime.fromtimestamp(began + after, timezone.utc).isoformat(timespec="seconds")
                return json.dumps({"time": moment, "event": event, "identity": "b" * 32, "pid": 5000, "kind": "heavy",
                                   "label": "swift build", **fields}) + "\n"
            self.log.write_text(line("admitted", 2, slots=[0], waited=0.5))
            self.assertEqual(self.census(), {})
            # Negative control: its end, logged in the newer generation, leaves nothing accounting for it.
            self.log.rename(self.slots / "admissions.1.jsonl")
            self.log.write_text(line("ended", 90, outcome="uncertain", slots=[0], held=88.0))
            self.assertEqual(list(self.census()), [5000])
            # And an admission older than the process is another process's, whose PID it took over.
            (self.slots / "admissions.1.jsonl").unlink()
            self.log.write_text(line("admitted", -3600, slots=[0], waited=0.5))
            self.assertEqual(list(self.census()), [5000])

    def test_the_owners_other_processes_are_not_listed_unless_they_run_from_a_runs_places(self):
        self.process(6000, 1, "/Applications/Safari.app/Contents/MacOS/Safari", cwd=str(self.home))
        # macOS's own agent in the temporary directory, as IMTransferAgent works on the Macs.
        self.process(6001, 1, "/System/Library/PrivateFrameworks/IMTransferServices.framework/IMTransferAgent.app/"
                     "Contents/MacOS/IMTransferAgent", cwd="/private" + self.temporary + "com.apple.imtransferservices")
        # Another account's shell in a checkout.
        self.process(6002, 1, "-zsh", cwd=str(self.checkout), uid=self.uid + 1)
        self.assertEqual(self.census(), {})
        # Negative controls: the same program working in a checkout, and the owner's own in the temporary directory.
        self.process(6000, 1, "/Applications/Safari.app/Contents/MacOS/Safari", cwd=str(self.checkout))
        self.process(6003, 1, "/usr/bin/python3 helper.py", cwd="/private" + self.temporary + "tmpabc")
        rows = self.census()
        self.assertEqual(sorted(rows), [6000, 6003])
        self.assertEqual((rows[6003]["place"], rows[6003]["path"]),
                         ("temporary directory", "/private" + self.temporary + "tmpabc"))

    def test_a_simulator_no_live_run_names_is_listed_with_its_processes(self):
        devices = self.home / offload_host.DEVICES
        self.process(7000, 1, f"launchd_sim {devices}/{DEVICE}/data/var/run/launchd_bootstrap.plist", written=10 << 20)
        self.process(7001, 7000, "/Library/Developer/CoreSimulator/Volumes/iOS_24B5070a/Library/Developer/"
                     "CoreSimulator/Profiles/Runtimes/iOS 27.1.simruntime/Contents/Resources/RuntimeRoot/System/Library/"
                     "CoreServices/SpringBoard.app/SpringBoard", written=1 << 20)
        self.process(7002, 7000, f"{devices}/{DEVICE}/data/Containers/Bundle/Application/X/Example.app/Example",
                     written=200 << 30)
        rows = self.census()
        self.assertEqual(list(rows), [7000])
        self.assertEqual((rows[7000]["place"], rows[7000]["simulator"]), ("simulator", DEVICE))
        self.assertEqual([descendant["pid"] for descendant in rows[7000]["descendants"]], [7002, 7001])
        # Negative control: a live admitted run that names the device by its identifier accounts for it.
        self.process(5000, 1, "/usr/bin/python3 qk admit -- xcodebuild test", start=LATER)
        self.process(5001, 5000, f"xcodebuild test -destination id={DEVICE.lower()}", start=LATER)
        self.owner(5000, LATER)
        self.assertEqual(self.census(), {})

    def test_a_simulator_the_device_record_holds_for_a_live_run_is_not_listed_until_its_admission_ends(self):
        self.ios_tests()
        # The pool records the process that reserved the member, however its start is spaced.
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": "Tue Oct 27  10:40:01  2026"}})
        self.assertEqual(self.census(), {})
        with self.subTest("an active run's process"):
            self.reserve(DEVICE, activeRun=True, hostProcessIdentifier=5010, hostProcessStart=LATER)
            self.assertEqual(self.census(), {})
            # Negative control: an entry that records no active run names no process.
            self.reserve(DEVICE, activeRun=False, hostProcessIdentifier=5010, hostProcessStart=LATER)
            self.assertEqual(list(self.census()), [7000])
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}})
        # Negative controls. The device's launchd_sim is listed, with every process below it, once
        # the admission has ended and its processes are gone, though the record still holds the member.
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        rows = self.census()
        self.assertEqual(list(rows), [7000])
        self.assertEqual((rows[7000]["parent"], rows[7000]["place"], rows[7000]["simulator"]), (1, "simulator", DEVICE))
        self.assertEqual(sorted(descendant["pid"] for descendant in rows[7000]["descendants"]), [7001, 7002, 7003])
        # So it is while the holder runs after its admission ended: no live run is left to hold the device.
        self.ios_tests()
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        rows = self.census()
        self.assertIn(7000, rows)
        self.assertNotIn(7003, rows)
        # And while the admission is live, for a holder whose PID another process took over, and for a released entry.
        self.admission(5000, LATER, ("admitted", 1))
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": EARLY}})
        self.assertEqual(list(self.census()), [7000])
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}, "state": "released"})
        self.assertEqual(list(self.census()), [7000])

    def test_an_xcode_service_that_started_in_a_checkout_during_a_live_admission_there_is_not_listed_until_it_ends(self):
        self.ios_tests()
        del self.table[7000], self.table[7001], self.table[7002], self.table[7003]
        # xcodebuild has ended, and launchd has adopted the DTServiceHub it started in the checkout.
        self.process(8000, 1, DTSERVICEHUB, cwd=str(self.checkout), start=TESTING, written=4 << 10)
        self.assertEqual(self.census(), {})
        with self.subTest("the guard's owner, without the log"):
            self.log.unlink()
            self.owner(5000, LATER)
            self.assertEqual(self.census(), {})
            self.guard.unlink()
            self.admission(5000, LATER, ("admitted", 1))
        # Negative controls, while the admission is live: one that started before the admission, from
        # an earlier run; one in another checkout; and a program of the run's that is not Xcode's.
        self.process(8001, 1, DTSERVICEHUB, cwd=str(self.checkout), start=EARLY)
        other = self.checkout.parents[1] / "1/Example"
        self.process(8002, 1, DTSERVICEHUB, cwd=str(other), start=TESTING)
        self.process(8003, 1, "/usr/bin/python3 writer.py", cwd=str(self.checkout), start=TESTING)
        self.assertEqual(sorted(self.census()), [8001, 8002, 8003])
        # Once the admission has ended, the run's own DTServiceHub is listed too.
        for pid in (8001, 8002, 8003): del self.table[pid]
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        rows = self.census()
        self.assertEqual(list(rows), [8000])
        self.assertEqual((rows[8000]["place"], rows[8000]["cwd"], rows[8000]["written"]),
                         ("checkout", str(self.checkout), 4 << 10))

    def test_an_app_a_ui_test_launched_from_a_checkout_during_a_live_admission_there_is_not_listed_until_it_ends(self):
        # A ExampleProject Mac test run's app and its converter service, which launchd starts for the UI test, were
        # listed as left over while their run went on (2026-11-03, historical issue 129).
        self.ios_tests()
        del self.table[7000], self.table[7001], self.table[7002], self.table[7003]
        products = self.checkout / ".build/DerivedData/mac-tests/Build/Products/Debug/Example.app/Contents"
        app = f"{products}/MacOS/Example --reader-scene-qualification -ApplePersistenceIgnoreState YES"
        service = f"{products}/XPCServices/ExampleConverter.xpc/Contents/MacOS/ExampleConverter"
        self.process(8000, 1, app, cwd="/", start=TESTING, written=4 << 10)
        self.process(8001, 1, service, cwd="/", start=TESTING)
        self.assertEqual(self.census(), {})
        # Negative controls, while the admission is live: the app of an earlier run, one built in another
        # checkout, a bundle's resource that is no executable, and a program of the run's that is no bundle.
        self.process(8002, 1, app, cwd="/", start=EARLY)
        other = str(self.checkout.parents[1] / "1/Example")
        self.process(8003, 1, app.replace(str(self.checkout), other), cwd="/", start=TESTING)
        self.process(8004, 1, f"/bin/sh {products}/Resources/helper.sh", cwd="/", start=TESTING)
        self.process(8005, 1, "/usr/bin/python3 writer.py", cwd=str(self.checkout), start=TESTING)
        self.assertEqual(sorted(self.census()), [8002, 8003, 8004, 8005])
        # Once the admission has ended, the run's own app is listed too.
        for pid in (8002, 8003, 8004, 8005): del self.table[pid]
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        self.assertEqual(sorted(self.census()), [8000, 8001])

    def test_a_census_that_cannot_read_says_so_and_one_that_fails_says_why(self):
        self.assertEqual(offload_host.leftovers(remote.ROOT, listed=lambda command: None), {"error": "ps listed no processes"})
        # Without lsof's working directories, only command lines place a process.
        self.process(4242, 1, "python3 -m unittest", cwd=str(self.checkout))
        found = offload_host.leftovers(remote.ROOT, listed=lambda command: self.listed(command) if command[0] == "ps" else None,
                                     written=self.writes.get)
        self.assertEqual(found["leftovers"], [])
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn("working directories, which lsof did not list", found["unchecked"][0])
        # A device record that cannot be read holds no simulator for a run, and says so.
        del self.table[4242]
        self.ios_tests()
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}})
        self.assertEqual(self.census(), {})
        self.record.write_text("{")
        found = offload_host.leftovers(remote.ROOT, listed=self.listed, written=self.writes.get)
        self.assertEqual([row["pid"] for row in found["leftovers"]], [7000])
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn(f"the device record {self.record}, which could not be read", found["unchecked"][0])
        with patch.object(offload_host, "leftovers", side_effect=OSError("broken")):
            self.assertEqual(offload_host.answer({"leftovers": remote.ROOT}), {"error": "OSError: broken"})

    @unittest.skipUnless(sys.platform == "darwin", "proc_pid_rusage is macOS's")
    def test_disk_writes_count_what_a_process_has_written(self):
        script = ("import os, sys, time; stream = open(sys.argv[1], 'wb'); stream.write(os.urandom(int(sys.argv[2]))); "
                  "stream.flush(); print('written', flush=True); time.sleep(30)")
        found = {}
        for size in [4 << 20, 0]:
            child = subprocess.Popen([sys.executable, "-c", script, str(Path(self.temp.name) / f"{size}.bin"), str(size)],
                                     stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline(), "written\n")
                found[size] = offload_host.disk_writes(child.pid)
            finally:
                child.kill()
                child.communicate()
        self.assertGreaterEqual(found[4 << 20], 4 << 20)
        # Negative control: a process that wrote nothing has written less than that.
        self.assertLess(found[0], 4 << 20)
        # Another account's process, here launchd's, cannot be read without sudo.
        self.assertIsNone(offload_host.disk_writes(1))


# Two Macs' simulator runtimes on one file system, for qk remote setup --runtimes. FAKE_MAC names
# the Mac a command runs on, and FAKE_RUNTIMES/MAC holds its runtime images as simctl's storage
# holds cryptexes: NAME.asset/AssetData/Restore/BUILD.dmg, a file whose first line is the runtime
# it holds and whose size is its image's, with its lastUsedAt when it names one. MAC/matches.json is what
# `simctl runtime match list -j` prints there. FAKE_RUNTIMES/catalog holds what xcodebuild downloads. Nothing reaches the real runtimes.
# These queries only read fixture text. Answer them without starting Python for each inventory of each Mac;
# mutations below still change the actual fake images and publish their inventories afterward.
RUNTIME_QUERIES = """#!/bin/sh
store="$FAKE_RUNTIMES/$FAKE_MAC"
case "$#:$*" in
    '2:xcodebuild -version')
        if [ -f "$store/version" ]; then cat "$store/version"
        else printf 'Xcode 27.2\\nBuild version 27B48\\n'; fi ;;
    '5:simctl runtime match list -j') cat "$store/matches.json" ;;
    '4:simctl list devices -j') cat "$store/devices.json" ;;
    '4:simctl list runtimes -j')
        if [ -f "$store/runtimes.json" ]; then cat "$store/runtimes.json"
        else printf '{"runtimes": []}\\n'; fi ;;
    '4:simctl runtime list -j')
        if [ -f "$store/images.json" ]; then cat "$store/images.json"
        else printf '{}\\n'; fi ;;
    *) exec "$FAKE_RUNTIME_PYTHON" "$FAKE_RUNTIME_XCRUN" "$@" ;;
esac
"""


RUNTIME_XCRUN = """#!PYTHON
import json, os, pathlib, shutil, sys
sys.path.insert(0, os.environ["FAKE_RUNTIME_TESTS"])
from test_support.runtime_images import delete_image, inventories, write_inventory
runtimes = pathlib.Path(os.environ["FAKE_RUNTIMES"])
store, arguments = runtimes / os.environ["FAKE_MAC"], sys.argv[1:]

def install(image, record):
    target = store / f"{record['build']}.asset/AssetData/Restore/{record['build']}.dmg"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(image, target)
    write_inventory(store)

def log(name):
    with (store / name).open("a") as file: print(" ".join(arguments), file=file)

if arguments[:2] == ["xcodebuild", "-downloadPlatform"]:
    log("downloads.log")
    build = arguments[arguments.index("-buildVersion") + 1]
    offered = runtimes / "catalog" / f"{build}.asset/AssetData/Restore/{build}.dmg"
    if not offered.exists():
        print("xcodebuild: error: no such runtime is offered", file=sys.stderr)
        sys.exit(70)
    print("Downloading iOS Simulator: 100%")
    with offered.open("rb") as file: install(offered, json.loads(file.readline()))
elif arguments == ["simctl", "list", "runtimes", "-j"]:
    print(json.dumps(inventories(store)[0]))
elif arguments == ["simctl", "runtime", "list", "-j"]:
    print(json.dumps(inventories(store)[1]))
elif arguments[:3] == ["simctl", "runtime", "delete"]:
    log("deletes.log")
    try: delete_image(store, arguments[3])
    except LookupError: sys.exit(1)
else:
    sys.exit(1)
"""


# ssh to another Mac, which is another Mac.
RUNTIME_SSH = """#!/bin/sh
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-p|-i|-l|-F|-J) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
shift
cd "$FAKE_HOME" || exit 255
HEAVY_SLOT_DIR="$FAKE_HOME" FAKE_MAC=there HOME="$FAKE_HOME" SHELL="$FAKE_SHELL" exec /bin/sh -c "$*"
"""


# A runtime image's bytes in these tests.
IMAGE = 1 << 12


# What each Mac held on 2026-10-26: this Mac four runtimes another Mac lacked, and another Mac
# a beta this Mac lacked.
HERE_RUNTIMES = [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401"), ("iOS 27.2", "24B5110a"),
                 ("iOS 27.2", "24B91011")]


THERE_RUNTIMES = [("iOS 27.0", "24A434"), ("iOS 27.0", "24A5423a")]


EVERY_RUNTIME = sorted(f"{name} ({build})" for name, build in {*HERE_RUNTIMES, *THERE_RUNTIMES})


XCODE = "Xcode 27.2, Build version 27B48"


class DoctorFixTests(unittest.TestCase):
    """cli.fix_hosts, the real one host_isolation keeps as FIX_HOSTS, over fakes of what it calls."""
    REPORT = {"stopped": [{"name": "Example iPhone 1", "udid": "U", "pid": 7, "reason": "stale"}], "failed": [],
              "skipped": [], "eligible": [], "kept": [], "problem": None}
    missing = ()

    def fix(self, first, again=None, update=None, root=Path("/project"), missing=None):
        calls = []
        self.updates, self.siblings = [], []
        updating = lambda host, siblings: self.updates.append(host) or self.siblings.append(siblings) or (
            dict(update or {"state": "current", "path": "kit"}), missing)
        with patch.object(remote, "compare_hosts", return_value=again) as compare, \
                patch.object(remote, "update_there", side_effect=updating), \
                patch.object(simulator_runtimes, "match_runtimes", side_effect=lambda host, check, missing: calls.append((host, check)) or
                             missing.extend(self.missing) or print("runtimes: progress")) as match, \
                patch.object(apple_doctor.simulator_pool, "reap_reports", return_value=[("this Mac", self.REPORT)]) as reap, \
                patch.object(apple_doctor, "delete_defaults", return_value=["removed: U iPhone 17"]), \
                contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            fixed = host_isolation.FIX_HOSTS(root, first)
        return fixed, calls, compare, reap, output.getvalue(), error.getvalue()

    def test_differing_runtimes_are_compared_again_once_the_unused_are_deleted(self):
        first = {"host": "fake", "remote": {}, "errors": ["the simulator runtimes differ"], "runtimesDiffer": True}
        fixed, calls, compare, reap, output, error = self.fix(first, {"host": "fake", "remote": {}, "errors": []})
        self.assertEqual(calls, [("fake", False)])
        self.assertEqual(compare.call_count, 1)
        self.assertEqual(fixed["errors"], [])
        self.assertNotIn("runtimesDiffer", fixed)
        self.assertNotIn("runtimesMissing", fixed)
        # Its progress is on standard error, so standard output stays doctor's JSON.
        self.assertEqual((output, error), ("", "runtimes: progress\n"))
        reap.assert_called_once_with(None, Path("/project"), dry_run=False, here=False, stop_leftovers=False)
        self.assertEqual(len(fixed["reaped"]), 1)
        self.assertIn("on this Mac, stopped Example iPhone 1 (U), PID 7: stale", fixed["reaped"][0])
        self.assertEqual(fixed["deletedDefaults"], ["removed: U iPhone 17"])

    def test_a_missing_runtime_is_listed_and_its_error_stays(self):
        self.missing = ["iOS 27.2 (C), 7.8 GiB, is missing on this Mac"]
        differ = lambda: {"host": "fake", "remote": {}, "errors": ["the simulator runtimes differ"], "runtimesDiffer": True}
        fixed = self.fix(differ(), differ())[0]
        self.assertEqual((fixed["errors"], fixed["runtimesMissing"]), (["the simulator runtimes differ"], self.missing))

    def test_matching_runtimes_change_nothing_and_an_unreached_farm_mac_is_not_reaped(self):
        first = {"host": "fake", "errors": [], "unchecked": ["fake, which cannot be reached"]}
        fixed, calls, compare, reap, _, _ = self.fix(first)
        self.assertEqual((calls, compare.call_count), ([], 0))
        reap.assert_called_once_with(None, Path("/project"), dry_run=False, here=True, stop_leftovers=False)
        # Nor is its toolkit checkout updated.
        self.assertEqual(self.updates, [])
        self.assertNotIn("toolkitCheckout", fixed)

    def test_the_farm_macs_toolkit_checkout_is_updated_and_one_left_as_it_is_is_an_error(self):
        first = lambda: {"host": "fake", "remote": {}, "errors": [], "unchecked": []}
        fixed, _, _, _, _, error = self.fix(first())
        self.assertEqual((self.updates, fixed["errors"], fixed["toolkitCheckout"]["state"]), (["fake"], [], "current"))
        fixed, _, _, _, _, error = self.fix(first(), update={"state": "updated", "path": "kit", "head": "a" * 40,
                                                             "to": "b" * 40, "behind": 3})
        said = f"updated fake's toolkit checkout ~/kit from {'a' * 12} to {'b' * 12}, 3 commits of origin/main"
        self.assertEqual((fixed["errors"], fixed["toolkitCheckout"]["said"]), ([], said))
        self.assertIn(said, error)
        for found in [{"state": "left", "path": "kit", "head": "a" * 40, "reason": "it is on branch x, not main"},
                      {"state": "failed", "path": "kit", "reason": "fetching origin's main failed: no route"},
                      {"state": "missing", "path": "kit", "reason": "there is no git checkout at ~/kit"}]:
            with self.subTest(found["state"]):
                fixed, _, _, _, _, _ = self.fix(first(), update=found)
                self.assertEqual(len(fixed["errors"]), 1, fixed)
                self.assertIn(f"left fake's toolkit checkout ~/kit", fixed["errors"][0])
                self.assertIn(found["reason"], fixed["errors"][0])
        fixed, _, _, _, _, _ = self.fix(first(), update={"state": "unchecked", "reason": "fake did not answer"})
        self.assertEqual(fixed["errors"], [])
        self.assertEqual(fixed["unchecked"], ["fake's own toolkit checkout, which it did not report: fake did not answer"])
        # A project that lists no plugin folder asks after none.
        self.assertEqual(self.siblings, [[]])

    def test_a_plugin_folder_the_farm_mac_has_no_checkout_of_is_an_error_naming_the_clone(self):
        # As on 2026-11-13 (#117): plugins load from ../example-tools, which another Mac lacked.
        base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        project, kit, other = base / "Example", base / "example-tools", base / "local-only"
        project.mkdir()
        (project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "example_tools.queuekeeper_plugin", "path": "../example-tools/src/python"},
            {"module": "local_only.plugin", "path": "../local-only/src"}]}))
        url = "https://github.com/example/example-tools.git"
        for checkout, origin in [(kit, url), (other, str(base / "elsewhere"))]:
            checkout.mkdir()
            git(checkout, "init", "--quiet")
            git(checkout, "remote", "add", "origin", origin)
        first = lambda: {"host": "fake", "remote": {}, "errors": [], "unchecked": []}
        fixed, _, _, _, _, _ = self.fix(first(), root=project, missing=["example-tools", "local-only"])
        self.assertEqual(self.siblings, [["example-tools", "local-only"]])
        self.assertEqual(len(fixed["errors"]), 2, fixed)
        self.assertIn("fake has no checkout of example-tools in its configured checkout directory", fixed["errors"][0])
        self.assertIn(f'git clone {url} "${{QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}}/"example-tools', fixed["errors"][0])
        self.assertIn("so every lane sent there fails to load it", fixed["errors"][0])
        # An origin that is a path on this Mac names nothing there, so the clone is described, not given.
        self.assertIn(f'git clone of the repository this Mac\'s {other} comes from, into "${{QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}}/"local-only',
                      fixed["errors"][1])
        # Every checkout there: nothing is said.
        fixed, _, _, _, _, _ = self.fix(first(), root=project, missing=[])
        self.assertEqual((fixed["errors"], fixed["unchecked"]), ([], []))
        # Another Mac that did not say is unchecked, as is one not reached or not configured: never an error.
        fixed, _, _, _, _, _ = self.fix(first(), root=project, update={"state": "unchecked", "reason": "no answer"})
        self.assertEqual(fixed["errors"], [])
        self.assertIn("whether fake has its own checkout of example-tools, local-only", fixed["unchecked"][0])
        for host, why in [("fake", "fake did not answer the comparison"), (None, "none is configured")]:
            with self.subTest(host=host):
                fixed, _, _, _, _, _ = self.fix({"host": host, "errors": [], "unchecked": []}, root=project)
                self.assertEqual((fixed["errors"], self.updates), ([], []))
                self.assertEqual(fixed["unchecked"], [
                    "whether another Mac has its own checkout of example-tools, local-only, beside the "
                    f"project's checkout for its plugins to load from, which was not asked since {why}"])

    def test_every_test_gets_a_doctor_that_changes_neither_mac(self):
        self.assertIsNot(cli.fix_hosts, host_isolation.FIX_HOSTS)
        with patch.object(simulator_runtimes, "match_runtimes") as match, patch.object(apple_doctor.simulator_pool, "reap_reports") as reap, \
                patch.object(apple_doctor, "delete_defaults") as defaults:
            self.assertEqual(cli.fix_hosts(Path("/project"), {"errors": [], "runtimesDiffer": True}),
                             {"errors": [], "reaped": [], "deletedDefaults": []})
        for fake in (match, reap, defaults): fake.assert_not_called()

    def test_doctor_deletes_only_xcodes_shut_down_unused_defaults_and_records_each(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        default, booted, member = (str(uuid.uuid4()).upper() for _ in range(3))
        listing = {"devices": {runtime: [
            {"udid": default, "name": "iPhone 17", "state": "Shutdown", "isAvailable": True},
            {"udid": booted, "name": "iPhone 17 Pro", "state": "Booted", "isAvailable": True},
            {"udid": member, "name": "Example iPhone 1", "state": "Shutdown", "isAvailable": True}]}}
        host = lambda: apple_disk.Host(home=home, development=home / "Development", now=time.time(), min_idle=0,
                                        processes=[], simulators=listing, default_devices=frozenset({default, booted}))
        calls = []
        def run(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        with patch.object(apple_disk.Host, "current", side_effect=lambda *arguments: host()):
            said = apple_doctor.delete_defaults(run=run)
        # The booted default and the device in no pool stay; only the shut-down default goes.
        self.assertEqual(calls, [["xcrun", "simctl", "delete", default]])
        self.assertIn(f"removed: {default} iPhone 17 (iOS-27-2)", said)
        ledger = json.loads(disk_module.ledger_path(home).read_text().splitlines()[0])
        self.assertEqual((ledger["path"], ledger["outcome"]), (f"{default} iPhone 17 (iOS-27-2)", "removed"))


class RemoteRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        # Another Mac's home and this Mac's.
        self.home, self.local = base / "second-mac-home", base / "home"
        self.home.mkdir()
        self.local.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", RUNTIME_SSH), ("login-shell", FAKE_SHELL),
                           ("xcrun", RUNTIME_QUERIES),
                           ("runtime-xcrun", RUNTIME_XCRUN.replace("PYTHON", sys.executable, 1)),
                           ("xcode-select", '#!/bin/sh\n[ "$1" = -p ] && echo "$FAKE_DEVELOPER"\n')]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        (tools / "python3").symlink_to(sys.executable)
        # No test here puts a process on either Mac, so neither lists this host's real ones, which a gate's loaded
        # build Mac took seconds to list each of the 9 times a test asks (vocaro/queuekeeper#493).
        fake_census(tools, home=base / "no-mac")
        self.runtimes = base / "runtimes"
        for mac in ("here", "there", "catalog"): (self.runtimes / mac).mkdir(parents=True)
        self.developer = base / "Xcode.app/Contents/Developer"
        self.developer.mkdir(parents=True)
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        self.environment = patch.dict(os.environ, {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_HOME": str(self.home), "HOME": str(self.local),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_RUNTIMES": str(self.runtimes), "FAKE_MAC": "here",
            "FAKE_DEVELOPER": str(self.developer), "FAKE_RUNTIME_PYTHON": sys.executable,
            "FAKE_RUNTIME_TESTS": str(Path(__file__).resolve().parents[1]),
            "FAKE_RUNTIME_XCRUN": str(tools / "runtime-xcrun")})
        self.environment.start()
        farm_fixture.use(self, "fake")
        for name in ("DEVELOPER_DIR",): os.environ.pop(name, None)
        # The real volumes' free space decides nothing here; the space test sets its own margin.
        self.patches = [patch.object(remote, "developer_directory", return_value=str(self.developer)),
                        patch.object(simulator_runtimes, "RUNTIME_MARGIN", 0)]
        for item in self.patches: item.start()

    def tearDown(self):
        for item in self.patches: item.stop()
        self.environment.stop()
        self.temp.cleanup()

    def image(self, mac, name, build, **record):
        """An image of the runtime NAME (BUILD) in a Mac's store, or the catalog's."""
        path = self.runtimes / mac / f"{build}.asset/AssetData/Restore/{build}.dmg"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"name": name, "build": build, **record}).encode() + b"\n"
        path.write_bytes(line + build.encode().ljust(IMAGE - len(line), b"\0"))
        write_inventory(self.runtimes / mac)
        return path

    def give(self, mac, runtimes):
        for name, build in runtimes: self.image(mac, name, build)

    def held(self, mac):
        """The runtimes in a Mac's store, as simctl lists them."""
        found = []
        for path in (self.runtimes / mac).glob("*.asset/AssetData/Restore/*.dmg"):
            with path.open("rb") as file: record = json.loads(file.readline())
            found.append(f"{record['name']} ({record['build']})")
        return sorted(found)

    def logged(self, mac, name):
        path = self.runtimes / mac / name
        return path.read_text().splitlines() if path.exists() else []

    def offer(self, runtimes):
        """What Apple offers for download."""
        self.give("catalog", runtimes)

    def empty(self):
        for mac in ("here", "there"):
            shutil.rmtree(self.runtimes / mac)
            (self.runtimes / mac).mkdir()

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), "remote", "setup", "--host", "fake", "--runtimes",
                               *arguments])
        return status, output.getvalue(), error.getvalue()

    def same(self, runtimes):
        return (f"runtimes: this Mac and fake list the same {len(runtimes)} runtimes of {XCODE} at {self.developer}: "
                f"{', '.join(runtimes)}")

    def test_matching_macs_need_nothing(self):
        self.give("here", THERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output.strip(), self.same(["iOS 27.0 (24A434)", "iOS 27.0 (24A5423a)"]))
        self.assertEqual(self.logged("here", "downloads.log") + self.logged("there", "downloads.log"), [])

    def test_a_runtime_only_one_mac_has_is_downloaded_on_the_other(self):
        self.offer([("iOS 27.1", "24A94401"), ("iOS 27.0", "24A5423a")])
        for source, target, name in [("here", "there", "fake"), ("there", "here", "this Mac")]:
            with self.subTest(target):
                self.empty()
                self.give(source, [("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401")])
                self.give(target, [("iOS 27.0", "24A434")])
                status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                command = "xcodebuild -downloadPlatform iOS -buildVersion 24A94401 -architectureVariant arm64"
                self.assertIn(f"runtimes: iOS 27.1 (24A94401), 0.0 GiB: downloading on {name} with `{command}`", output)
                self.assertIn(f"runtimes: {name}: Downloading iOS Simulator: 100%", output)
                self.assertIn(f"runtimes: iOS 27.1 (24A94401): downloaded on {name}", output)
                self.assertTrue(output.strip().endswith(self.same(["iOS 27.0 (24A434)", "iOS 27.1 (24A94401)"])), output)
                self.assertEqual((self.logged(target, "downloads.log"), self.logged(source, "downloads.log")),
                                 ([command], []))
                self.assertEqual(self.held(target), self.held(source))

    def test_both_directions_at_once_give_both_macs_the_union_and_delete_nothing(self):
        self.give("here", HERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        self.offer({*HERE_RUNTIMES, *THERE_RUNTIMES})
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output.count("downloaded on fake"), 4, output)
        self.assertEqual(output.count("downloaded on this Mac"), 1, output)
        self.assertTrue(output.strip().endswith(self.same(EVERY_RUNTIME)), output)
        self.assertEqual((self.held("here"), self.held("there")), (EVERY_RUNTIME, EVERY_RUNTIME))
        # Run again, there is nothing to do.
        status, output, error = self.qk()
        self.assertEqual((status, output.strip()), (0, self.same(EVERY_RUNTIME)), output + error)

    def test_doctors_run_downloads_nothing_and_names_each_missing_runtime_and_its_command(self):
        """The owner's decision of 2026-12-28 (vocaro/queuekeeper#661). Only what nothing uses is still deleted."""
        self.give("here", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.give("there", THERE_RUNTIMES)
        self.offer(THERE_RUNTIMES)
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        missing = []
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(simulator_runtimes.match_runtimes("fake", check=False, missing=missing), 1)
        self.assertEqual(len(missing), 1, output.getvalue())
        self.assertRegex(missing[0], r"^iOS 27\.0 \(24A5423a\), 0\.0 GiB, is missing on this Mac; to bring it there, "
                                     r"run `.*remote setup --runtimes`$")
        self.assertIn(f"runtimes: {missing[0]}", output.getvalue())
        self.assertEqual(self.logged("here", "downloads.log") + self.logged("there", "downloads.log"), [])
        self.assertEqual(self.logged("here", "deletes.log"), ["simctl runtime delete 23F73"])
        self.assertEqual(self.held("here"), ["iOS 27.0 (24A434)"])

    def devices(self, mac, runtimes, defaults=(), booted=()):
        """A Mac's simulators, as {runtime name: [device name]}; those named in defaults are Xcode's defaults,
        and those in booted are running."""
        identifier = lambda name: "com.apple.CoreSimulator.SimRuntime." + name.replace(" ", "-").replace(".", "-")
        listing, chosen = {}, {}
        for name, names in runtimes.items():
            for device in names:
                udid = str(uuid.uuid4()).upper()
                listing.setdefault(identifier(name), []).append(
                    {"name": device, "udid": udid, "state": "Booted" if device in booted else "Shutdown"})
                if device in defaults: chosen.setdefault(identifier(name), {})[device] = udid
        (self.runtimes / mac / "devices.json").write_text(json.dumps({"devices": listing}))
        sets = (self.local if mac == "here" else self.home) / "Library/Developer/CoreSimulator/Devices"
        sets.mkdir(parents=True, exist_ok=True)
        with open(sets / "device_set.plist", "wb") as handle: plistlib.dump({"DefaultDevices": chosen}, handle)

    def test_a_runtime_nothing_but_xcodes_defaults_uses_is_deleted_from_the_mac_that_has_it(self):
        # As on 2026-11-03: only another Mac had iOS 26.5, with no pool member on it.
        self.give("here", [("iOS 27.0", "24A434")])
        self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.devices("there", {"iOS 26.5": ["iPhone 17"], "iOS 27.0": ["Example iPhone 1"]}, defaults={"iPhone 17"})
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73), 0.0 GiB: would be deleted from fake, where no simulator but Xcode's "
                      "defaults uses it", output)
        self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73): deleted from fake", output)
        self.assertTrue(output.strip().endswith(self.same(["iOS 27.0 (24A434)"])), output)
        self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 23F73"])
        # Nothing was downloaded either way, and this Mac kept what it had.
        self.assertEqual(self.logged("here", "downloads.log") + self.logged("there", "downloads.log"), [])
        self.assertEqual((self.held("here"), self.held("there")), (["iOS 27.0 (24A434)"], ["iOS 27.0 (24A434)"]))

    def test_a_runtime_only_here_that_nothing_uses_is_deleted_here(self):
        self.give("here", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.give("there", [("iOS 27.0", "24A434")])
        for mac in ("here", "there"): self.devices(mac, {"iOS 27.0": ["Example iPhone 1"]})
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73): deleted from this Mac", output)
        self.assertEqual(self.logged("here", "deletes.log"), ["simctl runtime delete 23F73"])
        self.assertEqual(self.held("here"), ["iOS 27.0 (24A434)"])

    def test_a_runtime_a_simulator_uses_is_downloaded_and_never_deleted(self):
        # The negative controls: a pool member on it, or simulators that cannot be listed, keep it.
        self.offer([("iOS 26.5", "23F73")])
        for case, listed in [("used", True), ("unlisted", False)]:
            with self.subTest(case):
                for mac in ("here", "there"): shutil.rmtree(self.runtimes / mac)
                for mac in ("here", "there"): (self.runtimes / mac).mkdir()
                self.give("here", [("iOS 27.0", "24A434")])
                self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
                if listed: self.devices("there", {"iOS 26.5": ["Example iPhone 1", "iPhone 17"]}, defaults={"iPhone 17"})
                status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                self.assertIn("runtimes: iOS 26.5 (23F73): downloaded on this Mac", output)
                self.assertEqual(self.logged("there", "deletes.log"), [])
                self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
                self.assertEqual(self.held("here"), self.held("there"))

    def test_a_delete_checks_the_runtimes_users_again_first(self):
        # A pool member made on the runtime after the plan keeps it: delete_runtime reads its users again.
        self.give("here", [("iOS 26.5", "23F73")])
        self.devices("here", {"iOS 26.5": ["Example iPhone 1"]})
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), "Example iPhone 1 uses it")
        self.devices("here", {"iOS 26.5": ["iPhone 17"]}, defaults={"iPhone 17"})
        self.assertIsNone(runtime_host.delete_runtime(str(self.developer), "23F73"))
        self.assertEqual(self.held("here"), [])
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), "simctl lists 0 images of 23F73")

    def test_no_runtime_is_deleted_while_a_simulator_runs(self):
        # vocaro/queuekeeper#154: deleting two unused runtimes crashed the launch host under a gate's simulators
        # on another runtime, so a running simulator on any runtime keeps every runtime of its Mac.
        refusal = ("1 simulator is running (Example iPhone 2, Booted), and deleting any runtime can crash the launch "
                   "host every simulator shares; run it again once none is running")
        self.give("here", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]}, booted={"Example iPhone 2"})
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), refusal)
        self.assertEqual(self.logged("here", "deletes.log"), [])
        # Another Mac refuses the same way, and the run says so and reports the difference left.
        shutil.rmtree(self.runtimes / "here")
        (self.runtimes / "here").mkdir()
        self.give("here", [("iOS 27.0", "24A434")])
        self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.devices("there", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]}, booted={"Example iPhone 2"})
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn(f"runtimes: iOS 26.5 (23F73): not deleted from fake: {refusal}", output)
        self.assertEqual(self.logged("there", "deletes.log"), [])
        self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
        # Once it is shut down, the same run deletes the runtime.
        self.devices("there", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]})
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 23F73"])

    # historical issue 190: builds no real record or pin names, since another Mac's side reads this Mac's
    # account record and legacy records as they are.
    CHOSEN, OLD = ("iOS 27.0", "24Z434"), ("iOS 27.0", "24Z5423a")

    def users(self, pinned=(), recorded=frozenset()):
        """Each of this Mac's images' build: (users, supersededBy), with the device records naming recorded."""
        with patch.object(runtime_host, "recorded_builds", return_value=recorded):
            return {image["build"]: (image["users"], image["supersededBy"])
                    for image in runtime_host.images(str(self.developer), pinned)}

    def choose(self, mac, *builds):
        """simctl's match list on a Mac: an SDK choosing each of builds."""
        (self.runtimes / mac / "matches.json").write_text(json.dumps(
            {f"iphoneos27.{index}": {"chosenRuntimeBuild": build} for index, build in enumerate(builds)}))

    def test_a_superseded_build_has_no_users_and_the_build_simctl_chooses_keeps_them(self):
        # As on 2026-11-05: worker's 30 simulators on iOS-27-0 ran 24A434, and 24A5423a counted as used.
        self.give("here", [self.CHOSEN, self.OLD])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]})
        users = ["Example iPhone 1", "Example iPhone 2"]
        # Negative control: when neither simctl's choice nor a use shows the build, both keep the users.
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": (users, None)})
        self.choose("here", "24Z434")
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": ([], "24Z434")})
        # The SDK's choice outranks a later use of the other build.
        self.image("here", *self.OLD, lastUsedAt="2026-11-04T10:00:00Z")
        self.image("here", *self.CHOSEN, lastUsedAt="2026-10-01T10:00:00Z")
        self.assertEqual(self.users()["24Z5423a"], ([], "24Z434"))
        # Two builds that simctl both chooses, for two SDKs, leave the choice unknown.
        self.choose("here", "24Z434", "24Z5423a")
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": (users, None)})
        # Simulators that cannot be listed leave every build's users unknown, a superseded one's too.
        self.choose("here", "24Z434")
        (self.runtimes / "here/devices.json").unlink()
        self.assertEqual(self.users(), {"24Z434": (None, None), "24Z5423a": (None, "24Z434")})

    def test_without_simctls_choice_the_build_used_last_supersedes_the_others(self):
        self.give("here", [self.CHOSEN])
        self.image("here", *self.OLD, lastUsedAt="2026-10-01T10:00:00.25Z")
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        # A build never used, as 24A5423a was, loses to one used once: here the old one was the one used.
        self.assertEqual(self.users(), {"24Z434": ([], "24Z5423a"), "24Z5423a": (["Example iPhone 1"], None)})
        # A later use, in a stamp Python 3.9 reads only once rewritten, makes the other build the choice.
        self.image("here", *self.CHOSEN, lastUsedAt="2026-11-04T10:00:00.1234567+0000")
        self.assertEqual(self.users(), {"24Z434": (["Example iPhone 1"], None), "24Z5423a": ([], "24Z434")})
        # Two builds used at the same moment leave the choice unknown.
        self.image("here", *self.CHOSEN, lastUsedAt="2026-10-01T10:00:00.250Z")
        self.assertEqual(self.users(), {"24Z434": (["Example iPhone 1"], None),
                                        "24Z5423a": (["Example iPhone 1"], None)})
        # One build of an identifier supersedes nothing.
        delete_image(self.runtimes / "here", "24Z434")
        self.assertEqual(self.users(), {"24Z5423a": (["Example iPhone 1"], None)})

    def test_a_stamp_reads_alike_on_python_3_9(self):
        expected = datetime(2026, 11, 4, 10, 0, 0, 123456, tzinfo=timezone.utc).timestamp()
        for stamp in ("2026-11-04T10:00:00.1234567Z", "2026-11-04T10:00:00.123456+00:00",
                      "2026-11-04T02:00:00.123456-0800"):
            self.assertAlmostEqual(runtime_host.used_at(stamp), expected, places=5, msg=stamp)
        for stamp in (None, "", "yesterday", "2026-13-04T10:00:00Z"): self.assertIsNone(runtime_host.used_at(stamp))

    def test_a_pinned_superseded_build_keeps_its_users(self):
        self.give("here", [self.CHOSEN, self.OLD])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.choose("here", "24Z434")
        kept = {"24Z434": (["Example iPhone 1"], None), "24Z5423a": (["Example iPhone 1"], "24Z434")}
        # The caller's pins (disk.pinned_builds), a build a device record names, and a record that cannot be read.
        self.assertEqual(self.users(pinned=("24Z5423a",)), kept)
        self.assertEqual(self.users(recorded={"runtimeBuild", "24Z5423a"}), kept)
        self.assertEqual(self.users(recorded=None), kept)
        # Negative control: a pin or record naming another build leaves the superseded build unused.
        self.assertEqual(self.users(pinned=("24Z434",), recorded={"24B8117"})["24Z5423a"], ([], "24Z434"))
        # delete_runtime reads the same users again, so a pin keeps it there too.
        with patch.object(runtime_host, "recorded_builds", return_value=set()):
            self.assertEqual(runtime_host.delete_runtime(str(self.developer), "24Z5423a", ("24Z5423a",)),
                             "Example iPhone 1 uses it")
            self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)", "iOS 27.0 (24Z5423a)"])
            self.assertEqual(runtime_host.delete_runtime(str(self.developer), "24Z434"), "Example iPhone 1 uses it")
            self.assertIsNone(runtime_host.delete_runtime(str(self.developer), "24Z5423a"))
        self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)"])
        self.assertEqual(self.logged("here", "deletes.log"), ["simctl runtime delete 24Z5423a"])

    def test_device_records_name_builds_as_disk_reads_them(self):
        self.assertEqual(runtime_host.LEGACY_RECORDS, devices.LEGACY)
        record = self.local / "record.json"
        record.write_text(json.dumps({"devices": {"x": {"runtimeBuild": "24Z5423a"},
                                                  "y": {"template": {"installedBuilds": ["24Z9999"]}}}}))
        account = type("Account", (), {"pw_dir": str(self.local / "account")})
        with patch.dict(os.environ, {"QUEUEKEEPER_DEVICE_RECORD": str(record)}), \
                patch.object(runtime_host, "LEGACY_RECORDS", str(self.local / "none-*.json")), \
                patch.object(runtime_host.pwd, "getpwuid", return_value=account):
            found = runtime_host.recorded_builds()
            self.assertIn("24Z5423a", found)
            # The census of a warmed template's installed builds pins nothing (disk.recorded_builds).
            self.assertNotIn("24Z9999", found)
            record.write_text("not json 24Z7777")
            self.assertIn("24Z7777", runtime_host.recorded_builds())
            record.unlink()
            self.assertEqual(runtime_host.recorded_builds(), set())
            record.mkdir()
            self.assertIsNone(runtime_host.recorded_builds())

    def test_a_superseded_build_only_one_mac_lists_is_deleted_there_unless_the_toolkit_pins_it(self):
        # historical issue 190: another Mac's copy of a superseded build goes, as qk disk's does here, and
        # the pins this Mac's toolkit names reach another Mac in the request.
        self.offer([self.OLD])
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                for mac in ("here", "there"):
                    shutil.rmtree(self.runtimes / mac)
                    (self.runtimes / mac).mkdir()
                self.give("here", [self.CHOSEN])
                self.give("there", [self.CHOSEN, self.OLD])
                for mac in ("here", "there"): self.devices(mac, {"iOS 27.0": ["Example iPhone 1"]})
                self.choose("there", "24Z434")
                pins = {"24Z5423a": "named by a test pin"} if pinned else {}
                with patch.object(apple_disk, "pinned_builds", return_value=pins):
                    status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                if pinned:
                    self.assertIn("runtimes: iOS 27.0 (24Z5423a): downloaded on this Mac", output)
                    self.assertEqual(self.logged("there", "deletes.log"), [])
                    self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)", "iOS 27.0 (24Z5423a)"])
                else:
                    self.assertIn("deleting from fake, where no simulator but Xcode's defaults uses it: its "
                                  "identifier's simulators run 24Z434", output)
                    self.assertIn("runtimes: iOS 27.0 (24Z5423a): deleted from fake", output)
                    self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 24Z5423a"])
                    self.assertEqual(self.held("there"), ["iOS 27.0 (24Z434)"])
                    self.assertEqual(self.logged("here", "downloads.log"), [])

    def keep(self, mac, text):
        """A Mac's own settings, which its slot directory holds here."""
        folder = self.home if mac == "there" else Path(os.environ["HEAVY_SLOT_DIR"])
        path = folder / "mac-settings.json"
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps({"keepRuntimes": text}))
        return path

    def test_a_runtime_that_either_macs_settings_keep_is_not_deleted(self):
        # vocaro/queuekeeper#729: nothing uses it, no plugin pins it, and only one Mac has it.
        kept, other = ("iOS 27.2", "24Z5110a"), ("iOS 27.1", "24Z5111a")
        self.offer([kept])
        for keeper, source, said in (("there", "there", "kept on fake: its settings keep it: Qualified"),
                                     ("here", "there", "kept on fake: this Mac's settings keep it: Qualified"),
                                     ("here", "here", "kept on this Mac: its settings keep it: Qualified"),
                                     (None, "there", None)):
            with self.subTest(keeper=keeper, source=source):
                self.empty()
                target = "here" if source == "there" else "there"
                self.give(source, [kept, other])
                for mac in ("here", "there"): self.devices(mac, {})
                path = keeper and self.keep(keeper, {kept[1]: "Qualified"})
                self.assertEqual(self.qk("--check")[0], 1)
                self.assertEqual(self.logged(source, "deletes.log"), [])
                status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                deletes = [f"simctl runtime delete {other[1]}"]
                if keeper:
                    self.assertIn(f"runtimes: iOS 27.2 (24Z5110a): {said}", output)
                    self.assertEqual((self.held(source), self.held(target)), (["iOS 27.2 (24Z5110a)"],) * 2)
                    path.unlink()
                else:  # the control
                    deletes.append(f"simctl runtime delete {kept[1]}")
                    self.assertEqual(self.held(source), [])
                self.assertEqual(sorted(self.logged(source, "deletes.log")), sorted(deletes))

    def test_a_pin_keeps_a_runtime_that_no_simulator_is_on(self):
        self.give("there", [self.OLD])
        self.devices("there", {})
        self.offer([self.OLD])
        with patch.object(apple_disk, "PINNED", [lambda: {self.OLD[1]: "named by a test pin"}]):
            status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("kept on fake: named by a test pin", output)
        self.assertEqual(self.logged("there", "deletes.log"), [])

    def test_settings_that_cannot_be_read_on_either_mac_change_no_runtime(self):
        for keeper, name in (("here", "this Mac"), ("there", "fake")):
            for text in ("{", '{"keepRuntimes": ["24Z5110a"]}'):
                with self.subTest(keeper=keeper, text=text):
                    self.empty()
                    for mac in ("here", "there"):
                        self.give(mac, [("iOS 27.2", "24Z5110a")] if mac == "here" else [("iOS 27.1", "24Z5111a")])
                        self.devices(mac, {})
                    path = self.keep(keeper, text)
                    status, output, error = self.qk()
                    self.assertEqual(status, 1, output + error)
                    self.assertIn(f"runtimes: nothing changes, since which runtimes {name} keeps is unknown", output)
                    self.assertIn(str(path), output)
                    for mac in ("here", "there"):
                        self.assertEqual(self.logged(mac, "deletes.log") + self.logged(mac, "downloads.log"), [])
                    # The delete itself reads the settings again, so one broken after the plan stops it too.
                    if keeper == "here":
                        self.assertIn("which runtimes this Mac keeps is unknown",
                                      runtime_host.delete_runtime(str(self.developer), "24Z5110a"))
                    path.unlink()

    def test_check_says_what_it_would_do_and_changes_nothing(self):
        self.give("here", HERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        for runtime in ["iOS 26.5 (23F73)", "iOS 27.1 (24A94401)", "iOS 27.2 (24B5110a)", "iOS 27.2 (24B91011)"]:
            self.assertIn(f"runtimes: {runtime}, 0.0 GiB: would be downloaded on fake, which has ", output)
        self.assertIn("runtimes: iOS 27.0 (24A5423a), 0.0 GiB: would be downloaded on this Mac, which has ", output)
        self.assertIn("runtimes: 5 runtime(s) differ; `qk remote setup --runtimes` evens them out",
                      output)
        self.assertNotIn("downloading", output)
        self.assertEqual((self.held("here"), self.held("there")),
                         (sorted(f"{n} ({b})" for n, b in HERE_RUNTIMES), sorted(f"{n} ({b})" for n, b in THERE_RUNTIMES)))
        self.assertEqual(self.logged("here", "downloads.log") + self.logged("there", "downloads.log"), [])
        # Not even the lock is made.
        self.assertFalse((self.local / simulator_runtimes.LOCK_FOLDER).exists())

    def test_a_download_that_would_leave_too_little_free_space_is_refused_before_it_starts(self):
        self.give("here", [("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401")])
        self.give("there", THERE_RUNTIMES)
        with patch.object(simulator_runtimes, "RUNTIME_MARGIN", 1 << 62):
            status, output, error = self.qk("--check")
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: iOS 27.1 (24A94401), 0.0 GiB: would be refused on fake: ", output)
            status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        for runtime, mac in [("iOS 27.1 (24A94401)", "fake"), ("iOS 27.0 (24A5423a)", "this Mac")]:
            self.assertIn(f"runtimes: {runtime}, 0.0 GiB: refused on {mac}: ", output)
        self.assertIn("more would leave less than the 4294967296.0 GiB it must keep free; free space there, then run it "
                      "again", output)
        self.assertNotIn("downloading", output)
        self.assertIn("still differ", output)
        self.assertEqual(self.logged("here", "downloads.log") + self.logged("there", "downloads.log"), [])

    def test_a_runtime_apple_no_longer_offers_stays_on_one_mac_and_is_named(self):
        self.give("here", [("iOS 27.0", "24A5423a")])
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn("runtimes: fake: xcodebuild: error: no such runtime is offered", output)
        self.assertIn("runtimes: iOS 27.0 (24A5423a): xcodebuild exited 70 on fake. If Apple no longer offers this "
                      "build, move what uses it on this Mac to a runtime both Macs have", output)
        self.assertIn("still differ: only this Mac has iOS 27.0 (24A5423a)", output)
        self.assertEqual((self.held("here"), self.held("there")), (["iOS 27.0 (24A5423a)"], []))

    def test_another_xcode_another_run_or_other_setup_work_is_refused_before_anything_changes(self):
        self.give("here", [("iOS 27.1", "24A94401")])
        with self.subTest("xcode"):
            (self.runtimes / "there/version").write_text("Xcode 27.1\nBuild version 27A9275\n")
            status, output, error = self.qk()
            self.assertEqual(status, 1, output + error)
            self.assertIn(f"runtimes: the Xcode at {self.developer} is {XCODE} on this Mac and Xcode 27.1, Build version "
                          "27A9275 on fake; install this Mac's Xcode at that path there first", output)
            (self.runtimes / "there/version").unlink()
        with self.subTest("another run"):
            lock = simulator_runtimes.runtime_lock()
            try:
                status, output, error = self.qk()
            finally:
                os.close(lock)
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: another `qk remote setup --runtimes` is running on this Mac", output)
        with self.subTest("formulae"):
            status, output, error = self.qk("numpy")
            self.assertEqual(status, 2, output + error)
            self.assertIn("--runtimes evens out only the simulator runtimes", error)
        with self.subTest("unreachable"):
            with patch.dict(os.environ, {"FAKE_HOME": str(self.home / "missing")}):
                status, output, error = self.qk()
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: fake cannot be reached", output)
        self.assertEqual(self.held("there"), [])
        self.assertEqual(self.logged("there", "downloads.log"), [])


class RenamedFarmMacTests(unittest.TestCase):
    """Another Mac that macOS renamed is found again by the key known_hosts holds for its old name."""

    BROWSED = ["Browsing for _ssh._tcp.local.\n",
               "Timestamp     A/R    Flags  if Domain               Service Type         Instance Name\n",
               "11:02:14.905  Add        3  30 local.               _ssh._tcp.           Media’s MacBook Pro\n",
               "11:02:14.906  Add        3  14 local.               _ssh._tcp.           Media’s MacBook Pro\n",
               "11:02:14.907  Add        2  30 local.               _ssh._tcp.           Studio\n",
               # dns-sd pads an hour before 10 with a space (macOS 27.2, 2026-11-03).
               " 9:46:14.615  Add        2  15 local.               _ssh._tcp.           Mini\n"]

    def setUp(self):
        remote.RENAMED.clear()
        self.addCleanup(remote.RENAMED.clear)
        self.settings = {"hostname": "mac-3.local", "port": "22"}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(remote, "ssh_settings", side_effect=lambda host: dict(self.settings)))
        stack.enter_context(patch.object(offload_host, "mac_name", return_value="Here"))
        self.error = stack.enter_context(patch("sys.stderr", new_callable=StringIO))

    def test_advertised_resolves_each_browsed_mac_once(self):
        def watch(command, seconds, until=None):
            if command[1] == "-B": return self.BROWSED
            name = {"Media’s MacBook Pro": "Mac-4", "Studio": "Here", "Mini": "Mini"}[command[2]]
            return [f"11:02:22.628  x._ssh._tcp.local. can be reached at {name}.local.:22 (interface 30)\n"]
        with patch.object(remote, "watch", side_effect=watch) as watched:
            self.assertEqual(ADVERTISED(), [("mac-4.local", "22"), ("here.local", "22"), ("mini.local", "22")])
        # One instance seen on two interfaces is resolved once.
        self.assertEqual([call.args[0][2] for call in watched.call_args_list[1:]],
                         ["Media’s MacBook Pro", "Studio", "Mini"])
        with patch.object(remote, "watch", return_value=[]):
            self.assertEqual(ADVERTISED(), [])

    def test_watch_stops_the_command_at_its_line_or_its_time(self):
        started = time.monotonic()
        found = remote.watch([sys.executable, "-c", "import time\nprint('one', flush=True)\nprint('two', flush=True)\n"
                                                    "time.sleep(60)"], stretched(10), lambda line: line.startswith("two"))
        self.assertEqual(found, ["one\n", "two\n"])
        # Fixed: the 0.5 s limit is the behavior under test; only the ceiling on both watches stretches.
        self.assertEqual(remote.watch([sys.executable, "-c", "import time; time.sleep(60)"], 0.5), [])
        self.assertLess(time.monotonic() - started, stretched(10))
        self.assertEqual(remote.watch(["/nonexistent/dns-sd"], 1), [])

    def test_the_one_mac_presenting_the_old_key_is_the_farm_mac_under_its_new_name(self):
        names = [("here.local", "22"), ("mac-3.local", "22"), ("other.local", "22"), ("mac-4.local", "22"),
                 ("mac-5.local", "2222")]
        with patch.object(remote, "advertised", return_value=names), \
                patch.object(remote, "presents", side_effect=lambda host, name, alias: name == "mac-4.local") as asked:
            self.assertEqual(remote.rediscover("fake"), "mac-4.local")
        # Neither this Mac, the old name nor another port is asked, and each is asked for the old name's key.
        self.assertEqual([call.args for call in asked.call_args_list],
                         [("fake", "other.local", "mac-3.local"), ("fake", "mac-4.local", "mac-3.local")])
        self.assertEqual(remote.moved("fake"), ["-o", "HostName=mac-4.local", "-o", "HostKeyAlias=mac-3.local"])
        self.assertEqual(remote.moved("another"), [])
        self.assertIn("fake was renamed: mac-3.local no longer reaches it, and mac-4.local", self.error.getvalue())
        self.assertIn("set `HostName mac-4.local` under `Host fake`", self.error.getvalue())
        # Every connection of this process then goes there: ssh, git's ssh and the measurement.
        with patch.object(remote.subprocess, "run") as run:
            remote.ssh("fake", "true")
        self.assertEqual(run.call_args.args[0][len(remote.SSH):len(remote.SSH) + 5],
                         ["-o", "HostName=mac-4.local", "-o", "HostKeyAlias=mac-3.local", "fake"])
        with patch.object(remote.socket, "getaddrinfo", side_effect=OSError("no")):
            self.assertEqual(remote.connection("fake")["hostname"], "mac-4.local")

    def test_a_key_set_by_host_key_alias_is_the_one_asked_for(self):
        self.settings["hostkeyalias"] = "worker"
        with patch.object(remote, "advertised", return_value=[("mac-4.local", "22")]), \
                patch.object(remote, "presents", return_value=True) as asked:
            self.assertEqual(remote.rediscover("fake"), "mac-4.local")
        self.assertEqual(asked.call_args.args, ("fake", "mac-4.local", "worker"))

    def test_none_or_several_macs_presenting_the_key_leave_the_name_as_it_is(self):
        names = [("a.local", "22"), ("b.local", "22")]
        for presenting, said in [(set(), ""), ({"a.local", "b.local"}, "a.local, b.local all present its key")]:
            with self.subTest(presenting=presenting), patch.object(remote, "advertised", return_value=names), \
                    patch.object(remote, "presents", side_effect=lambda host, name, alias: name in presenting):
                self.assertIsNone(remote.rediscover("fake"))
                self.assertEqual(remote.RENAMED, {})
                self.assertIn(said, self.error.getvalue())
        # A name that is not multicast DNS is never searched for.
        self.settings["hostname"] = "mac.example.com"
        with patch.object(remote, "advertised") as browsed:
            self.assertIsNone(remote.rediscover("fake"))
        browsed.assert_not_called()

    def test_presents_asks_ssh_to_refuse_any_other_key_and_add_none(self):
        with patch.object(remote.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(remote.presents("fake", "mac-4.local", "mac-3.local"))
        command = run.call_args.args[0]
        for option in ["HostName=mac-4.local", "HostKeyAlias=mac-3.local", "StrictHostKeyChecking=yes",
                       "UpdateHostKeys=no", "CheckHostIP=no", f"ConnectTimeout={remote.REACH_TIMEOUT}"]:
            self.assertIn(option, command)
        # ssh takes the first value of an option, so the short timeout comes before SSH's own.
        self.assertLess(command.index(f"ConnectTimeout={remote.REACH_TIMEOUT}"),
                        command.index(f"ConnectTimeout={remote.CONNECT_TIMEOUT}"))
        self.assertEqual(command[-2:], ["fake", "true"])
        for outcome in [subprocess.CompletedProcess([], 255), subprocess.TimeoutExpired(["ssh"], 1), OSError("no")]:
            with self.subTest(outcome=outcome), patch.object(remote.subprocess, "run", side_effect=[outcome]):
                self.assertFalse(remote.presents("fake", "mac-4.local", "mac-3.local"))

    def test_the_check_before_a_dispatch_finds_a_renamed_farm_mac_and_only_on_a_failure_a_rename_explains(self):
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        other_key = remote.Misconfigured("ssh reached fake but could not log in: Host key verification failed.", "fix")
        refused = remote.Misconfigured("ssh reached fake but could not log in: Permission denied (publickey).", "fix")
        cases = [([away, None], "mac-4.local", None), ([other_key, None], "mac-4.local", None),
                 ([away], None, remote.Unreachable), ([other_key], None, remote.Misconfigured),
                 # A refused login and a working name are never taken for a rename.
                 ([refused], "unused", remote.Misconfigured), ([None], "unused", None)]
        for outcomes, found, kind in cases:
            with self.subTest(outcomes=outcomes, found=found), \
                    patch.object(remote, "check", side_effect=outcomes) as checked, \
                    patch.object(remote, "rediscover", return_value=found) as searched:
                if kind is None:
                    remote.reachable("fake")
                else:
                    with self.assertRaises(kind) as raised:
                        remote.reachable("fake")
                    self.assertIs(raised.exception, outcomes[0])
                self.assertEqual(checked.call_count, len(outcomes) if found != "unused" or kind is None else 1)
                self.assertEqual(searched.called, outcomes[0] in (away, other_key))

    def test_a_check_that_finds_no_rename_adds_nothing_to_the_verdict(self):
        """vocaro/queuekeeper#25: the search's empty result, "of the Macs offering ssh over Bonjour, other.local, none
        presents the key", was appended to the verdict, where it read as a diagnosis. The verdict is now ssh's alone."""
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        for names in ([("other.local", "22")], []):
            with self.subTest(names=names), patch.object(remote, "check", side_effect=[away]), \
                    patch.object(remote, "advertised", return_value=names) as browsed, \
                    patch.object(remote, "presents", return_value=False):
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                browsed.assert_called_once()
                self.assertIs(raised.exception, away)
                self.assertEqual(raised.exception.problem, away.problem)
                self.assertNotIn("Bonjour", self.error.getvalue())
                self.assertNotIn("presents", self.error.getvalue())

    def test_a_search_that_finds_macs_presenting_the_key_says_so_on_its_own_line(self):
        # The negative control: a search that finds a Mac presenting the key is reported, apart from the verdict.
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        names = [("a.local", "22"), ("b.local", "22")]
        with patch.object(remote, "check", side_effect=[away]), patch.object(remote, "advertised", return_value=names), \
                patch.object(remote, "presents", return_value=True):
            with self.assertRaises(remote.Unreachable) as raised:
                remote.reachable("fake")
        self.assertEqual(raised.exception.problem, away.problem)
        said = self.error.getvalue().splitlines()
        self.assertEqual(said, ["queuekeeper: mac-3.local does not reach fake, and a.local, b.local all present its key, "
                                "so queuekeeper chose none"])
        self.error.truncate(0)
        self.error.seek(0)
        with patch.object(remote, "check", side_effect=[away, None]), \
                patch.object(remote, "advertised", return_value=names[:1]), patch.object(remote, "presents", return_value=True):
            remote.reachable("fake")
        said = self.error.getvalue().splitlines()
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0].startswith("queuekeeper: fake was renamed: mac-3.local no longer reaches it, and a.local"))

    def test_a_probe_that_fails_after_an_address_answered_searches_for_no_rename(self):
        """vocaro/queuekeeper#25: a probe that timed out once said "of the Macs offering ssh over Bonjour, none-6.local,
        none presents the key", which read as a diagnosis and said nothing of why it failed. A name an address of
        which answered on its ssh port reaches a Mac, which no rename explains."""
        answered = {"hostname": "mac-3.local", "port": 22, "addressFamily": "any",
                    "addresses": [{"address": "10.0.0.112", "seconds": 0.001, "outcome": "connected"}]}
        timed_out = subprocess.TimeoutExpired(["ssh"], remote.REACH_SECONDS)
        refused = subprocess.CompletedProcess([], 255, "", "Connection closed by 10.0.0.112 port 22\n")
        for outcome in (timed_out, refused):
            with self.subTest(outcome=outcome), patch.object(remote, "connection", return_value=answered), \
                    patch.object(remote, "ssh", side_effect=[outcome]), \
                    patch.object(remote, "local_network_lost", return_value=None), \
                    patch.object(remote, "advertised", return_value=[("none-6.local", "22")]) as browsed:
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                browsed.assert_not_called()
                self.assertNotIn("Bonjour", raised.exception.problem)
        # The negative controls: another key from an address that answered, and no address answering, are searched for.
        other_key = subprocess.CompletedProcess([], 255, "", "Host key verification failed.\n")
        silent = {**answered, "addresses": [{"address": "10.0.0.112", "seconds": 3.0, "outcome": "timed out"}]}
        for found, outcomes, kind in ((answered, [other_key], remote.Misconfigured), (silent, [], remote.Unreachable)):
            with self.subTest(kind=kind.__name__), patch.object(remote, "connection", return_value=found), \
                    patch.object(remote, "ssh", side_effect=outcomes), \
                    patch.object(remote, "local_network_lost", return_value=None), \
                    patch.object(remote, "advertised", return_value=[("none-6.local", "22")]) as browsed, \
                    patch.object(remote, "presents", return_value=False):
                with self.assertRaises(kind) as raised:
                    remote.reachable("fake")
                browsed.assert_called_once()
                self.assertNotIn("Bonjour", raised.exception.problem)

    def test_every_connection_finds_a_renamed_farm_mac_not_only_the_check_before_a_dispatch(self):
        # A foreground lane's preparing connection and `qk remote foreground` reach another Mac by ssh(),
        # which on 2026-11-03 said "wake worker" of a Mac renamed from -4 to -5.
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-3.local: "
                                                              "nodename nor servname provided, or not known\n")
        other_key = subprocess.CompletedProcess([], 255, "", "Host key verification failed.\n")
        answered = subprocess.CompletedProcess([], 0, '{"foreground": true}\n', "")
        for failure in [unresolved, other_key]:
            remote.RENAMED.clear()
            with self.subTest(failure=failure.stderr), \
                    patch.object(remote.subprocess, "run", side_effect=[failure, answered]) as run, \
                    patch.object(remote, "advertised", return_value=[("mac-4.local", "22")]), \
                    patch.object(remote, "presents", return_value=True):
                self.assertEqual(remote.ask("fake", {"foreground": True}), {"foreground": True})
                self.assertEqual(run.call_count, 2)
                self.assertIn("HostName=mac-4.local", run.call_args.args[0])
                self.assertNotIn("HostName=mac-4.local", run.call_args_list[0].args[0])
        self.assertIn("fake was renamed", self.error.getvalue())

    def test_a_connection_that_finds_no_rename_fails_at_once_with_ssh_s_own_words(self):
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-3.local: x\n")
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]) as run, \
                patch.object(remote, "advertised", return_value=[("other.local", "22")]), \
                patch.object(remote, "presents", return_value=False):
            with self.assertRaises(remote.Misconfigured) as raised:
                remote.ask("fake", {"foreground": True})
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("Bonjour", raised.exception.problem)
        self.assertNotIn("presents", raised.exception.problem)

    def test_a_connection_searches_only_on_failures_a_rename_explains(self):
        failures = [subprocess.CompletedProcess([], 255, "", "fake: Permission denied (publickey).\n"),
                    subprocess.CompletedProcess([], 255, "", "ssh: connect to host mac-3.local port 22: "
                                                             "Operation timed out\n"),
                    subprocess.CompletedProcess([], 1, "", "ssh: Could not resolve hostname mac-3.local: x\n"),
                    # Words not captured cannot be read.
                    subprocess.CompletedProcess([], 255, None, None)]
        for failure in failures:
            with self.subTest(failure=failure), patch.object(remote.subprocess, "run", side_effect=[failure]) as run, \
                    patch.object(remote, "rediscover") as searched:
                self.assertIs(remote.ssh("fake", "true", capture_output=True, text=True), failure)
            searched.assert_not_called()
            self.assertEqual(run.call_count, 1)
        # Another Mac already found renamed in this process is not searched for again.
        remote.RENAMED["fake"] = {"from": "mac-3.local", "to": "mac-4.local", "keyAlias": "mac-3.local"}
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-4.local: x\n")
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]), \
                patch.object(remote, "rediscover") as searched:
            remote.ssh("fake", "true", capture_output=True, text=True)
        searched.assert_not_called()
        # Nor is one whose search finds nothing asked twice.
        remote.RENAMED.clear()
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]) as run, \
                patch.object(remote, "rediscover", return_value=None) as searched:
            self.assertIs(remote.ssh("fake", "true", capture_output=True, text=True), unresolved)
        self.assertEqual((searched.call_count, run.call_count), (1, 1))

    def test_a_mac_that_gave_no_answer_costs_one_connect_timeout_in_a_command_that_asks_to_remember_it(self):
        """Doctor read each Mac of the farm several times, each a 10 s timeout on one that is away (vocaro/queuekeeper#207)."""
        timed_out = subprocess.CompletedProcess([], 255, "", "ssh: connect to host away port 22: Operation timed out\n")
        answered = subprocess.CompletedProcess([], 0, "ok\n", "")
        with patch.object(remote, "UNANSWERED", None):
            with patch.object(remote.subprocess, "run", side_effect=[timed_out, timed_out]) as run:
                for _ in range(2): remote.ssh("away", "true", capture_output=True, text=True)
            self.assertEqual(run.call_count, 2, "an ordinary process asks a Mac again each time")
            remote.remember_unanswered()
            with patch.object(remote.subprocess, "run", side_effect=[timed_out, answered]) as run:
                first = remote.ssh("away", "true", capture_output=True, text=True)
                again = remote.ssh("away", "true", capture_output=True, text=True)
                other = remote.ssh("other", "true", capture_output=True, text=True)
            self.assertIs(first, timed_out)
            self.assertEqual(run.call_count, 2, "away was not asked again, and another Mac still is")
            self.assertEqual(again.returncode, 255)
            self.assertIn("connect to host away port 22", again.stderr)
            self.assertIs(other, answered)
            # A refused login proves the Mac answered, so it is asked again.
            refused = subprocess.CompletedProcess([], 255, "", "fake: Permission denied (publickey).\n")
            with patch.object(remote.subprocess, "run", side_effect=[refused, answered]) as run:
                remote.ssh("near", "true", capture_output=True, text=True)
                self.assertIs(remote.ssh("near", "true", capture_output=True, text=True), answered)
            self.assertEqual(run.call_count, 2)


class SharedOriginTests(unittest.TestCase):
    """Placement preserves a usable shared origin across checkout slots (historical issue 78, #345)."""

    def test_a_local_url_is_told_from_a_network_one(self):
        for url in ["/Users/someone/Development/queuekeeper", "../example-project", "example-project",
                    "file:///Users/someone/Development/queuekeeper", "FILE:///tmp/kit", "./a:b"]:
            self.assertTrue(offload_host.local_url(url), url)
        for url in [remote.UPSTREAM, "http://example.com/kit.git", "ssh://git@github.com/vocaro/queuekeeper.git",
                    "git://example.com/kit.git", "git@github.com:vocaro/queuekeeper.git", "worker:kit.git"]:
            self.assertFalse(offload_host.local_url(url), url)

    def test_place_refuses_a_path_origin_and_leaves_the_shared_one(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source"
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            (source / "README.md").write_text("kit\n")
            commit = commit_all(source)
            repository = base / "example-project.git"
            subprocess.run(["git", "clone", "-q", "--bare", str(source), str(repository)], check=True)
            git(repository, "config", "remote.origin.url", remote.UPSTREAM)
            with self.assertRaises(offload_host.Refusal) as refused:
                offload_host.place(repository, base / "0/example-project", commit, "refs/heads/main",
                                   "/Users/someone/Development/queuekeeper")
            self.assertIn("a path on the sending Mac", str(refused.exception))
            self.assertIn(remote.UPSTREAM, refused.exception.fix)
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), remote.UPSTREAM)
            self.assertFalse((base / "0").exists())
            # The positive control: a URL is written, and the commit placed.
            fork = "https://example.com/fork/example-project.git"
            offload_host.place(repository, base / "0/example-project", commit, "refs/heads/main", fork)
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), fork)
            self.assertEqual(git(base / "0/example-project", "rev-parse", "HEAD"), commit)


    def test_concurrent_placements_set_the_same_shared_origin_once(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, repository = base / "source", base / "example-project.git"
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            (source / "README.md").write_text("kit\n")
            commit = commit_all(source)
            subprocess.run(["git", "clone", "-q", "--bare", str(source), str(repository)], check=True)
            git(repository, "config", "--remove-section", "remote.origin")
            checkouts = [base / str(index) / "example-project" for index in range(2)]
            refs = [f"refs/dispatch/{index}" for index in range(2)]
            for ref in refs:
                git(repository, "update-ref", ref, commit)

            writing, second_reached = threading.Event(), threading.Event()
            config_lock = repository / "config.lock"
            real_git, real_flock = offload_host.git, fcntl.flock
            writes = []

            def run_git(*arguments, cwd=None, env=None):
                if arguments[2:4] != ("config", "remote.origin.url"):
                    return real_git(*arguments, cwd=cwd, env=env)
                writes.append(arguments[-1])
                if writing.is_set():
                    # Without the placement lock, the second writer meets Git's live config lock.
                    try:
                        return real_git(*arguments, cwd=cwd)
                    finally:
                        second_reached.set()
                config_lock.touch(exist_ok=False)
                writing.set()
                try:
                    self.assertTrue(second_reached.wait(stretched(30)))
                finally:
                    config_lock.unlink()
                return real_git(*arguments, cwd=cwd)

            def flock(descriptor, operation):
                if writing.is_set():
                    second_reached.set()
                return real_flock(descriptor, operation)

            with patch.object(offload_host, "git", run_git), patch.object(fcntl, "flock", flock), \
                    ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(offload_host.place, repository, checkouts[0], commit, refs[0], remote.UPSTREAM)
                self.assertTrue(writing.wait(stretched(30)))
                second = workers.submit(offload_host.place, repository, checkouts[1], commit, refs[1], remote.UPSTREAM)
                first.result(timeout=stretched(60))
                second.result(timeout=stretched(60))

            self.assertEqual(writes, [remote.UPSTREAM])
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), remote.UPSTREAM)
            for checkout in checkouts:
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), commit)


class SharedNameTests(unittest.TestCase):
    """Projects whose folders have one name share a repository on another Mac, never an origin
    (vocaro/queuekeeper#677)."""

    ORIGIN = "https://example.com/first/tool.git"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.repository = self.base / "tool.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.repository)], check=True)
        self.first, self.second = self.project("first"), self.project("second")

    def project(self, name):
        """A project's checkout with a history of its own."""
        folder = self.base / name / "tool"
        folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
        (folder / "README.md").write_text(f"{name}\n")
        commit_all(folder)
        return folder

    def place(self, project, slot, origin):
        """Send project's commit and place it in slot; return what was said."""
        commit = git(project, "rev-parse", "HEAD")
        ref = f"{remote.REF}{commit}"
        git(project, "push", "-q", str(self.repository), f"{commit}:{ref}")
        with patch.object(offload_host, "say") as said:
            offload_host.place(self.repository, self.base / str(slot) / "tool", commit, ref, origin)
        return " ".join(call.args[0] for call in said.call_args_list)

    def origin(self):
        return git(self.repository, "config", "--get", "remote.origin.url")

    def test_checkout_hooks_decline_automatic_open_only_during_placement(self):
        hooks = self.base / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        host_isolation.executable(hook, '#!/bin/sh\necho "$QUEUEKEEPER_UNITY_OPEN" >> "$0.log"\n')
        for repository in (self.repository, self.first):
            git(repository, "config", "core.hooksPath", str(hooks))
        with patch.dict(os.environ, QUEUEKEEPER_UNITY_OPEN="1"):
            git(self.first, "checkout", "--detach", "HEAD")
            self.place(self.first, 0, self.ORIGIN)
            (self.first / "Script.cs").write_text("// snapshot\n")
            commit_all(self.first)
            self.place(self.first, 0, self.ORIGIN)
            tree = remote.add_worktree(self.first, self.base / "sent", "HEAD")
            remote.remove_worktree(*tree)
            git(self.first, "checkout", "--detach", "HEAD")
        self.assertEqual((hooks / "post-checkout.log").read_text().splitlines(), ["1", "0", "0", "0", "1"])

    def test_another_project_is_refused_and_the_origin_stays(self):
        self.assertEqual(self.place(self.first, 0, self.ORIGIN), "")
        for origin in ("https://example.com/second/tool.git", None):
            with self.subTest(origin=origin):
                with self.assertRaises(offload_host.OtherProject) as refused:
                    self.place(self.second, 1, origin)
                self.assertIn(f"another project of the same folder name, whose origin is {self.ORIGIN}",
                              str(refused.exception))
                self.assertIn("qk admit --here", refused.exception.fix)
                self.assertFalse(refused.exception.busy)
                self.assertEqual(self.origin(), self.ORIGIN)
                # Neither a checkout nor the ref the push brought is left.
                self.assertFalse((self.base / "1").exists())
                self.assertEqual(git(self.repository, "for-each-ref", "--format=%(refname)", remote.REF), "")
        # The first project's work goes on, from another checkout of it with no origin of its own too.
        for slot, origin in ((0, self.ORIGIN), (1, None)): self.assertEqual(self.place(self.first, slot, origin), "")

    def test_the_first_project_is_still_told_once_its_checkout_is_gone(self):
        self.place(self.first, 0, self.ORIGIN)
        shutil.rmtree(self.base / "0")
        with self.assertRaises(offload_host.OtherProject) as refused:
            self.place(self.second, 0, "https://example.com/second/tool.git")
        self.assertTrue(str(refused.exception).endswith("; none of its checkouts is left there"), refused.exception)
        self.assertEqual(self.origin(), self.ORIGIN)

    def test_an_origin_an_earlier_toolkit_wrote_is_told_by_the_checkouts(self):
        self.place(self.first, 0, self.ORIGIN)
        git(self.repository, "update-ref", "-d", offload_host.ORIGIN_PROJECT)
        with self.assertRaises(offload_host.OtherProject):
            self.place(self.second, 1, "https://example.com/second/tool.git")
        self.assertEqual(self.origin(), self.ORIGIN)

    def test_a_refusal_names_the_other_project_s_checkouts_and_clearing_them_ends_it(self):
        self.place(self.first, 0, self.ORIGIN)
        self.place(self.first, 1, self.ORIGIN)
        shutil.rmtree(self.base / "1")  # Git calls it prunable, so nothing of the project is there.
        # A checkout of the project sent is no reason to refuse it, and is not named.
        commit = git(self.second, "rev-parse", "HEAD")
        git(self.second, "push", "-q", str(self.repository), f"{commit}:refs/heads/second")
        git(self.repository, "worktree", "add", "-q", "--detach", str(self.base / "2/tool"), commit)
        theirs = (self.base / "0/tool").resolve()
        origin = "https://example.com/second/tool.git"
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                if not recorded: git(self.repository, "update-ref", "-d", offload_host.ORIGIN_PROJECT)
                with self.assertRaises(offload_host.OtherProject) as refused: self.place(self.second, 3, origin)
                self.assertTrue(str(refused.exception).endswith(
                    f"; its checkouts there: {theirs} at {git(self.first, 'rev-parse', 'HEAD')[:12]}"),
                    refused.exception)
        # What the user guide says to do about a copy that is only a leftover.
        git(self.repository, "worktree", "remove", str(theirs))
        self.assertIn(f"is now {origin}, in place of {self.ORIGIN}", self.place(self.second, 3, origin))
        self.assertEqual(self.origin(), origin)

    def test_a_project_s_own_new_origin_replaces_the_old_one_and_is_said(self):
        self.place(self.first, 0, self.ORIGIN)
        (self.first / "README.md").write_text("moved\n")
        commit_all(self.first)
        moved = "https://example.com/elsewhere/tool.git"
        self.assertIn(f"is now {moved}, in place of {self.ORIGIN}", self.place(self.first, 1, moved))
        self.assertEqual(self.origin(), moved)
        # Another spelling of one origin is no other origin.
        self.assertEqual(self.place(self.first, 1, "ssh://git@Example.com/elsewhere/tool"), "")

    def test_an_origin_is_compared_by_what_it_names(self):
        same = ["https://github.com/o/r.git", "https://github.com/o/r/", "https://me@GitHub.com/o/r",
                "ssh://git@github.com/o/r.git", "git@github.com:o/r.git"]
        self.assertEqual({offload_host.origin_key(url) for url in same}, {("github.com", "o/r")})
        for url in ["https://github.com/o/other.git", "https://example.com/o/r.git", "https://github.com:8443/o/r"]:
            self.assertNotEqual(offload_host.origin_key(url), ("github.com", "o/r"), url)


class ToolkitUpdateTests(unittest.TestCase):
    """offload_host.update_toolkit, which keeps another Mac's own toolkit checkout at origin/main when it can
    and leaves it otherwise, saying why, over a home that is a temporary directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / "home"
        self.origin, self.seed, self.checkout = toolkit_clone(self.base, self.home)
        self.start = git(self.checkout, "rev-parse", "HEAD")

    def tearDown(self):
        self.temp.cleanup()

    def update(self, **request):
        # The update's 40 s deadline and its fetch's 25 s ran out under the gate's load on 2026-11-07, and ps had
        # what was left of them (#251); they stretch with load here, as the tests' other bounds do.
        with patch.object(offload_host, "UPDATE_FETCH_SECONDS", stretched(offload_host.UPDATE_FETCH_SECONDS)):
            return offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT, "root": remote.ROOT, **request},
                                               home=self.home, seconds=stretched(offload_host.UPDATE_SECONDS))

    def head(self):
        return git(self.checkout, "rev-parse", "HEAD")

    def test_configured_checkout_directory_is_used_for_policy_refresh(self):
        directory = self.home / "shared checkouts"
        directory.mkdir()
        moved = directory / "queuekeeper"
        self.checkout.rename(moved)
        with patch.dict(os.environ, {offload_host.CHECKOUTS_VARIABLE: str(directory)}):
            found = self.update()
        self.assertEqual(found["checkout"], str(moved))
        self.assertNotEqual(found["state"], "missing")

    def test_relative_checkout_directory_is_refused(self):
        with patch.dict(os.environ, {offload_host.CHECKOUTS_VARIABLE: "relative"}):
            with self.assertRaisesRegex(ValueError, "must be an absolute path"):
                offload_host.checkout_directory(self.home)

    def test_a_clean_checkout_on_main_behind_origin_is_fast_forwarded_and_then_current(self):
        land(self.seed, "one.txt")
        tip = land(self.seed, "two.txt")
        found = self.update()
        self.assertEqual((found["state"], found["head"], found["to"], found["behind"]), ("updated", self.start, tip, 2),
                         found)
        self.assertEqual(self.head(), tip)
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(self.update()["state"], "current")
        line, owner = remote.toolkit_line("fake", found)
        self.assertFalse(owner)
        self.assertEqual(line, f"updated fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT} from {self.start[:12]} "
                               f"to {tip[:12]}, 2 commits of origin/main")
        self.assertEqual(remote.toolkit_line("fake", self.update()), (None, False))

    def test_a_commit_the_sender_names_that_the_checkout_holds_spares_the_fetch(self):
        git(self.checkout, "remote", "set-url", "origin", str(self.base / "nowhere.git"))
        found = self.update(want=self.start)
        self.assertEqual((found["state"], found["fetched"]), ("current", False), found)
        # The negative control: a commit it lacks fetches, and here the fetch fails.
        tip = land(self.seed)
        found = self.update(want=tip)
        self.assertEqual(found["state"], "failed", found)
        self.assertIn("fetching origin's main failed", found["reason"])
        self.assertEqual(self.head(), self.start)

    def test_changed_staged_or_untracked_paths_leave_it_as_it_is_and_ignored_ones_do_not(self):
        land(self.seed)
        (self.checkout / "README.md").write_text("the owner's edit\n")
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertEqual(found["reason"], "it has 1 changed or untracked path: README.md")
        self.assertEqual((self.head(), (self.checkout / "README.md").read_text()), (self.start, "the owner's edit\n"))
        line, owner = remote.toolkit_line("fake", found)
        self.assertTrue(owner)
        self.assertIn(f"left fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT} at {self.start[:12]} as it is: "
                      "it has 1 changed or untracked path: README.md", line)
        self.assertIn("the owner decides", line)
        git(self.checkout, "add", "README.md")
        self.assertEqual(self.update()["reason"], "it has 1 changed or untracked path: README.md")
        git(self.checkout, "reset", "-q", "--hard")
        (self.checkout / "notes.txt").write_text("the owner's notes\n")
        self.assertEqual(self.update()["reason"], "it has 1 changed or untracked path: notes.txt")
        self.assertEqual(self.head(), self.start)
        # The positive control: an ignored file stays, and the checkout moves.
        (self.checkout / ".git/info/exclude").write_text("notes.txt\n")
        self.assertEqual(self.update()["state"], "updated")
        self.assertEqual((self.checkout / "notes.txt").read_text(), "the owner's notes\n")

    def test_a_process_running_from_it_leaves_it_as_it_is_and_one_tied_only_to_its_root_does_not(self):
        land(self.seed)
        (self.checkout / "src").mkdir()
        nap = [sys.executable, "-c", "import time; time.sleep(300)"]
        def running(*arguments, cwd):
            child = subprocess.Popen([*nap, *arguments], cwd=cwd)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            return child
        working = running(cwd=self.checkout / "src")
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertIn(f"a process runs from it: PID {working.pid}, working in ", found["reason"])
        working.kill()
        working.wait()
        naming = running(str(self.checkout / "README.md"), cwd=self.base)
        found = self.update()
        self.assertIn(f"PID {naming.pid}, naming {self.checkout / 'README.md'}", found.get("reason", ""), found)
        naming.kill()
        naming.wait()
        self.assertEqual(self.head(), self.start)
        # The positive control: a process at the checkout itself, naming only it, as a session names its project
        # root, runs nothing from its tree; nor does one in a worktree inside it.
        git(self.checkout, "worktree", "add", "-q", "--detach", str(self.checkout / ".claude/worktrees/session"))
        running(str(self.checkout), cwd=self.checkout)
        running(cwd=self.checkout / ".claude/worktrees/session")
        (self.checkout / ".git/info/exclude").write_text(".claude/\n")
        found = self.update()
        self.assertEqual(found["state"], "updated", found)

    def test_its_process_listing_keeps_a_floor_when_the_deadline_is_nearly_spent(self):
        # Under the gate's load the git steps used nearly all of the deadline, and ps given 1 s listed nothing (#221).
        floor = offload_host.UPDATE_LISTING_SECONDS
        self.assertEqual(offload_host.listing_budget(100.0, now=99.5), floor)
        self.assertEqual(offload_host.listing_budget(100.0, now=100.5), floor)
        self.assertEqual(offload_host.listing_budget(100.0, now=60.0), 40.0)  # control: more left than the floor

    def test_a_ps_that_did_not_finish_is_told_apart_from_one_that_listed_nothing(self):
        land(self.seed)
        asked = []
        def listed(output):
            def run(command, timeout=60):
                asked.append((command[0], timeout))
                return output if command[0] == "ps" else ""
            return run
        for output, reason in [(None, "ps did not finish within"), ("", "ps listed no processes, so what runs")]:
            asked.clear()
            with self.subTest(output=output):
                found = offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT, "root": remote.ROOT},
                                                    home=self.home, listed=listed(output),
                                                    seconds=stretched(offload_host.UPDATE_SECONDS))
                self.assertEqual(found["state"], "failed", found)
                self.assertTrue(found["reason"].startswith(reason), found)
                self.assertGreaterEqual(asked[0][1], offload_host.UPDATE_LISTING_SECONDS)
        self.assertEqual(self.head(), self.start)

    def test_another_branch_or_a_detached_head_leaves_it_as_it_is(self):
        land(self.seed)
        git(self.checkout, "checkout", "-q", "-b", "experiment")
        found = self.update()
        self.assertEqual((found["state"], found["reason"]), ("left", "it is on branch experiment, not main"), found)
        git(self.checkout, "checkout", "-q", "--detach", "main")
        found = self.update()
        self.assertEqual((found["state"], found["reason"]),
                         ("left", f"its HEAD is detached at {self.start[:12]}, not on main"), found)
        self.assertEqual(self.head(), self.start)
        self.assertEqual(git(self.checkout, "rev-parse", "experiment"), self.start)

    def test_a_checkout_at_a_release_tag_stays_there_and_says_nothing(self):
        """A Mac installed from a release keeps its tag until the owner checks out the next (vocaro/queuekeeper#351)."""
        git(self.checkout, "tag", "v1.0.0")
        git(self.checkout, "checkout", "-q", "--detach", "v1.0.0")
        land(self.seed)
        found = self.update()
        self.assertEqual((found["state"], found["tag"]), ("release", "v1.0.0"), found)
        self.assertEqual(self.head(), self.start)
        self.assertEqual(remote.toolkit_line("mini", found), (None, False))

    def test_commits_origin_lacks_leave_it_as_it_is_diverged_or_not(self):
        (self.checkout / "local.txt").write_text("local\n")
        local = commit_all(self.checkout)
        found = self.update()
        self.assertEqual((found["state"], found["reason"]), ("left", "it has 1 commit that origin/main lacks"), found)
        land(self.seed)
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertEqual(found["reason"], "it has 1 commit that origin/main lacks and lacks 1 of origin/main's, so the "
                                          "two have diverged")
        self.assertEqual(self.head(), local)

    def test_an_origin_that_cannot_be_reached_leaves_it_as_it_is(self):
        land(self.seed)
        git(self.checkout, "remote", "set-url", "origin", str(self.base / "nowhere.git"))
        found = self.update()
        self.assertEqual(found["state"], "failed", found)
        self.assertIn("fetching origin's main failed, so it stays at", found["reason"])
        self.assertIn("`git fetch", found["reason"])
        self.assertEqual(self.head(), self.start)
        self.assertTrue(remote.toolkit_line("fake", found)[1])

    def test_a_force_pushed_main_is_fetched_and_followed_not_refused_silently(self):
        """A quiet fetch of a diverged remote-tracking ref exited 1 with no words (vocaro/queuekeeper#527)."""
        land(self.seed, "one.txt")
        self.assertEqual(self.update()["state"], "updated")
        git(self.seed, "reset", "-q", "--hard", "HEAD~1")
        (self.seed / "other.txt").write_text("other\n")
        tip = commit_all(self.seed)
        git(self.seed, "push", "-q", "--force", "origin", "main")
        found = self.update()
        self.assertNotEqual(found["state"], "failed", found)
        self.assertEqual(found.get("upstream"), tip, found)

    def test_a_fetch_that_exits_1_without_a_word_says_so_and_names_the_revision_it_stays_at(self):
        land(self.seed)
        real = subprocess.Popen

        def popen(command, *args, **keywords):
            if "fetch" in command:
                return real(["sh", "-c", "exit 1"], *args, **keywords)
            return real(command, *args, **keywords)

        with patch.object(offload_host.subprocess, "Popen", popen):
            found = self.update()
        self.assertEqual(found["state"], "failed", found)
        self.assertIn(f"stays at {self.start[:12]}", found["reason"])
        self.assertIn("exited 1: no output", found["reason"])
        self.assertEqual(self.head(), self.start)

    def test_a_fetch_that_hangs_ends_at_the_deadline_with_what_it_started(self):
        land(self.seed)
        hang = self.base / "hang"
        marker = self.base / "hang.pid"
        hang.write_text(f"#!/bin/sh\necho $$ > {shlex.quote(str(marker))}\nexec sleep 300\n")
        host_isolation.executable(hang)
        git(self.checkout, "remote", "set-url", "origin", "ssh://example.invalid/kit.git")
        # The deadline is the behavior under test, and each is held to it, its ceiling stretching with load. Under
        # load the update's earlier git steps and git's own start can use all of 2 s before the fetch starts the
        # stand-in, which then has nothing to show stopped (vocaro/queuekeeper#182); so a deadline that ended
        # before it started is tried again, doubled.
        for seconds in (2, 4, 8, 16):
            marker.unlink(missing_ok=True)
            began = time.monotonic()
            with patch.dict(os.environ, {"GIT_SSH_COMMAND": str(hang)}):
                found = offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT}, home=self.home,
                                                    seconds=seconds)
            self.assertLess(time.monotonic() - began, seconds + stretched(13))
            self.assertEqual(found["state"], "failed", found)
            self.assertEqual(self.head(), self.start)
            # Its pid, once written whole: a stand-in stopped between making the file and writing it shows nothing.
            written = marker.read_text().strip() if marker.exists() else ""
            if written: break
        self.assertTrue(written, f"the fetch never started its ssh in {seconds} s: {found}")
        self.assertIn("`git fetch` did not finish in", found["reason"])
        # What git started for the fetch was stopped with it.
        pid = int(written)
        deadline = time.monotonic() + stretched(5)
        while time.monotonic() < deadline:
            try: os.kill(pid, 0)
            except ProcessLookupError: break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError): os.kill(pid, 0)

    def test_a_missing_checkout_and_a_held_lock_are_said_and_change_nothing(self):
        shutil.rmtree(self.checkout)
        found = self.update()
        self.assertEqual((found["state"], found["reason"]),
                         ("missing", f"there is no git checkout at ~/{offload_host.TOOLKIT_CHECKOUT}"), found)
        self.assertTrue(remote.toolkit_line("fake", found)[1])
        # A folder left with no .git, as moved evidence leaves one, says how to make it a checkout (#461).
        self.checkout.mkdir()
        (self.checkout / "evidence.txt").write_text("keep")
        found = self.update()
        self.assertEqual(found["state"], "missing", found)
        self.assertIn("exists but holds no .git", found["reason"])
        self.assertIn("git init -b main", found["reason"])
        self.assertEqual([path.name for path in self.checkout.iterdir()], ["evidence.txt"])
        shutil.rmtree(self.checkout)
        self.origin, self.seed, self.checkout = toolkit_clone(self.base / "again", self.home)
        land(self.seed)
        lock = self.home / remote.ROOT / offload_host.UPDATE_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            found = self.update()
        self.assertEqual(found["state"], "busy", found)
        self.assertEqual(remote.toolkit_line("fake", found), (None, False))
        self.assertEqual(self.update()["state"], "updated")

    def test_an_update_that_raises_still_lets_the_census_answer(self):
        with patch.object(offload_host, "update_toolkit", side_effect=RuntimeError("broken")), \
                patch.object(offload_host, "leftovers", return_value={"leftovers": [], "unchecked": []}):
            found = offload_host.answer({"leftovers": remote.ROOT, "toolkitCheckout": {"path": "x"}})
        self.assertEqual(found["leftovers"], [])
        self.assertEqual(found["toolkitCheckout"], {"state": "failed", "path": "x", "reason": "RuntimeError: broken"})

    def test_the_request_names_this_macs_origin_main_unless_told_to_fetch(self):
        request = remote.update_request()
        self.assertEqual((request["path"], request["root"]), (offload_host.TOOLKIT_CHECKOUT, remote.ROOT))
        expected = subprocess.run(["git", "-C", str(config.TOOLKIT_ROOT), "rev-parse", "--verify", "--quiet",
                                   "refs/remotes/origin/main^{commit}"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(request.get("want"), expected or None)
        self.assertNotIn("want", remote.update_request(want=False))


class GateHostPoolTests(unittest.TestCase):
    def test_the_macs_work_is_offered_to_are_the_farm_s_that_take_work_now(self):
        with farm_fixture.only():
            self.assertEqual((remote.configured(), farm.destinations()), (None, ()))
        with farm_fixture.only("studio"):
            self.assertEqual((remote.configured(), farm.destinations()), ("studio", ("studio",)))
        with farm_fixture.only("studio", farm_fixture.mac("mini", state="paused"), "rented"):
            self.assertEqual((remote.configured(), farm.destinations()), ("studio", ("studio", "rented")))
        # A paused first Mac leaves the next the one a plain offer goes to.
        with farm_fixture.only(farm_fixture.mac("studio", state="paused"), "mini"):
            self.assertEqual((remote.configured(), farm.destinations()), ("mini", ("mini",)))

    def test_a_mac_has_room_in_a_slot_beyond_the_guaranteed_ones_when_its_admission_would_open_one(self):
        # On every Mac, whatever the farm holds (vocaro/queuekeeper#211): until then only on another Mac of several.
        capacity = {"slots": 1, "slotsMax": 2, "busy": [0], "cpuBusy": 10, "busyLimit": 70,
                    "sinceAdmission": 15, "settle": 5, "memory": 1}
        for mac in ("gate-03", "this Mac"):
            self.assertIsNone(remote.spare(capacity, mac))
            self.assertIn("whole-host lane", remote.spare(capacity, mac, whole_host=True))
        refused = {"every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1)": {"busy": [0, 1]},
                   "gate-03 is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=70%) and admitted work runs there, "
                   "so it takes no more": {"cpuBusy": 80},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and the CPU busy share of gate-03, which "
                   "HEAVY_BUSY_LIMIT=70% (gate-03's limit) bounds, is unavailable": {"cpuBusy": None},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and the CPU of gate-03 does not yet show "
                   "the job admitted 2s ago, within HEAVY_SETTLE_SECONDS=5": {"sinceAdmission": 2},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and on gate-03 memory pressure is level 2 "
                   "(warning), not 1 (normal)": {"memory": 2}}
        for expected, changed in refused.items():
            with self.subTest(changed=changed):
                self.assertEqual(remote.spare({**capacity, **changed}, "gate-03"), expected)

    def test_headroom_is_a_macs_limit_less_its_busy_share_and_the_most_comes_first(self):
        self.assertEqual(remote.headroom({"cpuBusy": 40.0, "busyLimit": 90.0}), 50.0)
        self.assertEqual(remote.headroom({"cpuBusy": 40.0, "busyLimit": 70}), 30.0)
        self.assertEqual(remote.headroom({"cpuBusy": 93.4, "busyLimit": 90.0}), -3.4)
        for unread in ({"busyLimit": 90.0}, {"cpuBusy": None, "busyLimit": 90.0}, {"cpuBusy": True, "busyLimit": 90.0},
                       {"cpuBusy": 10.0}):
            self.assertIsNone(remote.headroom(unread))
        # The most first; equals in the farm's order, this Mac after the Macs the farm lists; an unread CPU last.
        candidates = [(30.0, 0, "studio", "studio"), (None, 1, "mini", "mini"), (50.0, 2, "rented", "rented"),
                      (-5.0, 3, "old", "old"), (50.0, 4, None, "this Mac")]
        ordered = sorted(candidates, key=remote.most_headroom)
        self.assertEqual([name for *_rest, name in ordered], ["rented", "this Mac", "studio", "old", "mini"])
        self.assertEqual(remote.headroom_words(ordered),
                         "rented has the most headroom of the Macs with spare capacity, 50 points under its CPU limit: "
                         "this Mac 50 points under its CPU limit, studio 30 points under its CPU limit, old 5 points "
                         "over its CPU limit, mini its CPU unread")

    def test_a_later_mac_takes_the_gate_and_preparation_stays_with_its_mac(self):
        attempts = []

        def send(host, sent):
            attempts.append((host, dict(sent)))
            sent["prepared"] = host
            if host == "gate-03": raise remote.Busy("another gate took the slot")
            return 5  # a real failing verdict must stop placement

        offer = remote.Offer("gate", "run here", send, whole_host=True, queue_gate=True,
                             hosts=("worker", "gate-03", "gate-04", "unused"))
        free = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 70}
        busy = {**free, "wholeHost": ["another gate"]}
        with patch.object(remote, "reachable") as reachable, \
                patch.object(remote, "capacity_there", side_effect=[busy, free, busy, busy, busy, free, free, busy]), \
                patch.object(remote.offload_host, "capacity", return_value=free), \
                contextlib.redirect_stderr(StringIO()):
            # Every Mac is read before one is chosen. No reading gives a busy share, so the farm's order decides
            # among the Macs with room, and this Mac, which has room too, comes after the Macs the farm lists.
            self.assertEqual(offer.make(), "worker is running a whole-host lane: another gate; "
                             "gate-04 is running a whole-host lane: another gate; "
                             "unused is running a whole-host lane: another gate; another gate took the slot")
            self.assertEqual(offer.again(), 5)
        self.assertEqual(attempts, [("gate-03", {}), ("gate-03", {"prepared": "gate-03"}), ("gate-04", {})])
        self.assertEqual(reachable.call_count, 8)

    def test_an_offer_scoped_to_the_third_mac_keeps_that_scope_when_retried(self):
        # This Mac and occupied run the paired checks. The candidate's scope omits both, even if the farm
        # subsequently lists another Mac. A declined or unreachable spare gives no permission to widen it.
        away = remote.Unreachable("spare could not be reached", "wake it")
        with farm_fixture.only("occupied", "spare", "newly-added"), \
                patch.object(remote.farm, "destinations") as destinations, \
                patch.object(remote, "reachable", side_effect=[None, away, None]) as reachable, \
                patch.object(remote, "capacity_there", return_value={}), \
                patch.object(remote.offload_host, "capacity") as local_capacity, \
                patch.object(remote, "execute", side_effect=[remote.Busy("its slots are busy"), 0]) as execute, \
                contextlib.redirect_stderr(StringIO()):
            offer = remote.first(".", {}, "gate", [], None, fallback=False, queue_gate=True, hosts=("spare",))
            self.assertEqual(offer.status, resources.BUSY)
            self.assertIsNone(offer.again())
            self.assertEqual(offer.again(), 0)

        destinations.assert_not_called()
        local_capacity.assert_not_called()
        self.assertEqual([call.args[0] for call in reachable.call_args_list], ["spare"] * 3)
        self.assertEqual([call.args[2] for call in execute.call_args_list], ["spare"] * 2)

    def test_a_lost_dispatch_or_bad_configuration_never_starts_another_copy(self):
        free = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 70}
        for error in (remote.Lost("run may still be alive"), remote.Misconfigured("bad Xcode", "match Xcode")):
            with self.subTest(error=type(error).__name__), patch.object(remote, "reachable") as reachable, \
                    patch.object(remote, "capacity_there", return_value=free), \
                    patch.object(remote.offload_host, "capacity", return_value=free), \
                    patch.object(remote, "execute", side_effect=error), \
                    farm_fixture.only("gate-03", "gate-04"), contextlib.redirect_stderr(StringIO()):
                if isinstance(error, remote.Lost):
                    with self.assertRaises(remote.Lost):
                        remote.first(".", {}, "gate", [], None, queue_gate=True, exclude="gate-03")
                else:
                    offer = remote.first(".", {}, "gate", [], None, queue_gate=True, exclude="gate-03")
                    self.assertEqual(offer.status, remote.MISCONFIGURED)
                reachable.assert_called_once_with("gate-04")

    def test_an_offload_only_gate_stays_off_both_the_workstation_and_the_excluded_mac(self):
        with farm_fixture.only("occupied", "spare"), patch.object(remote, "reachable") as reachable, \
                patch.object(remote, "capacity_there", return_value={}), \
                patch.object(remote.offload_host, "capacity") as here, \
                patch.object(remote, "execute", side_effect=remote.Busy("the spare Mac did not admit it")) as execute, \
                contextlib.redirect_stderr(StringIO()):
            offer = remote.first(".", {}, "gate", [], None, fallback=False, queue_gate=True, exclude="occupied")
            self.assertEqual(offer.status, resources.BUSY)
        here.assert_not_called()
        reachable.assert_called_once_with("spare")
        self.assertEqual(execute.call_args.args[2], "spare")


class MacSettingsPlacementTests(unittest.TestCase):
    """A Mac's own settings say which kinds of work it takes and which labels it has, and a lane says which labels it
    needs (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): placement passes over a Mac that does not take
    the work, this Mac as any other, and never waits for it."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}
    FILE = "/Users/builder/Library/Application Support/queuekeeper/mac-settings.json"

    def reading(self, labels=(), **takes):
        return {**self.FREE, "takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False, **takes},
                "takesSet": sorted(takes), "labels": sorted(labels), "settingsFile": self.FILE}

    def offer(self, taken, **need):
        def send(host, sent):
            taken.append(host)
            return 0
        return remote.Offer("gate", "`qk run --here gate`", send, **need)

    def test_a_mac_declines_the_kinds_of_work_its_settings_say_it_takes_none_of(self):
        whence = f", by its settings ({self.FILE})"
        cases = [({"whole_host": True}, "wholeHost", f"studio takes no whole-host gates{whence}"),
                 ({"exclusive": True}, "exclusive", f"studio takes no exclusive work{whence}"),
                 ({"model": True}, "model", f"studio takes no model runs{whence}"),
                 ({"foreground": True}, "foreground", f"studio takes no foreground work{whence}")]
        for need, kind, expected in cases:
            with self.subTest(kind=kind):
                declined = remote.unfit(self.reading(**{kind: False}), "studio", **need)
                self.assertEqual(declined, expected)
                self.assertIsInstance(declined, remote.Unfit)
                # The test of room says the same, before anything else it reads, and takes the work it does take.
                room = {key: value for key, value in need.items() if key != "foreground"}
                if room:
                    self.assertEqual(remote.spare({**self.reading(**{kind: False}), "busy": [0, 1, 2]}, "studio", **room),
                                     expected)
                self.assertIsNone(remote.unfit(self.reading(**{kind: True}), "studio", **need))
                # Work of another kind is none of that setting's.
                self.assertIsNone(remote.unfit(self.reading(**{kind: False}), "studio"))
        # Exclusive work is no whole-host gate, though it takes the whole host.
        self.assertIsNone(remote.unfit(self.reading(wholeHost=False), "studio", whole_host=True, exclusive=True))
        # A reading that says nothing of what its Mac takes, as an older toolkit's, declines nothing.
        for older in (self.FREE, {**self.FREE, "takes": None, "labels": None}, {**self.FREE, "takes": {"wholeHost": None}}):
            self.assertIsNone(remote.unfit(older, "studio", whole_host=True, model=True, foreground=True))
            self.assertIsNone(remote.spare(older, "studio", whole_host=True, model=True))

    def test_a_mac_takes_a_lane_only_with_every_label_the_lane_needs(self):
        has = self.reading(labels=["apple-m5-max", "unity-license"])
        self.assertIsNone(remote.unfit(has, "studio", labels=("unity-license",)))
        self.assertIsNone(remote.unfit(has, "studio", labels=("unity-license", "apple-m5-max")))
        self.assertEqual(remote.unfit(has, "studio", labels=("unity-license", "ios-device")),
                         "studio lacks the label ios-device that the work needs (its labels: apple-m5-max, unity-license, "
                         f"by its settings ({self.FILE}))")
        self.assertEqual(remote.spare(self.reading(), "this Mac", labels=("a", "b")),
                         f"this Mac lacks the labels a, b that the work needs (its labels: none, by its settings ({self.FILE}))")
        # An older toolkit's reading has no labels, so it has none a lane needs.
        self.assertEqual(remote.unfit(self.FREE, "studio", labels=("a",)),
                         "studio lacks the label a that the work needs (its labels: none, by its settings)")

    def test_what_a_lane_needs_is_its_kind_and_the_labels_of_its_group(self):
        lanes = {"suite": {"command": ["x"], "labels": ["gpu"]}, "model": {"command": ["x"], "model": True},
                 "screen": {"command": ["x"], "foreground": True, "labels": ["gpu", "display"]},
                 "all": {"parallel": ["suite", "screen"], "labels": ["license"]}}
        self.assertEqual(remote.lane_needs(lanes, "suite"), {"model": False, "labels": ("gpu",), "foreground": False, "width": 0})
        self.assertEqual(remote.lane_needs(lanes, "model"), {"model": True, "labels": (), "foreground": False, "width": 0})
        self.assertEqual(remote.lane_needs(lanes, "screen"), {"model": False, "labels": ("gpu", "display"), "foreground": True, "width": 0})
        self.assertEqual(remote.lane_needs({"wide": {"command": ["x"], "width": 3}}, "wide")["width"], 3)
        self.assertEqual(remote.lane_needs(lanes, "all")["labels"], ("license", "gpu", "display"))

    def test_a_mac_that_declines_the_work_is_passed_over_and_holds_no_place_for_it(self):
        readings = {"mini": self.reading(wholeHost=False), "studio": self.reading()}
        taken, here = [], {**self.reading(), "busy": [0]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]), \
                patch.object(remote.offload_host, "capacity", return_value=here), \
                patch("sys.stderr", new_callable=StringIO):
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), 0)
            self.assertEqual((taken, offered.host), (["studio"], "studio"))
            self.assertEqual(list(offered.unfit), ["mini"])
            # Busy, the Mac that takes it is waited for, and the one that declines it never is: not offered the
            # lane when no Mac has room, and given no place in its queue.
            readings["studio"] = {**self.reading(), "busy": [1]}
            waiting = self.offer(taken, whole_host=True)
            self.assertEqual(waiting.make(), 0)
            self.assertEqual(taken, ["studio", "studio"])
            waiting.place, waiting.label = resources.Place(), "Example gate"
            self.assertEqual(remote.places_for(waiting, False).hosts, ("studio",))
            # Ordinary work is none of that setting's, and goes to the Mac first in the farm's order.
            ordinary = self.offer(taken)
            self.assertEqual(ordinary.make(), 0)
            self.assertEqual((taken[-1], ordinary.unfit), ("mini", {}))

    def test_this_mac_is_judged_by_its_settings_as_every_other_is(self):
        there, here, taken = self.reading(wholeHost=False), self.reading(), []
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=there), \
                patch.object(remote.offload_host, "capacity", side_effect=lambda **options: here), \
                patch("sys.stderr", new_callable=StringIO) as said:
            # The farm's Mac declines the lane and this Mac takes it: it goes to this Mac's queue, with room or not.
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), f"mini takes no whole-host gates, by its settings ({self.FILE})")
            here = {**self.reading(), "busy": [0]}
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(),
                             f"mini takes no whole-host gates, by its settings ({self.FILE}); a whole-host lane needs "
                             "every guaranteed slot of this Mac (HEAVY_SLOTS=3) free, and 1 is busy")
            self.assertIsNotNone(offered.busy)
            self.assertEqual(taken, [])
            # No Mac takes it: nothing runs anywhere, and it stops for whoever sets what the Macs take.
            here = self.reading(wholeHost=False)
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), remote.MISCONFIGURED)
            self.assertIsNone(offered.busy)
        self.assertEqual(taken, [])
        self.assertIn(f"queuekeeper: gate not run: no Mac takes gate: mini takes no whole-host gates, by its settings "
                      f"({self.FILE}); this Mac takes no whole-host gates, by its settings ({self.FILE})", said.getvalue())
        self.assertIn("queuekeeper: to fix it, have a Mac take it, in its mac-settings.json", said.getvalue())

    def test_work_that_never_runs_here_stops_when_no_other_mac_takes_it(self):
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=self.reading(labels=["a"])), \
                patch.object(remote.offload_host, "capacity", return_value=self.reading(labels=["b"])), \
                patch("sys.stderr", new_callable=StringIO):
            taken = []
            offered = self.offer(taken, labels=("b",), hosts=("mini", "studio"))
            self.assertEqual(offered.make(fallback=False), remote.MISCONFIGURED)
            self.assertEqual(taken, [])

    def test_a_lane_that_waits_on_one_mac_waits_only_on_one_that_takes_it(self):
        readings = {"mini": {**self.reading(model=False), "busy": [0]}, "studio": {**self.reading(), "busy": [0, 1, 2]},
                    "rented": self.reading(labels=["gpu"])}
        with patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]):
            lane = {"command": ["x"], "model": True}
            # The first with room, else the first that takes it, and never one that declines it.
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented"), lane), "rented")
            self.assertEqual(remote.waiting_host(("mini", "studio"), lane), "studio")
            with self.assertRaisesRegex(remote.Declined, "no Mac takes it: mini takes no model runs, by its settings"):
                remote.waiting_host(("mini",), lane)
            self.assertEqual(remote.waiting_host(("mini", "rented"), {"command": ["x"]}, ("gpu",)), "rented")
            with self.assertRaisesRegex(remote.Declined, "no Mac takes it: mini lacks the label gpu .*; studio lacks the label gpu"):
                remote.waiting_host(("mini", "studio"), {"command": ["x"]}, ("gpu",))
        # One Mac, and a lane that needs nothing of it: it is the one, unread, as before.
        with patch.object(remote, "reachable") as reached, patch.object(remote, "capacity_there") as read:
            self.assertEqual(remote.waiting_host(("mini",), {"command": ["x"]}), "mini")
            self.assertEqual(remote.waiting_host(("mini",)), "mini")
            reached.assert_not_called()
            read.assert_not_called()

    def test_foreground_work_goes_only_to_the_macs_whose_own_settings_take_it(self):
        """The foreground mark alone, on any Mac: until vocaro/queuekeeper#211 the farm's own file marked a Mac, and
        while it marked none its first Mac took foreground work."""
        said = lambda value: self.reading(foreground=value)
        unsaid = self.reading()
        marked = {**farm_fixture.mac("studio"), "foreground": True}
        cases = [
            # No Mac's settings say so: none takes it, the farm's first no more than one an earlier toolkit marked.
            ((farm_fixture.mac("mini"), farm_fixture.mac("studio")), {"mini": unsaid, "studio": unsaid}, ()),
            ((farm_fixture.mac("mini"), marked), {"mini": unsaid, "studio": unsaid}, ()),
            # A Mac's own word is the whole of it, in the farm's order.
            ((farm_fixture.mac("mini"), marked), {"mini": said(True), "studio": said(False)}, ("mini",)),
            ((farm_fixture.mac("mini"), farm_fixture.mac("studio")), {"mini": said(True), "studio": said(True)},
             ("mini", "studio")),
            # A reading that says nothing of what its Mac takes, as an older toolkit's, is no word that it does.
            ((farm_fixture.mac("mini"),), {"mini": self.FREE}, ()),
        ]
        for macs, readings, expected in cases:
            with self.subTest(expected=expected), farm_fixture.only(*macs), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]):
                self.assertEqual(remote.foreground_hosts(), expected)
        # A companion already gates on the only foreground Mac; a paired lane cannot be sent to it.
        with farm_fixture.only("mini"), patch.object(remote, "reachable") as reached:
            self.assertEqual(remote.foreground_lane(".", {}, "screen", [], None, exclude="mini"), resources.BUSY)
            reached.assert_not_called()
        # A Mac that cannot be reached now is none, since a lane could not be sent to it either; the lane then says
        # why that Mac could not be asked, and what a session can do meanwhile, not that no Mac is marked.
        gone = remote.Unreachable("mini cannot be reached: Host is down", "wake mini")
        with farm_fixture.only("mini"), patch.object(remote, "reachable", side_effect=gone):
            away = []
            self.assertEqual((remote.foreground_hosts(away), away), ((), [gone]))
            with self.assertRaisesRegex(remote.Unreachable, "Host is down; to fix it, wake mini; or ask the owner for a "
                                                            "window on this Mac's foreground"):
                remote.foreground_lane(".", {}, "screen", [], None)
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=unsaid), \
                self.assertRaisesRegex(ValueError, "screen takes a Mac's screen, and no Mac of the farm takes foreground "
                                                   "work, by its own settings \\(mac-settings.json\\): mark one with "
                                                   "`qk farm foreground NAME`"):
            remote.foreground_lane(".", {}, "screen", [], None)
        # A foreground lane a Mac offers on goes only to Macs that take foreground work, as any kind does.
        self.assertEqual(remote.unfit(unsaid, "studio", foreground=True),
                         f"studio takes no foreground work, by its settings ({self.FILE})")
        self.assertIsNone(remote.unfit(said(True), "studio", foreground=True))


class FanOutTests(unittest.TestCase):
    """Any work, not a queue gate alone, is offered to each of the farm's Macs in order (Offer.attempt)."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}

    def offer(self, taken, **need):
        def send(host, sent):
            taken.append(host)
            return 0
        return remote.Offer("gate", "`qk run --here gate`", send, **need)

    def test_a_whole_host_lane_goes_at_once_to_an_idle_third_mac_behind_a_lightly_loaded_second(self):
        """This Mac full, the second with one slot busy, which a whole-host lane needs free, the third idle: the
        lane starts on the third and waits for neither of the others."""
        readings = {"mini": {**self.FREE, "busy": [0]}, "studio": self.FREE}
        taken, here = [], {**self.FREE, "busy": [0, 1, 2]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]), \
                patch.object(remote.offload_host, "capacity", return_value=here) as local, \
                contextlib.redirect_stderr(StringIO()):
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), 0)
            # The negative control: ordinary work, which a free guaranteed slot serves, goes to another Mac.
            self.assertEqual(self.offer(taken).make(), 0)
        self.assertEqual((taken, offered.host), (["studio", "mini"], "studio"))
        # This Mac is a candidate as each of them is, so it was read for each offer, and had no room.
        self.assertEqual(local.call_count, 2)

    def test_a_mac_that_declines_or_is_away_is_passed_over_for_the_next(self):
        away = remote.Unreachable("mini cannot be reached", "wake it")
        taken = []

        def send(host, sent):
            if host == "studio": raise remote.Busy("every checkout is in use")
            taken.append(host)
            return 0
        with farm_fixture.only("mini", "studio", "rented"), \
                patch.object(remote, "reachable", side_effect=lambda host: (_ for _ in ()).throw(away) if host == "mini" else None), \
                patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch.object(remote.offload_host, "capacity", return_value=self.FREE), contextlib.redirect_stderr(StringIO()):
            offered = remote.Offer("the command", "`qk admit --here`", send)
            self.assertEqual(offered.make(), 0)
        self.assertEqual((taken, offered.host), (["rented"], "rented"))

    def test_with_no_spare_capacity_anywhere_the_first_mac_reached_is_asked_first_and_named(self):
        full, taken = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}, []
        with farm_fixture.only(farm_fixture.mac("mini.local", "mini"), "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=full), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(self.offer(taken).make(), 0)
            said = error.getvalue()
            # While this Mac has spare capacity, nothing is offered and the work goes to this Mac's queue.
            with patch.object(remote.offload_host, "capacity", return_value=self.FREE):
                offered = self.offer(taken)
                offered.make()
        self.assertEqual(taken, ["mini.local"])
        self.assertIn("no Mac has spare capacity for gate now (every guaranteed slot of mini is busy", said)
        self.assertIn("mini asked first", said)
        self.assertEqual(offered.status, "every guaranteed slot of mini is busy (HEAVY_SLOTS=3); "
                                         "every guaranteed slot of studio is busy (HEAVY_SLOTS=3)")
        self.assertEqual(offered.busy, offered.status)

    def test_this_mac_is_judged_for_room_as_every_other_mac_is(self):
        """One test of room (vocaro/queuekeeper#211, steps 2 and 3). A slot beyond the guaranteed ones, where
        admission would take one, counts as room; it counted on the others of a farm of several and never on this
        Mac, which was read as full and the work offered to a Mac with nothing free."""
        beyond = {**self.FREE, "busy": [0, 1, 2], "cpuBusy": 10.0, "sinceAdmission": 60.0, "settle": 30.0, "memory": 1}
        full = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}
        taken = []
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=beyond), \
                patch("sys.stderr", new_callable=StringIO) as error:
            offered = self.offer(taken)
            offered.make()
        # This Mac has room, so the work goes to its queue and nothing is offered.
        self.assertEqual(taken, [])
        self.assertEqual(offered.busy, "every guaranteed slot of mini is busy (HEAVY_SLOTS=3); "
                                       "every guaranteed slot of studio is busy (HEAVY_SLOTS=3)")
        self.assertIn("trying gate on this Mac", error.getvalue())
        # The same reading is room on another Mac of the same farm, as it was.
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: beyond if host == "studio" else full), \
                patch.object(remote.offload_host, "capacity", return_value=full), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(self.offer(taken).make(), 0)
        self.assertEqual(taken, ["studio"])
        # Whatever withholds that slot from admission withholds it here too, on this Mac as on another.
        for changed in ({"cpuBusy": 80.0}, {"sinceAdmission": 2.0}, {"memory": 2}, {"busy": [0, 1, 2, 3, 4, 5]}):
            with self.subTest(changed=changed), farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", return_value=full), \
                    patch.object(remote.offload_host, "capacity", return_value={**beyond, **changed}), \
                    patch("sys.stderr", new_callable=StringIO) as error:
                taken.clear()
                self.assertEqual(self.offer(taken).make(), 0)
                self.assertEqual(taken, ["mini"])
                self.assertIn("no Mac has spare capacity for gate now", error.getvalue())
        # With one other Mac the test is the same one: whichever Mac has such a slot has room.
        for here, there, expected in ((full, beyond, ["mini"]), (beyond, full, [])):
            with self.subTest(here=here["busy"]), farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", return_value=there), \
                    patch.object(remote.offload_host, "capacity", return_value=here), contextlib.redirect_stderr(StringIO()):
                taken.clear()
                self.offer(taken).make()
                self.assertEqual(taken, expected)

    def test_a_retry_reads_this_mac_for_room_as_it_reads_the_others(self):
        lanes = {"unit": {"command": ["true"], "resource": "heavy"}}
        beyond = {**self.FREE, "busy": [0, 1, 2], "cpuBusy": 10.0, "sinceAdmission": 60.0, "settle": 30.0, "memory": 1}
        full = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=beyond):
            macs, why = remote.retry_macs(("mini", "studio"), lanes, "unit")
            self.assertEqual(macs, [None])
            self.assertIn("this Mac, the one with spare capacity for unit", why)
            # One other Mac: the same test.
            macs, why = remote.retry_macs(("mini",), lanes, "unit")
            self.assertEqual(macs, [None])
            self.assertIn("this Mac, the one with spare capacity for unit: every guaranteed slot of mini is busy", why)
        with farm_fixture.only("mini"), patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=full):
            macs, why = remote.retry_macs(("mini",), lanes, "unit")
            self.assertEqual(macs, ["mini", None])
            self.assertIn("every guaranteed slot of this Mac is busy (HEAVY_SLOTS=3)", why)

    def test_work_that_runs_on_no_other_mac_waits_on_the_first_with_room_else_the_first_reached(self):
        away = remote.Unreachable("mini cannot be reached", "wake it")
        full = {**self.FREE, "busy": [0, 1, 2]}
        reach = lambda host: (_ for _ in ()).throw(away) if host == "mini" else None
        heavy = {"command": ["true"], "resource": "heavy"}
        with patch.object(remote, "reachable", side_effect=reach), \
                patch.object(remote, "capacity_there", side_effect=lambda host: full if host == "studio" else self.FREE):
            # One Mac is asked nothing: the work goes there, and its failure says why if it cannot.
            self.assertEqual(remote.waiting_host(("mini",), heavy), "mini")
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented"), heavy), "rented")
            self.assertEqual(remote.waiting_host(("mini", "studio"), heavy), "studio")
            # A foreground lane, whose wait is for the screen, takes the first Mac reached.
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented")), "studio")
        with patch.object(remote, "reachable", side_effect=away):
            self.assertEqual(remote.waiting_host(("mini", "studio"), heavy), "mini")

    def test_a_retry_names_the_first_mac_with_room_and_else_this_mac_or_each_that_might_take_it(self):
        lanes = {"gate": {"command": ["true"], "resource": "heavy", "wholeHost": True}}
        busy, away = {**self.FREE, "busy": [0]}, remote.Unreachable("mini is asleep", "wake it")
        def read(readings): return lambda host: (_ for _ in ()).throw(readings[host]) if isinstance(readings[host], Exception) else readings[host]
        with farm_fixture.only(farm_fixture.mac("studio.local", "studio"), "mini", "rented"):
            hosts = ("studio.local", "mini", "rented")
            with patch.object(remote, "capacity_there", side_effect=read({"studio.local": busy, "mini": away, "rented": self.FREE})), \
                    patch.object(remote.offload_host, "capacity", return_value=busy):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, ["rented"])
                self.assertTrue(why.startswith("rented, the one with spare capacity for gate: a whole-host lane needs "
                                               "every guaranteed slot of studio (HEAVY_SLOTS=3) free"), why)
                self.assertIn("a whole-host lane needs every guaranteed slot of this Mac (HEAVY_SLOTS=3) free", why)
            # Of the Macs with room, this Mac among them, the one with the most headroom under its own limit.
            under = lambda busy, limit: {**self.FREE, "cpuBusy": busy, "busyLimit": limit}
            several = read({"studio.local": under(60.0, 90), "mini": away, "rented": under(85.0, 90)})
            for here, chosen, said in ((under(30.0, 70), None, "this Mac, where gate would go: this Mac has the most "
                                        "headroom of the Macs with spare capacity, 40 points under its CPU limit: "
                                        "studio 30 points under its CPU limit, rented 5 points under its CPU limit"),
                                       (under(45.0, 70), "studio.local", "studio, where gate would go: studio has the "
                                        "most headroom of the Macs with spare capacity, 30 points under its CPU limit: "
                                        "this Mac 25 points under its CPU limit, rented 5 points under its CPU limit"),
                                       # Equal headroom: the Mac the farm lists comes before this Mac.
                                       (under(40.0, 70), "studio.local", "studio, where gate would go: studio has the "
                                        "most headroom of the Macs with spare capacity, 30 points under its CPU limit: "
                                        "this Mac 30 points under its CPU limit, rented 5 points under its CPU limit")):
                with self.subTest(here=here["cpuBusy"]), patch.object(remote, "capacity_there", side_effect=several), \
                        patch.object(remote.offload_host, "capacity", return_value=here):
                    self.assertEqual(remote.retry_macs(hosts, lanes, "gate"), ([chosen], said))
            loaded = read({"studio.local": busy, "mini": away, "rented": busy})
            with patch.object(remote, "capacity_there", side_effect=loaded), \
                    patch.object(remote.offload_host, "capacity", return_value=self.FREE):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, [None])
                self.assertIn("this Mac, the one with spare capacity for gate: a whole-host lane needs every guaranteed "
                              "slot of studio (HEAVY_SLOTS=3) free", why)
                self.assertIn("mini's capacity cannot be read: mini is asleep", why)
            with patch.object(remote, "capacity_there", side_effect=loaded), \
                    patch.object(remote.offload_host, "capacity", return_value=busy):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, ["studio.local", "rented", None])
                self.assertIn("whichever Mac admits gate first, since none has spare capacity for it", why)
                self.assertTrue(why.endswith("so each must settle"), why)
            # One Mac, given as it was before the farm could have more.
            with patch.object(remote, "capacity_there", side_effect=away):
                self.assertEqual(remote.retry_macs("mini", lanes, "gate"),
                                 ([None], "this Mac, since mini's capacity cannot be read: mini is asleep"))

    def test_macs_that_are_all_away_are_one_unreachable_farm(self):
        def away(host): raise remote.Unreachable(f"{host} cannot be reached", "wake it")
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, sent: 0)
        offered.hosts, offered.choosing = ("mini", "studio"), True
        with patch.object(remote, "reachable", side_effect=away), self.assertRaises(remote.Unreachable) as raised:
            offered.attempt()
        self.assertEqual(raised.exception.problem, "mini cannot be reached; studio cannot be reached")


class OfferAgainTests(unittest.TestCase):
    def test_repeated_declines_send_one_stable_request_age_and_release_the_context(self):
        seen = []
        def decline(host, sent):
            seen.append(resources.request_started())
            raise remote.Busy("all checkout slots are busy")
        offered = remote.Offer("work", "", decline)
        with farm_fixture.only("fake"), \
                patch.object(remote, "reachable"), contextlib.redirect_stderr(StringIO()):
            offered.make(fallback=False)
            offered.again()
            offered.again()
        self.assertEqual(seen, [offered.started] * 3)
        self.assertIsNone(resources._request_started.get())

    def test_remote_capacity_carries_elapsed_age_instead_of_the_dispatchers_wall_clock(self):
        reading = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 75}
        with resources.request_order(time.time() - 60), \
                patch.object(remote, "ask", return_value=reading) as ask:
            self.assertEqual(remote.capacity_there("fake"), reading)
        request = ask.call_args.args[1]
        self.assertGreaterEqual(request["requestAge"], 60)
        self.assertLess(request["requestAge"], 65)
        with patch.object(remote.offload_host, "capacity", return_value=reading) as capacity, \
                patch.object(remote.offload_host.time, "time", return_value=1000):
            self.assertEqual(remote.offload_host.answer({"capacity": True, "requestAge": 60}), reading)
        capacity.assert_called_once_with(diagnostic=False, before=940)
        with patch.object(remote, "ask", return_value=reading) as ask:
            remote.capacity_there("fake", started=940)
        self.assertEqual(ask.call_args.args[1], {"capacity": True, "requestStarted": 940})
        with patch.object(remote.offload_host, "capacity", return_value=reading) as capacity:
            remote.offload_host.answer({"capacity": True, "requestStarted": 940, "requestAge": 1})
        capacity.assert_called_once_with(diagnostic=False, before=940)

    """While the Macs are busy, another Mac that cannot be reached at one offer is asked at the next."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}

    def offer(self):
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, sent: 0)
        offered.hosts, offered.host, offered.busy = ("fake",), "fake", "every checkout is in use"
        return offered

    def test_a_farm_mac_away_at_one_offer_is_asked_again_and_runs_the_work_once_back(self):
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname fake.local", "wake it")
        offered = self.offer()
        with patch.object(remote, "reachable", side_effect=[away, away, None]), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertIsNone(offered.again())
            # One offer that could not reach it does not make it unreachable (vocaro/queuekeeper#25).
            self.assertEqual((offered.away, offered.failed, offered.reprobe()), (None, 1, remote.REPROBE_WAIT))
            self.assertIsNone(offered.again())
            self.assertEqual((offered.busy, offered.away, offered.status),
                             ("every checkout is in use", away.problem, away.problem))
            self.assertEqual((offered.probes()["failed"], offered.reprobe()), (2, remote.REPROBE_WAIT_MAX))
            self.assertEqual(offered.again(), 0)
        self.assertEqual(error.getvalue().count("after 2 offers in a row could not reach it"), 1, error.getvalue())
        self.assertEqual((offered.busy, offered.away, offered.probes()), (None, None, None))

    def test_a_request_waiting_here_is_offered_to_a_farm_mac_that_was_away_when_it_began_and_is_reachable_later(self):
        """vocaro/queuekeeper#535: the placement is not once at request time. A request that began while the other Mac
        could not be reached waits in this Mac's queue and is offered to that Mac again, keeping its arrival."""
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname fake.local", "wake it")
        sent, waits, probes = [], [], []
        def send(host, kept):
            sent.append((host, resources.request_started()))
            return 0
        def admit(seconds):
            # This Mac's queue is full: nothing admits the request, whatever the bound.
            waits.append(seconds)
            return None
        def probe(host):
            probes.append(host)
            # Away for the first offer and the two after it, reachable from the fourth probe on.
            if len(probes) <= 3: raise away
        offered = remote.Offer("gate", "`qk run --here gate`", send, hosts=("fake",))
        with farm_fixture.only("fake"), patch.object(remote, "reachable", side_effect=probe), \
                patch("sys.stderr", new_callable=StringIO) as error:
            offered.make()
            # This Mac's capacity is not read here: the offers alone are under test.
            offered.choosing = False
            self.assertEqual((offered.busy, sent), (away.problem, []))
            self.assertEqual(remote.overflow(offered, admit, timeout=600), 0)
        # Each wait here is bounded by the time to the next probe, never the request's whole timeout.
        self.assertTrue(waits and all(seconds <= remote.REPROBE_WAIT_MAX for seconds in waits), waits)
        self.assertEqual(len(probes), 4, probes)
        # It went to the returned Mac once, with the arrival it had when it began.
        self.assertEqual(sent, [("fake", offered.started)])
        self.assertIn("is asked again within", error.getvalue())

    def test_a_whole_host_request_keeps_no_place_on_the_away_mac_and_takes_one_again_once_it_is_reached(self):
        """vocaro/queuekeeper#535: a whole-host lane waiting here holds a place in another Mac's queue only while a
        probe reaches that Mac; the offers go on whichever way the places stand."""
        away = remote.Unreachable("fake cannot be reached: it is asleep", "wake it")
        held = []
        class Stub:
            def __init__(self, *arguments, **keywords): held.append(("made", arguments[0]))
            def hold(self, skip=()): held.append(("hold", frozenset(skip)))
            def leave(self): held.append(("leave",))
            @contextlib.contextmanager
            def offering(self): yield
        probes = []
        def probe(host):
            probes.append(host)
            if len(probes) <= 3: raise away
            if len(probes) == 4: raise remote.Loaded("fake has no spare capacity")
        sent = []
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, kept: sent.append(host) or 0,
                               hosts=("fake",), whole_host=True)
        offered.place = resources.Place()
        offered.label = "gate"
        with farm_fixture.only("fake"), patch.object(remote, "reachable", side_effect=probe), \
                patch.object(remote, "Places", Stub), patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch("sys.stderr", new_callable=StringIO):
            offered.make()
            offered.choosing = False
            try:
                self.assertEqual(remote.overflow(offered, lambda seconds: None, timeout=600), 0)
            finally:
                offered.place.leave()
        holds = [entry[1] for entry in held if entry[0] == "hold"]
        # Away: no place held there. Reached but full: a place is held, and the offers go on until it runs there.
        self.assertTrue(holds and holds[-1] == frozenset(), held)
        self.assertEqual(sent, ["fake"])

    def paused_offer(self, *hosts, **options):
        """An offer to hosts, made while each took work, and the hosts it is sent to."""
        sent = []
        def send(host, kept):
            sent.append(host)
            return 0
        return remote.Offer("gate", "`qk run --here gate`", send, hosts=hosts, **options), sent

    def test_a_mac_paused_during_the_wait_is_passed_over_and_the_work_goes_to_another(self):
        offered, sent = self.paused_offer("resting", "fake")
        offered.busy = "every checkout is in use"
        with farm_fixture.only("resting", "fake"), patch.object(remote, "reachable") as reached, \
                patch.object(remote, "capacity_there", return_value=self.FREE):
            farm.pause("resting", "going away")
            self.assertEqual(offered.again(), 0)
        self.assertEqual(sent, ["fake"])
        reached.assert_called_once_with("fake")

    def test_work_whose_only_farm_mac_is_paused_waits_for_this_mac_and_is_offered_there_again_once_resumed(self):
        offered, sent = self.paused_offer("fake")
        offered.busy, offered.choosing = "every checkout is in use", True
        full = {"slots": 1, "slotsMax": 1, "busy": [0], "busyLimit": 75}
        with farm_fixture.only("fake"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch.object(offload_host, "capacity", return_value=full):
            farm.pause("fake", "going away")
            self.assertIsNone(offered.again())
            self.assertEqual(sent, [])
            self.assertIn("fake is paused (going away", offered.busy)
            farm.resume("fake")
            self.assertEqual(offered.again(), 0)
        self.assertEqual(sent, ["fake"])

    def test_work_no_other_mac_can_run_comes_back_when_its_mac_is_paused(self):
        # It never runs on this Mac, and its one Mac is paused.
        offered, sent = self.paused_offer("fake")
        with farm_fixture.only("fake"), patch.object(remote, "reachable"):
            farm.pause("fake", "going away")
            with self.assertRaisesRegex(remote.Paused, "no other Mac can take it: fake is paused"): offered.attempt()
        # Another Mac takes work, but not this kind, by its settings: the refusal names both Macs.
        offered, more = self.paused_offer("resting", "fake", labels=("vm",))
        with farm_fixture.only("resting", "fake"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch.object(remote, "spare", return_value=remote.Unfit("fake lacks vm")):
            farm.pause("resting", "going away")
            with self.assertRaisesRegex(remote.Misconfigured, "resting is paused .*fake lacks vm"): offered.attempt()
        self.assertEqual((sent, more), ([], []))

    def test_a_mac_paused_while_the_macs_are_read_is_sent_nothing(self):
        offered, sent = self.paused_offer("fake")
        with farm_fixture.only("fake"), \
                patch.object(remote, "reachable", side_effect=lambda host: farm.pause("fake", "going away")), \
                self.assertRaises(remote.Paused):
            offered.attempt()
        self.assertEqual(sent, [])

    def test_a_place_on_a_paused_mac_is_given_up_while_the_others_are_kept(self):
        renewed, dropped = [], []
        places = remote.Places("gate", "0" * 32, "gate", time.time(), ("resting", "fake"), every=0.01)
        places._renew = renewed.append
        def drop(host, why):
            dropped.append((host, why))
            places.ended.set()
        places._drop = drop
        with farm_fixture.only("resting", "fake"):
            farm.pause("resting", "going away")
            places._keep()
        self.assertEqual(renewed, ["fake"])
        self.assertEqual(dropped[0][0], "resting")
        self.assertIn("resting is paused (going away", dropped[0][1])

    def test_a_lane_taken_back_from_a_paused_mac_goes_to_the_next_that_can_run_it_or_comes_back(self):
        asked = []
        def execute(root, config, host, work, **options):
            asked.append(host)
            if host == "resting":
                farm.pause("resting", "going away")
                raise remote.Paused("resting is paused (going away)")
            return 0
        lanes = {"lanes": {"gate": {}}}
        with patch.object(remote, "execute", side_effect=execute), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch("sys.stderr", new_callable=StringIO) as error:
            with farm_fixture.only("resting", "fake"):
                self.assertEqual(remote.there_lane(".", lanes, "gate", [], None, "a label", hosts=("resting", "fake")), 0)
            self.assertEqual(asked, ["resting", "fake"])
            self.assertIn("gate looks for another Mac: resting is paused", error.getvalue())
            with farm_fixture.only("resting"), self.assertRaisesRegex(remote.Paused, "a label.*resting is paused"):
                remote.there_lane(".", lanes, "gate", [], None, "a label", hosts=("resting",))

    def test_a_mac_paused_while_a_lanes_macs_are_read_is_not_sent_the_lane(self):
        reading = {**self.FREE, "takes": {"foreground": True}}
        def pause_then_read(host, **options):
            if host == "resting" and farm.resting() == {}: farm.pause("resting", "going away")
            return reading
        lanes = {"lanes": {"screen": {"foreground": True}, "gate": {"wholeHost": True}}}
        for run in (lambda: remote.foreground_lane(".", lanes, "screen", [], None),
                    lambda: remote.there_lane(".", lanes, "gate", [], None, "a label", hosts=("resting", "fake"))):
            with farm_fixture.only("resting", "fake"), patch.object(remote, "execute", return_value=0) as execute, \
                    patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", side_effect=pause_then_read), \
                    patch("sys.stderr", new_callable=StringIO):
                self.assertEqual(run(), 0)
            self.assertEqual([call.args[2] for call in execute.call_args_list], ["fake"])

    def test_a_foreground_lane_whose_mac_is_paused_goes_to_another_that_takes_foreground_work_or_comes_back(self):
        reading = lambda host, **options: {**self.FREE, "takes": {"foreground": host != "plain"}}
        asked = []
        def execute(root, config, host, work, **options):
            asked.append(host)
            if host == "resting":
                farm.pause("resting", "going away")
                raise remote.Paused("resting is paused (going away)")
            return 0
        with patch.object(remote, "execute", side_effect=execute), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=reading), \
                patch("sys.stderr", new_callable=StringIO) as error:
            lanes = {"lanes": {"screen": {"foreground": True}}}
            with farm_fixture.only("resting", "plain", "fake"):
                self.assertEqual(remote.foreground_lane(".", lanes, "screen", [], None), 0)
            self.assertEqual(asked, ["resting", "fake"])
            self.assertIn("screen looks for another Mac: resting is paused", error.getvalue())
            # A Mac that takes no foreground work is none to go to, nor is this Mac.
            with farm_fixture.only("resting", "plain"), \
                    self.assertRaisesRegex(remote.Paused, "resting is paused"):
                remote.foreground_lane(".", lanes, "screen", [], None)
        self.assertEqual(asked, ["resting", "fake", "resting"])

    def test_a_farm_only_wait_moves_off_a_paused_mac_and_comes_back_once_every_mac_is_paused(self):
        full = {"slots": 1, "slotsMax": 1, "busy": [0], "busyLimit": 75}
        for paused, status in ((("resting",), 0), (("resting", "fake"), None)):
            free, sleeps = set(), []
            def pause_while_it_waits(seconds):
                sleeps.append(seconds)
                if len(sleeps) > 1: self.fail("the lane went on waiting for Macs that are all paused")
                for host in paused: farm.pause(host, "going away")
                # Either would take it now.
                free.update(("resting", "fake"))
            with self.subTest(paused=paused), farm_fixture.only("resting", "fake"), \
                    patch.object(remote, "execute", return_value=0) as execute, patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there",
                                 side_effect=lambda host, **options: self.FREE if host in free else full), \
                    patch.object(remote, "time", wraps=time, sleep=pause_while_it_waits), \
                    patch("sys.stderr", new_callable=StringIO):
                # Macs that are full decline the first offers.
                execute.side_effect = lambda *arguments, **options: 0 if free else self.decline()
                wait = lambda: remote.wait_on_farm(".", {"lanes": {"gate": {}}}, "gate", [], None,
                                                   ("resting", "fake"), "farm gate")
                if status is None:
                    with self.assertRaisesRegex(remote.Paused, "resting is paused .*fake is paused"): wait()
                else:
                    self.assertEqual(wait(), status)
                    self.assertEqual(execute.call_args.args[2], "fake")
                self.assertEqual(len(sleeps), 1)

    @staticmethod
    def decline():
        raise remote.Busy("every slot is in use")

    def test_a_bisects_half_comes_back_busy_once_every_mac_it_may_use_is_paused(self):
        """The older half gates on this Mac, so the newer one waits for the farm's others alone."""
        full = {"slots": 1, "slotsMax": 1, "busy": [0], "busyLimit": 75}
        with tempfile.TemporaryDirectory() as temporary:
            for paused, ends in ((("resting", "fake"), True), (("resting",), False)):
                sleeps = []
                release = Path(temporary) / f"older-{ends}"
                def pause_while_it_waits(seconds):
                    sleeps.append(seconds)
                    if len(sleeps) == 1:
                        for host in paused: farm.pause(host, "going away")
                    elif ends: self.fail("the half went on waiting for Macs that are all paused")
                    # The control: with one Mac left it waits on, until the older half ends without a verdict.
                    else: release.with_suffix(".aborted").touch()
                offered, sent = self.paused_offer("resting", "fake")
                offered.place, offered.label, offered.choosing = resources.Place(), "gate", False
                with self.subTest(paused=paused), farm_fixture.only("resting", "fake"), \
                        patch.object(remote, "reachable"), patch.object(remote, "capacity_there", return_value=full), \
                        patch.object(remote, "time", wraps=time, sleep=pause_while_it_waits), \
                        patch("sys.stderr", new_callable=StringIO) as error:
                    status = remote.wait_beside(offered, lambda seconds: self.fail("waited for this Mac"), 5400,
                                                remote.HERE, release)
                self.assertEqual((status, sent, len(sleeps)), (resources.BUSY, [], 1 if ends else 2))
                said = "no other Mac can take it: resting is paused .*fake is paused"
                (self.assertRegex if ends else self.assertNotRegex)(error.getvalue(), said)

    def test_a_pause_during_the_provision_lane_is_asked_about_again_until_the_work_itself_waits(self):
        nothing = {"log": 0, "output": 0}
        frames = type("Heard", (), {"result": None, "before_work": None, "held": {"log": 40, "output": 3}})()
        # The provision lane holds an admission and has printed; then the work waits for its own.
        answers = ["admitted", "none", "withdrawn"]
        def ask(host, journal, receipt_only, source, control_only):
            state = answers.pop(0)
            if state == "admitted": frames.before_work = dict(frames.held)
            return {"withdraw": state, "dispatch": journal}, None
        def watched():
            watch = remote.PauseWatch("fake", "journal", frames, "source")
            watch.thread.join(stretched(30))
            self.assertFalse(watch.thread.is_alive())
            return watch.took_back({"exitStatus": resources.BUSY})
        with farm_fixture.only("fake"), patch.object(remote, "PAUSE_LOOK", 0.01), \
                patch.object(remote, "ask_withdrawal", side_effect=ask) as asked:
            farm.pause("fake", "going away")
            self.assertRegex(watched(), "fake is paused")
            self.assertEqual((asked.call_count, answers), (3, []))
            # The work's own output or admission ends the questions.
            frames.before_work = nothing
            self.assertIsNone(watched())
            self.assertEqual(asked.call_count, 3)
            frames.held, answers[:] = nothing, ["admitted"]
            asked.side_effect = lambda *a: ({"withdraw": answers.pop(0) if answers else "unanswered"}, None)
            self.assertIsNone(watched())
            self.assertEqual(asked.call_count, 5)  # The second is took_back's look for a receipt.

    def test_work_that_names_a_path_of_this_macs_alone_is_never_offered_again(self):
        """The negative control: a request that cannot run elsewhere has no offer to repeat."""
        offered = remote.Offer("the command", "`qk admit --here`", lambda host, kept: 0, "it names /private/tmp/x, "
                               "a path outside the checkout, which another Mac does not have", hosts=("fake",))
        with farm_fixture.only("fake"), patch.object(remote, "reachable") as reached, \
                patch("sys.stderr", new_callable=StringIO):
            offered.make()
            self.assertIsNone(offered.busy)
            self.assertIsNone(offered.again())
        reached.assert_not_called()

    def test_one_offer_that_cannot_reach_the_farm_mac_is_followed_by_another_and_recovers(self):
        """vocaro/queuekeeper#25: one probe that timed out kept another Mac out of rotation, said unreachable, until
        the next offer about six minutes on. Each failure in a row starts a count that a reached Mac ends."""
        slow = remote.Unreachable("fake cannot be reached: `ssh fake true` did not finish in 30s", "see")
        for recovered in (None, remote.Busy("every checkout is in use")):
            offered = self.offer()
            with self.subTest(recovered=recovered), patch.object(remote, "reachable", side_effect=[slow, recovered]), \
                    patch("sys.stderr", new_callable=StringIO):
                self.assertIsNone(offered.again())
                self.assertIsNone(offered.away)
                self.assertEqual(offered.status, None)
                self.assertEqual(offered.again(), 0 if recovered is None else None)
            self.assertEqual((offered.away, offered.failed, offered.failed_at), (None, 0, None))

    def test_a_queue_gate_that_loses_the_local_network_while_it_waits_stops_there(self):
        """historical issue 300: a worker whose session ends while its lane waits for any Mac."""
        lost = remote.NoLocalNetwork("fake cannot be reached: macOS holds itself responsible", remote.LOST_FIX)
        offered = self.offer()
        offered.queue_gate = True
        with patch.object(remote, "reachable", side_effect=lost), patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(remote.overflow(offered, lambda seconds: None, timeout=60), remote.LOST_ACCESS)
        self.assertEqual((offered.busy, offered.status), (None, remote.LOST_ACCESS))
        self.assertIn("queuekeeper: gate not run, here or there: fake cannot be reached", error.getvalue())
        # The negative controls: the wait goes on for a session's own qk run, and for another Mac that is only away.
        away = remote.Unreachable("fake cannot be reached: it is asleep", "wake it")
        for reason, gate in ((lost, False), (away, True)):
            offered = self.offer()
            offered.queue_gate = gate
            with self.subTest(reason=type(reason).__name__, gate=gate), patch.object(remote, "reachable", side_effect=reason), \
                    patch("sys.stderr", new_callable=StringIO):
                # The second offer in a row that cannot reach it is the one that counts it unreachable.
                self.assertIsNone(offered.again())
                self.assertIsNone(offered.again())
                self.assertEqual((offered.busy, offered.away), ("every checkout is in use", reason.problem))

    def test_a_farm_mac_that_can_no_longer_take_the_work_is_not_asked_again(self):
        # The negative control: what is no unreachable other Mac still ends the offers.
        offered = self.offer()
        with patch.object(remote, "reachable", side_effect=[remote.Unavailable("the lane names a physical device")]), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertIsNone(offered.again())
            self.assertIsNone(offered.again())
        self.assertIsNone(offered.busy)
        self.assertIn("waits for this Mac alone: the lane names a physical device", error.getvalue())

    def test_neither_mac_admitting_says_the_farm_mac_was_away(self):
        offered = self.offer()
        offered.away = "fake cannot be reached: it is asleep"
        with patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(remote.overflow(offered, lambda seconds: None, once=True), remote.BUSY)
        self.assertIn("no Mac admitted it now; fake cannot be reached: fake cannot be reached: it is asleep",
                      error.getvalue())

    def test_neither_mac_admitting_gives_this_macs_last_reason_after_the_farm_macs(self):
        said = "Resource queue busy on Mac-A: it waits behind a whole-host lane holding the host: gate; waited 5s; nothing ran"
        for refused, expected in [([TimeoutError("older"), TimeoutError(said)], f"; this Mac's last wait: {said}\n"),
                                  # The negative control: a caller with no reason recorded adds no clause.
                                  ([], "fake cannot be reached: it is asleep\n")]:
            offered = self.offer()
            offered.away = "fake cannot be reached: it is asleep"
            with self.subTest(refused=len(refused)), patch("sys.stderr", new_callable=StringIO) as error:
                self.assertEqual(remote.overflow(offered, lambda seconds: None, once=True, refused=refused), remote.BUSY)
                self.assertIn("fake cannot be reached", error.getvalue())
                self.assertTrue(error.getvalue().endswith(expected), error.getvalue())
                self.assertNotIn("older", error.getvalue())


class EarlierNameTests(unittest.TestCase):
    def test_the_source_names_each_old_name_only_where_it_refuses_it(self):
        # historical issue 58 removed these, and nothing reads one as it did: every line of the toolkit's
        # source that names one is part of its refusal. The directory Development/build-host, which `qk farm
        # add` moves, is not among them.
        old = re.compile(r"buildHost|BUILD_HOST|OLD_HOST_VARIABLE|build_host|build-host-only|build-host-unchecked")
        named = {}
        for path in sorted(path for source in source_paths(config.TOOLKIT_ROOT) for path in source.rglob("*.py")):
            for line in path.read_text().splitlines():
                if old.search(line): named.setdefault(path.name, []).append(line.strip())
        self.assertEqual(named, {
            "config.py": [
                '"""Refuse "buildHost", true or false, on any lane or group. It once sent a lane to another Mac, and',
                'marked = [name for name, lane in lanes.items() if isinstance(lane, dict) and "buildHost" in lane]',
                'raise ValueError(f"queuekeeper.json gives {named} \\"buildHost\\", which has been removed: every heavy "'],
            "cli.py": [
                'run.add_argument("--build-host-only", action="store_true", help=argparse.SUPPRESS)',
                "if args.build_host_only:",
                'raise ValueError("--build-host-only was --offload-only\'s former name, and is no "'],
            "reservations.py": [
                'recover.add_argument("--build-host-unchecked", metavar="REASON", help=argparse.SUPPRESS)',
                "if args.build_host_unchecked is not None:",
                'raise ValueError("--build-host-unchecked was --offload-unchecked\'s former name, "']})
        # The negative control: the pattern finds reads such as those the refusals replaced.
        for read in ['if lane.get("buildHost"):', 'os.environ.get("VOCARO_BUILD_HOST")', "if args.build_host_only:",
                     "unchecked = args.build_host_unchecked"]:
            self.assertTrue(old.search(read), read)


class ToolkitGapTests(unittest.TestCase):
    """qk remote says when the toolkit it sends lacks origin/main's commits (#209)."""

    def test_a_toolkit_behind_its_origin_main_is_named_and_a_current_one_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            origin, toolkit, seed = (Path(directory) / name for name in ("origin.git", "toolkit", "seed"))
            git(directory, "init", "-q", "--bare", "-b", "main", str(origin))
            git(directory, "clone", "-q", str(origin), str(seed))
            (seed / "a.txt").write_text("a\n")
            commit_all(seed)
            git(seed, "push", "-q", "origin", "HEAD:main")
            git(directory, "clone", "-q", str(origin), str(toolkit))
            self.assertIsNone(remote.toolkit_gap(toolkit))  # control: current
            land(seed, text="landed meanwhile\n")
            git(toolkit, "fetch", "-q", "origin")
            gap = remote.toolkit_gap(toolkit)
            self.assertIn(f"{toolkit} at {git(toolkit, 'rev-parse', '--short=12', 'HEAD')}, is 1 commit behind", gap)
            self.assertIn("needs newer toolkit code fails there", gap)
            git(toolkit, "update-ref", "-d", "refs/remotes/origin/main")
            self.assertIsNone(remote.toolkit_gap(toolkit))  # control: no origin/main to compare with


class ExclusiveOfferTests(unittest.TestCase):
    """remote.exclusive_offers, by a clock and sleep of the test's."""

    def setUp(self):
        self.now, self.slept, self.offers = 0.0, [], 0

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def offers_until(self, admitted_at=None):
        def offer():
            self.offers += 1
            if admitted_at is not None and self.offers >= admitted_at: return 0
            raise remote.Busy("every slot of another Mac is not free")
        return offer

    def run_offers(self, offer, park_after=900):
        with contextlib.redirect_stderr(StringIO()) as error:
            status = remote.exclusive_offers("the command", offer, lambda: "parked", park_after=park_after,
                                             clock=lambda: self.now, sleep=self.sleep)
        return status, error.getvalue()

    def test_offers_double_their_gap_to_the_most_and_end_when_one_is_taken(self):
        status, said = self.run_offers(self.offers_until(admitted_at=6))
        self.assertEqual(status, 0)
        self.assertEqual(self.slept, [15, 30, 60, 120, 120])
        # Said once while the reason stays the same.
        self.assertEqual(said.count("holding no place in its queue"), 1)
        self.assertNotIn("takes its place", said)

    def test_work_still_declined_after_the_bound_takes_its_place_in_the_queue(self):
        status, said = self.run_offers(self.offers_until(), park_after=200)
        self.assertEqual(status, "parked")
        self.assertEqual(self.slept, [15, 30, 60, 95])
        self.assertIn("takes its place in another Mac's queue after 200s", said)

    def test_a_farm_mac_that_cannot_be_reached_or_is_misconfigured_ends_the_offers_as_before(self):
        for error in (remote.Unreachable("down", "wake it"), remote.Misconfigured("old Xcode", "update it")):
            with self.subTest(type(error).__name__):
                def offer():
                    raise error
                with self.assertRaises(type(error)):
                    self.run_offers(offer)


class ExclusiveRefusalTests(unittest.TestCase):
    LANES = {"lanes": {"gate": {"command": ["python3", "scripts/qk", "unittest", "--jobs", "8"], "resource": "heavy"},
                       "light": {"command": ["swift", "build"], "resource": "light", "compileFirst": ["swift", "package", "resolve"]},
                       "plain": {"command": ["make", "check"]},
                       "measure": {"command": ["scripts/benchmarks.sh"], "resource": "exclusive"},
                       "own": {"command": ["scripts/own.sh"], "resource": "self"},
                       "pair": {"parallel": ["gate", "light"]}}}

    def test_only_a_heavy_lane_command_word_for_word_is_refused(self):
        refused = lambda command: config.exclusive_refusal(self.LANES, command)
        self.assertIn("the gate lane's", refused(["python3", "scripts/qk", "unittest", "--jobs", "8"]))
        self.assertIn("the light lane's", refused(["swift", "build"]))
        self.assertIn("the light lane's", refused(["swift", "package", "resolve"]))
        self.assertIn("the plain lane's", refused(["make", "check"]))
        for allowed in (["python3", "scripts/qk", "unittest", "--jobs", "4"], ["scripts/benchmarks.sh"],
                        ["scripts/own.sh"], ["xcodebuild", "test-without-building"], ["python3", "scripts/qk"]):
            with self.subTest(allowed):
                self.assertIsNone(refused(allowed))
        self.assertIsNone(config.exclusive_refusal({}, ["make", "check"]))
