"""A disposable synthetic environment provider and a private physical Mac registry for tests."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from queuekeeper import offload_host as host, resources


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
          "profiles": {"tart:books-ui-v1": COST, "tart:other": COST, "users:cli-v1": COST}}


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

    def add(self, key):
        found = self.registry.change("add", *key, dict(DEFINITION, capacity=2))
        return self.registry.find(found, key)

    def claim(self, item):
        return resources.EnvironmentClaim(self.registry, item, parent_id=self.registry.parent)
