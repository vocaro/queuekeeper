#!/usr/bin/env python3
"""Qualify system Settings on real speech-warmed template copies, under qk admission."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper.checkout import activate
activate(ROOT)
from queuekeeper_mobile.devices import Record
from queuekeeper_apple.simulators.pool import Pool, saved_voiceover_on


def inventory(pool):
    record = Record()
    devices = Pool(pool, owner="settings-template-probe").listing()
    entries = record.load()["devices"]
    return [{**device, "runtime": runtime, "record": entries.get(device["name"]),
             "savedVoiceOverOn": saved_voiceover_on(Path(device["dataPath"]))}
            for runtime, values in devices["devices"].items() for device in values
            if device["name"].startswith(pool + " ")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", default="Queuekeeper")
    parser.add_argument("--device", default="iPad-Pro-11-inch-M5-12GB")
    parser.add_argument("--runtime", default="iOS-27-0")
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
    results = Path(os.environ.get("QUEUEKEEPER_RESULTS_DIR", ROOT / ".build/settings-template-probe")) / run
    results.mkdir(parents=True, exist_ok=True)
    project = ROOT / ".build/settings-template-probe-project"
    project.mkdir(parents=True, exist_ok=True)
    for name in ("project.yml", "SettingsTests.swift"):
        shutil.copyfile(Path(__file__).with_name(name), project / name)
    metadata = {"host": platform.node(), "toolkitRevision": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "options": vars(args), "before": inventory(args.pool)}
    receipt = results / "qualification.json"
    print(f"Settings template qualification: {receipt}", flush=True)
    receipt.write_text(json.dumps(metadata, indent=2) + "\n")
    command = [sys.executable, str(ROOT / "scripts/qk"), "apple", "simulator-tests", "-C", str(project),
               "--scheme", "SettingsTemplateProbe", "--xcode-project", "SettingsTemplateProbe.xcodeproj",
               "--xcodegen", "project.yml", "--pool", args.pool, "--device", args.device,
               "--runtime", args.runtime, "--repeat", str(args.repeat), "--template",
               "--logs", str(results / "tests"), "--derived-data", str(project / "DerivedData")]
    try:
        metadata["exitCode"] = subprocess.call(command, cwd=ROOT)
        return metadata["exitCode"]
    finally:
        metadata["after"] = inventory(args.pool)
        receipt.write_text(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
