"""How admission identifies a live process by its start time."""
import locale
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import resources


class ProcessStartTests(unittest.TestCase):
    def setUp(self):
        saved = locale.setlocale(locale.LC_TIME)
        locale.setlocale(locale.LC_TIME, "C")
        self.addCleanup(locale.setlocale, locale.LC_TIME, saved)
        environment = patch.dict(os.environ, {"LC_ALL": "C"})
        environment.start()
        self.addCleanup(environment.stop)

    @unittest.skipUnless(sys.platform == "darwin", "macOS kernel process records")
    def test_process_identity_matches_ps_across_locales_and_reads_a_reaped_process_as_gone(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 preexec_fn=host_isolation.default_signals)
        try:
            expected = subprocess.run(["ps", "-p", str(child.pid), "-o", "lstart="],
                                      capture_output=True, text=True, check=True).stdout.strip()
            with patch.object(resources.subprocess, "run", side_effect=AssertionError("ps must not start")):
                self.assertEqual(resources.process_start(child.pid), expected)
            for environment in [{"LC_ALL": "C"}, {"LC_ALL": "fr_FR.UTF-8"}, {"TZ": "UTC"},
                                {"TZ": "Pacific/Honolulu"}]:
                try:
                    with self.subTest(environment=environment), patch.dict(os.environ, environment):
                        expected = subprocess.run(["ps", "-p", str(child.pid), "-o", "lstart="],
                                                  capture_output=True, text=True, check=True).stdout.strip()
                        self.assertEqual(resources.process_start(child.pid), expected)
                finally:
                    time.tzset()
        finally:
            child.terminate()
            child.wait(timeout=stretched(10))
        with patch.object(resources.subprocess, "run", side_effect=AssertionError("ps must not start")):
            self.assertIsNone(resources.process_start(child.pid))

    def test_a_kernel_that_cannot_answer_keeps_the_ps_fallback(self):
        for status, expected in [(0, "Fri Dec 11 13:00:00 2026"), (1, None)]:
            with self.subTest(status=status), patch.object(resources.sys, "platform", "darwin"), \
                    patch.object(resources, "kernel_start", side_effect=OSError("kernel unavailable")), \
                    patch.object(resources.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], status, "Fri Dec 11 13:00:00 2026\n", "")) as ran:
                self.assertEqual(resources.process_start(123), expected)
                self.assertEqual(ran.call_args.args[0], ["ps", "-p", "123", "-o", "lstart="])

    def test_noninteger_or_nonpositive_pid_arguments_keep_ps_validation(self):
        for pid in (True, False, 0, -1, 1.5, "x", None, str(os.getpid())):
            with self.subTest(pid=pid):
                result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True)
                expected = result.stdout.strip() if result.returncode == 0 else None
                with patch.object(resources, "kernel_start", side_effect=AssertionError("do not coerce the PID")):
                    self.assertEqual(resources.process_start(pid), expected)

    def test_a_process_whose_identity_neither_reader_can_read_is_not_reported_as_gone(self):
        with patch.object(resources.sys, "platform", "darwin"), \
                patch.object(resources, "kernel_start", side_effect=OSError("kernel unavailable")), \
                patch.object(resources.subprocess, "run", side_effect=OSError("ps unavailable")):
            with self.assertRaises(OSError): resources.process_start(123)

    def test_other_platforms_keep_ps_and_never_ask_the_macos_kernel(self):
        with patch.object(resources.sys, "platform", "linux"), \
                patch.object(resources, "kernel_start", side_effect=AssertionError("not macOS")), \
                patch.object(resources.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, "Fri Dec 11 13:00:00 2026\n", "")):
            self.assertEqual(resources.process_start(123), "Fri Dec 11 13:00:00 2026")
