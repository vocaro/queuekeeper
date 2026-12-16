"""Another Mac's device setup runs under a supported Python, whichever python3 its login shell found first
(vocaro/queuekeeper#534)."""
import host_isolation  # noqa: F401 -- first, as every test module

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from queuekeeper import offload_host

OLD = "#!/bin/sh\nexit 1\n"
# Passes the version check, and otherwise records what it was asked to run and fails as Python 3.9 does.
CURRENT = """#!/bin/sh
case "$2" in *version_info*) exit 0 ;; esac
echo "$@" >> "$STUB_LOG"
if [ -n "$STUB_FAIL" ]; then echo "ModuleNotFoundError: No module named 'tomllib'" >&2; exit 1; fi
exit 0
"""


class DeviceSetupInterpreter(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.log = self.directory / "log"
        self.folders = {}
        for name, text in (("old", OLD), ("current", CURRENT)):
            folder = self.directory / name
            folder.mkdir()
            (folder / "python3").write_text(text)
            (folder / "python3").chmod(0o755)
            self.folders[name] = str(folder)
        # No Python here is supported, so this process is the Python 3.9 that a login shell's python3 started, and
        # only the stand-in "current" accepts the version check.
        for patcher in (mock.patch.object(offload_host, "SUPPORTED_PYTHON", (99, 0)),
                        mock.patch.object(offload_host, "PYTHON_FALLBACKS", ()),
                        mock.patch.dict(offload_host.SUPPORTED_PYTHONS, clear=True),
                        mock.patch.dict(os.environ, {"STUB_LOG": str(self.log)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("STUB_FAIL", None)

    def path(self, *names):
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(self.folders[name] for name in names)})

    def test_an_unsuitable_python3_first_on_the_path_is_passed_over(self):
        with self.path("old", "current"):
            python, why = offload_host.supported_python()
            offload_host.defer_devices(self.directory, "mac", ["-c", "pass"])
        self.assertEqual((python, why), (str(Path(self.folders["current"]) / "python3"), None))
        self.assertIn("-c pass", self.log.read_text())

    def test_no_supported_python_refuses_naming_the_interpreter_and_that_a_retry_cannot_help(self):
        with self.path("old"), self.assertRaises(offload_host.Refusal) as caught:
            offload_host.defer_devices(self.directory, "mac", ["-c", "pass"])
        said = " ".join([*map(str, caught.exception.args), caught.exception.fix])
        self.assertIn(offload_host.sys.executable, said)
        self.assertIn("a retry cannot help", said)
        self.assertFalse(self.log.exists())

    def test_a_failure_names_the_interpreter_and_says_whether_a_retry_can_help(self):
        python = str(Path(self.folders["current"]) / "python3")
        with self.path("old", "current"), mock.patch.dict(os.environ, {"STUB_FAIL": "1"}), \
                self.assertRaises(offload_host.Refusal) as caught:
            offload_host.defer_devices(self.directory, "mac", ["-c", "pass"])
        said = " ".join([*map(str, caught.exception.args), caught.exception.fix])
        self.assertIn(f"`{python} -c pass`", said)
        self.assertIn("No module named 'tomllib'", said)
        self.assertIn(f"A retry runs the same {python}", said)


if __name__ == "__main__":
    unittest.main()
