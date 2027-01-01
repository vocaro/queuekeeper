import ast
import base64
import builtins
import gc
import hashlib
import json
import shlex
import subprocess
import symtable
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import offload_host, remote
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import ignored_exceptions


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
