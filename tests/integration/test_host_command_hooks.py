"""A plugin's hook before a command that reaches the hosts (plugins.HOST_COMMAND) only rides on that command: one that
raises is said and stops nothing (vocaro/queuekeeper#652). Every admission here is taken on the tests' own host."""
import contextlib
import io
import os
import sys
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module

from queuekeeper import cli, plugins, resources


class HostCommandHooks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(resources.TOKEN, None)
        self.called = []

    def admit(self, *hooks):
        """(status, what qk said) of an admitted command that exits 7, with hooks registered."""
        said = io.StringIO()
        with patch.object(plugins, "HOST_COMMAND", list(hooks)), patch.object(cli, "refresh_policy", return_value=None), \
                contextlib.redirect_stderr(said):
            status = cli.main(["admit", "--here", "--", sys.executable, "-c", "raise SystemExit(7)"])
        return status, said.getvalue()

    def test_a_hook_that_raises_is_said_and_the_command_and_the_other_hooks_still_run(self):
        def broken(): raise RuntimeError("a hook's fault")
        status, said = self.admit(broken, lambda: self.called.append("next"))
        self.assertEqual((status, self.called), (7, ["next"]), said)
        self.assertIn(f"{__name__}'s hook before this command failed, and the command goes on without it: "
                      "RuntimeError: a hook's fault", said)

    def test_an_interrupt_or_an_exit_from_a_hook_still_ends_the_command(self):
        for raised in (KeyboardInterrupt, SystemExit):
            def stops(): raise raised()
            with self.subTest(raised.__name__), self.assertRaises(raised):
                self.admit(stops, lambda: self.called.append("next"))
        self.assertEqual(self.called, [])


if __name__ == "__main__":
    unittest.main()
