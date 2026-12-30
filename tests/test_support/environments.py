"""A disposable synthetic environment provider and a private physical Mac registry for tests."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from queuekeeper import farm, offload_host as host, resources

USES = ()


CONTRACT = {"version": 1, "os": "macos-15.4", "toolchain": "xcode-16.3", "runnerProtocol": 1,
            "network": "none", "gui": False}
DEFINITION = {"contract": CONTRACT, "capacity": 1, "ownership": "imported", "source": "private-base"}
VM = ("tart", "books-ui-v1")


class Provider:
    """No real images, accounts or platform commands. Only disposable copies have a verify method."""
    def __init__(self):
        self.original = {"id": "private-identity", "stopped": True, "ownership": "imported", "secret": "credential"}
        self.copy = Mock(identity="fresh-copy")
        self.copy.verify.return_value = CONTRACT
        self.cleaned = []

    def inspect(self, provider, source):
        return self.original

    @contextlib.contextmanager
    def disposable(self, provider, source, identity):
        try: yield self.copy
        finally: self.cleaned.append(self.copy.identity)


class PrivateMac(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.here = self.base / "here"
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.here), host.HARDWARE_VARIABLE: "AAAA-1"}))
        self.provider = Provider()
        self.registry = host.EnvironmentRegistry(adapter=self.provider)


COST = {"slots": 2, "memoryGiB": 4, "diskGiB": 8}
BUDGET = {"vmCount": 1, "memoryGiB": 8, "diskMarginGiB": 10,
          "profiles": {"tart:books-ui-v1": COST, "tart:other": COST, "tart:cli-v1": COST}}


KERNEL_START = host.kernel_start


class AdmissionMac(PrivateMac):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOTS": "4", "HEAVY_SLOTS_MAX": "6",
            "HEAVY_SETTLE_SECONDS": "0", "HEAVY_POLL_SECONDS": "0.01", "QUEUEKEEPER_GATE_LOCK_FILE": str(self.base / "gate")}))
        self.enterContext(patch.object(host, "output", side_effect=lambda command, *args, **kwargs: (
            "synthetic-boot" if command[-1] == "kern.bootsessionuuid" else str(16 << 30))))
        self.enterContext(patch.object(host, "kernel_start", return_value="1.000001"))
        self.enterContext(patch.object(host, "environment_space", return_value=(200, 100)))
        self.enterContext(patch.object(host, "memory_level", return_value=1))
        self.enterContext(patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)))
        self.enterContext(patch.object(resources, "memory_level", return_value=1))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.here.mkdir(exist_ok=True)
        self.policy = self.here / host.ENVIRONMENT_LIMITS
        self.policy.write_text(json.dumps(BUDGET))
        self.first = self.add(VM)
        self.second = self.add(("tart", "other"))
        self.provider.copy.verify.reset_mock()
        self.provider.cleaned.clear()

    def real_processes(self):
        """A context in which a queued request's process can be told from one that ended, as setUp's single start
        for every process cannot."""
        return patch.object(host, "kernel_start", KERNEL_START)

    def add(self, key):
        found = self.registry.change("add", *key, dict(DEFINITION, capacity=2))
        return self.registry.find(found, key)

    def claim(self, item):
        return resources.EnvironmentClaim(self.registry, item, parent_id=self.registry.parent)


class Crash(BaseException):
    pass


class LifecycleProvider(Provider):
    def __init__(self):
        super().__init__()
        self.resource = None
        self.events = []
        self.crash = None
        self.quiescent = True
        self.identity = "object-incarnation-1"

    def step(self, operation, timeout):
        assert 0 < timeout <= 86400
        self.events.append(operation)
        if self.crash == operation: raise Crash(operation)

    def create(self, attempt, *, timeout):
        self.resource = dict(name=attempt["name"], marker=attempt["marker"], identity=self.identity, state="stopped")
        self.step("create", timeout)
        return self.identity

    def observe(self, attempt, *, timeout):
        self.step("observe", timeout)
        absent = {"state": "absent", **{key: attempt[key] for key in ("identity", "name", "marker")}}
        return dict(self.resource or absent, quiescent=self.quiescent)

    def run(self, attempt, *, timeout):
        self.compare(attempt)
        self.resource["state"] = "running"
        self.step("run", timeout)
        return {"exitCode": 0, "secret": "not a public result"}

    def compare(self, attempt):
        if not self.resource or any(self.resource[key] != attempt[key] for key in ("identity", "marker", "name")):
            raise ValueError("incarnation changed")

    def collect(self, attempt, *, timeout):
        self.compare(attempt)
        self.step("collect", timeout)
        return {"complete": True, "artifact": "private-log"}

    def dispose(self, attempt, *, timeout):
        self.compare(attempt)
        self.resource = None
        self.step("dispose", timeout)


PEER = {"name": "worker", "ssh": "worker.invalid", "id": "BBBB-2", "state": farm.ACTIVE}
HERE = {"name": "here", "ssh": None, "id": "AAAA-1", "state": farm.ACTIVE}
FREE = {"slots": 4, "slotsMax": 6, "busy": [], "busyLimit": 80, "cpuBusy": 20,
        "takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False},
        "labels": [], "screen": {"state": "locked"}}


def lane(**options):
    return {"run": {"command": ["test"], "isolation": {"kind": "clean-vm", "profile": VM[1]}, **options}}


def reading(parent, **changes):
    provider, profile = VM
    item = {"provider": provider, "profile": profile, "revision": 1, "ownership": "imported",
            "verifiedAt": "2026-12-19T00:00:00Z", "capacity": 1, "paused": False,
            "contract": dict(CONTRACT, gui=True), "state": "ready", "inUse": 0, "uncertain": 0}
    placement = {**BUDGET, "version": 1, "vmInUse": 0, "memoryInUseGiB": 0, "memoryPressure": 1,
                 "diskReservedGiB": 0, "diskTotalGiB": 200, "diskFreeGiB": 100}
    return {**FREE, "environments": {"version": 1, "parentId": parent["id"], "revision": 1,
                                     "registrations": [item]}, "environmentPlacement": placement, **changes}
