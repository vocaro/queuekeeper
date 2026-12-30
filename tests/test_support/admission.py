"""Private admission and lane fixtures shared by the integration suites."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, offload_host, resources

USES = ()


def mine(limit, where="set in the environment"):
    """limit, such as HEAVY_SLOTS_MAX=3, as admission quotes it: saying it is this Mac's, by its name, and where it is
    set (vocaro/queuekeeper#29)."""
    return f"{limit} ({offload_host.mac_name()}'s limit, {where})"


def malformed_guards(identity, entry):
    """Guards with admission's marker whose owners are not entries in admission's format, as JSON text by what
    is wrong: each differs by that alone from the guard admission wrote, whose one entry is entry, by identity.
    Admission raised AttributeError or KeyError at some instead of refusing them (#72)."""
    def guard(owners):
        return {"vocaroEngineering": 1, "owners": owners}
    cases = {"no owners": {"vocaroEngineering": 1}, "owners an empty list": guard([]),
             "owners a list of its entry": guard([entry]), "owners a string": guard("held"), "owners a number": guard(1),
             "owners null": guard(None), "an entry that is a string": guard({identity: "held"}),
             "an entry that is null": guard({identity: None}),
             **{f"an entry without its {field}": guard({identity: {key: value for key, value in entry.items() if key != field}})
                for field in ["pid", "start", "label", "exclusive"]},
             **{f"an entry whose {field} is {value!r}": guard({identity: {**entry, field: value}})
                for field, value in [("pid", str(entry["pid"])), ("pid", True), ("pid", 0), ("start", None), ("label", 7),
                                     ("exclusive", "no"), ("model", 1), ("admitted", 0), ("uncertain", "yes")]},
             "a stray entry beside it": guard({identity: entry, "stray": {"pid": entry["pid"]}})}
    return {name: json.dumps(value) for name, value in cases.items()}


class AdmissionCase(unittest.TestCase):
    """Private slots, guard, log and CPU readings for each admission."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(root / "slots"), "HEAVY_SLOTS": "2",
            "HEAVY_SLOTS_MAX": "3", "HEAVY_POLL_SECONDS": "0.01", "QUEUEKEEPER_GATE_LOCK_FILE": str(root / "gate")}))
        os.environ.pop(resources.TOKEN, None)
        # The CPU limit is the default, or a limits file's, unless a test sets it (host_isolation sets one for all).
        os.environ.pop("HEAVY_BUSY_LIMIT", None)
        # No test depends on the host's real reading or waits for a sample of its own.
        self.enterContext(patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)))
        self.enterContext(patch.object(offload_host, "cpu_busy", return_value=10.0))

    def hold(self, *slots):
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        for slot in slots:
            _slot, fd = resources.take_slot(directory, slot + 1, start=slot)
            os.write(fd, b"other holder\n")
            self.addCleanup(os.close, fd)

    def request(self, label, exclusive=False, model=False, variables=None, whole_host=False):
        """A request in a process of its own, and the first line it printed: its admission, or why it waits.

        Once admitted it appends its label to admitted.log, then holds admission until its stdin closes.
        """
        log = Path(self.temp.name) / "admitted.log"
        script = ("import sys\nfrom queuekeeper import resources\n"
                  f"with resources.Admission({label!r}, exclusive={exclusive}, timeout={stretched(60)}, model={model}, "
                  f"whole_host={whole_host}):\n"
                  f"    with open({str(log)!r}, 'a') as log: log.write({label!r} + '\\n')\n"
                  "    sys.stdin.read()\n")
        environment = {**os.environ, **(variables or {}), "PYTHONPATH": host_isolation.pythonpath()}
        # Its descriptors stay here, so it cannot inherit an admission this process holds.
        environment.pop(resources.TOKEN, None)
        request = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=environment)
        def end():
            if request.poll() is None:
                request.kill()
                request.wait()
            request.stdin.close()
            request.stderr.close()
        self.addCleanup(end)
        return request, request.stderr.readline()

    def lines(self):
        """The current log's lines, oldest first."""
        log = resources.log_path()
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


class LaneCase(AdmissionCase):
    """A scratch project, its lane markers and the result of running a lane here."""

    def project(self, name, **lanes):
        root = Path(self.temp.name) / name
        root.mkdir()
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": name, "lanes": lanes}))
        return root

    def marker(self, root, lane, state):
        return Path(self.temp.name) / f"{root.name}-{lane}.{state}"

    def run_lane(self, root, *arguments):
        """qk run here, with --if-free waiting for nothing: its status and what it printed on stderr."""
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), patch.object(cli, "FREE_WAIT", 0), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            return cli.main(["--project", str(root), "run", *arguments]), error.getvalue()

    def measure(self, label, *seconds, outcome="released", keys=None):
        for held in seconds:
            event = {"event": "ended"} if keys is None else {"event": "device-lane-passed", "devices": keys}
            resources.append_log({**event, "identity": str(uuid.uuid4()), "pid": 1, "kind": "heavy",
                                  "label": label[:resources.LABEL_LIMIT], "outcome": outcome, "slots": [0],
                                  "held": held})
