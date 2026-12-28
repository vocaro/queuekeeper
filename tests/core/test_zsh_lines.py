import host_isolation  # noqa: F401

import contextlib
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from queuekeeper import farm, offload_host, remote
from test_support import farm as farm_fixture


class ZshLines(unittest.TestCase):
    """The real zsh, in a temporary home folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home, self.shell = Path(folder.name), "/bin/zsh"
        self.file = self.home / ".zshenv"
        for patched in (patch.dict(os.environ, {"HOME": folder.name}),
                        patch.object(offload_host.pwd, "getpwuid", side_effect=lambda _: SimpleNamespace(pw_shell=self.shell))):
            patched.start()
            self.addCleanup(patched.stop)

    def test_it_reports_what_has_no_effect_and_only_for_a_zsh_that_answers(self):
        self.assertEqual(offload_host.zsh_lacks(), list(offload_host.ZSH_LINES))
        for text, lacks in (("echo secret; setopt NO_NOMATCH", [offload_host.ZSH_LINES[1]]),
                            (offload_host.ZSH_LINES[1], [offload_host.ZSH_LINES[0]]),
                            ("\n".join(offload_host.ZSH_LINES), []), ("exit 0", None), ("exit 1", None)):
            with self.subTest(text=text):
                self.file.write_text(text)
                self.assertEqual(offload_host.zsh_lacks(), lacks)
        self.file.write_bytes(b"echo '\xff'\n")
        self.assertIsNone(offload_host.zsh_lacks(), "output that is not text")
        self.shell = "/bin/bash"
        self.assertIsNone(offload_host.zsh_lacks())

    def test_adding_keeps_the_file_its_mode_and_its_link_and_can_be_repeated(self):
        kept = self.home / "dotfiles"
        kept.write_text("export A=1  # no newline at the end")
        kept.chmod(0o600)
        self.file.symlink_to(kept)
        self.assertEqual(offload_host.add_zsh_lines(), list(offload_host.ZSH_LINES))
        after = kept.read_text()
        self.assertTrue(after.startswith("export A=1  # no newline at the end\n"), after)
        self.assertEqual((self.file.is_symlink(), kept.stat().st_mode & 0o777), (True, 0o600))
        self.assertEqual(offload_host.add_zsh_lines(), [])
        self.assertEqual(kept.read_text(), after)

    def test_only_the_line_that_is_missing_is_added_also_to_a_new_file(self):
        self.assertEqual(len(offload_host.add_zsh_lines()), 2)
        self.file.write_text(offload_host.ZSH_LINES[0] + "\n")
        self.assertEqual(offload_host.add_zsh_lines(), [offload_host.ZSH_LINES[1]])
        self.assertEqual(self.file.read_text().count("NO_NOMATCH"), 1)

    def test_lines_without_effect_are_taken_out_again(self):
        self.file.write_text("return\n")
        self.assertIn("taken out again", offload_host.answer({"zshLines": "add"})["error"])
        self.assertEqual(self.file.read_text(), "return\n")

    def test_doctor_notes_only_a_mac_known_to_lack_them(self):
        lacks = list(offload_host.ZSH_LINES)
        away = {"host": "a.local", "name": "a", "local": {"zshLacks": []}}
        self.assertEqual(remote.zsh_notes([away, {**away, "remote": {"zshLacks": None}}, {**away, "remote": {}}]), [])
        note, = remote.zsh_notes([{**away, "remote": {"zshLacks": lacks}}])
        self.assertIn("`qk farm setup a --zsh-lines`", note)
        note, = remote.zsh_notes([{"host": None, "name": None}])  # a farm of this Mac alone
        self.assertIn("`qk farm setup here --zsh-lines`", note)

    def test_the_command_adds_them_here_or_there_and_goes_alone(self):
        with farm_fixture.only("mini"), contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(farm.main(["setup", "here", "--zsh-lines"]), 0)
            self.assertIn("NO_NOMATCH", self.file.read_text())
            self.assertIn("also change your own terminals", output.getvalue())
            with patch.object(remote, "ask", return_value={"added": []}) as ask:
                self.assertEqual(farm.main(["setup", "mini", "--zsh-lines"]), 0)
            self.assertEqual(ask.call_args.args, ("mini", {"zshLines": "add"}))
            self.assertIn("zsh on mini has these settings already", output.getvalue())
            self.assertEqual(farm.main(["setup", "mini", "--zsh-lines", "--project", "book"]), 2)
        self.assertIn("goes alone", errors.getvalue())
