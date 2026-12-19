"""A disposable synthetic environment provider and a private physical Mac registry for tests."""
import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from queuekeeper import offload_host as host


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
