"""The python3 that a lane qk run runs here meets when macOS's old one is first on the PATH of the shell that ran
it (vocaro/queuekeeper#604). A queue worker's is test_merge_queue_gates.LanePython."""
import host_isolation  # first, as every test module

import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from queuekeeper import cli, merge_queue

SUPPORTED = ["python3", "-c", "import sys; print('supported', sys.version_info >= (3, 14))"]


class DirectLanePython(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lanes = {"probe": {"command": SUPPORTED}, "other": {"command": SUPPORTED},
                 "both": {"parallel": ["probe", "other"]}}
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Probe", "lanes": lanes}))
        self.old = self.root / "old"
        self.old.mkdir()
        host_isolation.executable(self.old / "python3", "#!/bin/sh\necho 3.9.6\nexit 1\n")
        # A link folder and a memory of its own, as merge_queue's tests take, and no environment a person activated.
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.enterContext(patch.object(merge_queue, "LANE_PYTHONS", {}))
        self.enterContext(patch.dict(os.environ, {"PATH": os.pathsep.join([str(self.old), os.environ["PATH"]])}))
        for name in ("VIRTUAL_ENV", "CONDA_PREFIX"): os.environ.pop(name, None)

    def apples(self):
        """The stand-in's folder counts as one that macOS's python3 is found in."""
        return patch.object(cli, "APPLE_PYTHON", re.compile(re.escape(f"{self.old}/")), create=True)

    def run_lane(self, name):
        path = os.environ["PATH"]
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.root), "run", "--here", name])
        self.assertEqual(os.environ["PATH"], path, "the PATH is the caller's again after the lane")
        return status, error.getvalue()

    def log(self, *parts):
        return Path(self.root, ".build/queuekeeper", *parts).read_text()

    def test_a_bare_python3_behind_macos_old_one_runs_on_a_supported_python(self):
        with self.apples():
            status, error = self.run_lane("probe")
            self.assertEqual(status, 0, error)
            self.assertIn("supported True", self.log("probe", "run.log"))
            self.assertIn(f"{self.old}/python3 is macOS's own python3, older than Python 3.14", error)
            status, error = self.run_lane("both")
            self.assertEqual(status, 0, error)
            for member in ("probe", "other"):
                self.assertIn("supported True", self.log("both", "lanes", f"{member}.log"))

    def test_an_old_python3_that_is_not_apples_is_the_lanes_as_it_was(self):
        status, error = self.run_lane("probe")
        self.assertEqual(status, 1, error)
        self.assertIn("3.9.6", self.log("probe", "run.log"))
        self.assertNotIn("macOS's own python3", error)

    def test_the_folders_macos_and_xcode_put_python3_in_are_apples_and_others_are_not(self):
        for path in ("/usr/bin/python3", "/Library/Developer/CommandLineTools/usr/bin/python3",
                     "/Applications/Xcode-beta.app/Contents/Developer/usr/bin/python3"):
            self.assertTrue(cli.APPLE_PYTHON.match(path), path)
        for path in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/work/venv/usr/bin/python3",
                     "/Users/someone/.pyenv/shims/python3",
                     "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"):
            self.assertFalse(cli.APPLE_PYTHON.match(path), path)


if __name__ == "__main__":
    unittest.main()
