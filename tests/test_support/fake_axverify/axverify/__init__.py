"""A stand-in for AXVerify's package, for tests of the Apple plugin's `--voiceover` delegation.

It follows the interface AXVerify documents for its live runner (`voiceover.simulator_runner`, API_VERSION 1),
and records that it was imported, so that a test can show an ordinary run never loads it. It is no copy of the runner."""
import os
from pathlib import Path

__version__ = "0.0.0-test"
if os.environ.get("FAKE_STATE"): (Path(os.environ["FAKE_STATE"]) / "axverify-imported").touch()
