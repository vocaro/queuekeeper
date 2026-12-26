"""The Android plugin's keys in queuekeeper.json: the project's Gradle build and its emulator pool's name.

    "android": {"directory": "android", "module": "app", "variant": "debug", "gradleArguments": ["--offline"]},
    "emulatorPool": "ExampleProject"

directory is the Gradle project's folder in the checkout, the one with gradlew, by default its root; module is the
application module whose app and instrumented tests `qk android emulator-tests` builds and runs, by default app; variant
is the build variant, by default debug; gradleArguments go on every Gradle command. emulatorPool names the project's
pool, whose members are its emulators named `POOL LABEL N` (emulators/pool.py).

    "android": {"cargo": {"ndk": "29.0.14206865", "api": 24, "files": ["tests/fixtures"], "pass": ["EXAMPLE_*"],
                          "environment": {"EXAMPLE_REPOSITORY": "{checkout}"}}}

cargo is what `qk android cargo` builds with and what its programs need on the emulator (cargo.py): ndk, the NDK's
version, by default the newest on the Mac; api, the API level, by default 24; files, the checkout's files and folders
to copy there, each at its own path in the copy of the checkout; pass, the variables the programs get from this Mac,
by name or as a PREFIX_* pattern, where the path of a file or folder is copied and becomes its copy's; and environment,
the variables they always get, where {checkout} is the copy of the checkout.

    "emulatorRetention": {"deleteUnused": true, "unusedDays": 14}

emulatorRetention is the pool's retention policy (owner's decision on vocaro/queuekeeper#245, 2026-11-24). With
deleteUnused true, `qk android emulator-pool reap` deletes, on a Mac whose AVD inventory reads as verified, a member
whose recorded last use is more than unusedDays old, and a template whose kind has no member left, never the pool's last
template, and records each deletion. After live farm qualification, deleteUnused is true when left out, and
unusedDays 14.
"""
from pathlib import Path
import re

from queuekeeper import plugins
from queuekeeper.config import queuekeeper_at

KEYS = {"directory", "module", "variant", "gradleArguments", "cargo"}
CARGO = {"ndk": None, "api": 24, "files": [], "pass": [], "environment": {}}
VARIABLE = r"[A-Za-z_][A-Za-z0-9_]*"
DEFAULTS = {"directory": ".", "module": "app", "variant": "debug", "gradleArguments": []}


def android(declared):
    if not isinstance(declared, dict) or set(declared) - KEYS:
        raise ValueError(f"android supports only {', '.join(sorted(KEYS))}")
    for key in ("directory", "module", "variant"):
        if key in declared and (not isinstance(declared[key], str) or not declared[key].strip()):
            raise ValueError(f"android.{key} must be a nonempty string")
    directory = declared.get("directory", ".")
    if Path(directory).is_absolute() or ".." in Path(directory).parts:
        raise ValueError("android.directory is a path inside the checkout")
    if "module" in declared and not re.fullmatch(r"[\w.-]+(?::[\w.-]+)*", declared["module"]):
        raise ValueError("android.module is a Gradle project path without its leading colon, such as app or "
                         "feature:reader")
    if "variant" in declared and not re.fullmatch(r"[a-z][A-Za-z0-9]*", declared["variant"]):
        raise ValueError("android.variant is a build variant's name, such as debug or freeDebug")
    arguments = declared.get("gradleArguments", [])
    if not isinstance(arguments, list) or any(not isinstance(word, str) or not word for word in arguments):
        raise ValueError("android.gradleArguments is a list of words, never shell source")
    if "cargo" in declared: check_cargo(declared["cargo"])


def check_cargo(declared):
    if not isinstance(declared, dict) or set(declared) - CARGO.keys():
        raise ValueError(f"android.cargo supports only {', '.join(sorted(CARGO))}")
    if "ndk" in declared and not (isinstance(declared["ndk"], str) and re.fullmatch(r"\d+(\.\d+){2}", declared["ndk"])):
        raise ValueError("android.cargo.ndk is an NDK's whole version, such as 29.0.14206865")
    if "api" in declared and (type(declared["api"]) is not int or declared["api"] < 1):
        raise ValueError("android.cargo.api is an API level, such as 24")
    files = declared.get("files", [])
    if not isinstance(files, list) or any(not isinstance(name, str) or not Path(name).parts or Path(name).is_absolute()
                                          or ".." in Path(name).parts for name in files):
        raise ValueError("android.cargo.files is a list of paths inside the checkout")
    names = declared.get("pass", [])
    if not isinstance(names, list) or any(not isinstance(name, str) or not re.fullmatch(VARIABLE + r"\*?", name)
                                          for name in names):
        raise ValueError("android.cargo.pass is a list of variables' names, each whole or as the start of names and *, "
                         "such as EXAMPLE_*")
    environment = declared.get("environment", {})
    if not isinstance(environment, dict) or any(not re.fullmatch(VARIABLE, name) or not isinstance(value, str)
                                                for name, value in environment.items()):
        raise ValueError("android.cargo.environment gives variables' names their values, as text")


def emulator_pool(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or "/" in value:
        raise ValueError("emulatorPool must be a nonempty name, such as the project's")


RETENTION_KEYS = {"deleteUnused", "unusedDays"}
DELETE_UNUSED = True
UNUSED_DAYS = 14


def emulator_retention(value):
    if not isinstance(value, dict) or set(value) - RETENTION_KEYS:
        raise ValueError(f"emulatorRetention supports only {', '.join(sorted(RETENTION_KEYS))}")
    if "deleteUnused" in value and type(value["deleteUnused"]) is not bool:
        raise ValueError("emulatorRetention.deleteUnused is true or false")
    if "unusedDays" in value and (type(value["unusedDays"]) is not int or value["unusedDays"] < 1):
        raise ValueError("emulatorRetention.unusedDays is a whole number of days, at least 1")


def retention(config):
    """The project's emulatorRetention, checked, with its defaults filled in: on, and 14 days."""
    declared = (config or {}).get("emulatorRetention", {})
    emulator_retention(declared)
    return {"deleteUnused": DELETE_UNUSED, "unusedDays": UNUSED_DAYS, **declared}


def configured(config):
    """The project's android settings with the defaults filled in."""
    return {**DEFAULTS, **((config or {}).get("android") or {})}


def cargo(config):
    """The project's android.cargo settings with the defaults filled in."""
    return {**CARGO, **configured(config).get("cargo", {})}


# The words of a command that reach an emulator or a device: adb, whose server listens on localhost:5037 and starts
# outside any sandbox, the emulator and the commands that run the project's emulator pool. Gradle alone is not one: on
# 2026-11-19, on macOS 27.2, a Gradle build ran in a sandbox given write ["~/.gradle"] and network ["localhost"].
ANDROID_WORDS = frozenset({"adb", "emulator", "emulator-tests", "emulator-pool", "avdmanager"})


def sandbox_refusal(lane):
    """Why the lane cannot run in a sandbox (queuekeeper.sandbox), or None: a lane whose command or compileFirst runs
    adb, the emulator or the emulator pool's commands reaches emulators and devices through adb's server and writes
    ~/.android and the emulators' disks. Such a lane runs unsandboxed. A command is read word by word, so a script
    that runs adb is not caught here."""
    words = {Path(word).name for word in [*lane.get("command", []), *lane.get("compileFirst", [])]
             if isinstance(word, str)}
    # Cargo alone builds and tests for this Mac, and reaches no emulator.
    cargo = any(queuekeeper_at(lane.get(part), "android", "cargo") is not None for part in ("command", "compileFirst"))
    found = sorted(words & ANDROID_WORDS | ({"qk android cargo"} if cargo else set()))
    if found:
        return (f"its command runs {', '.join(found)}, which reaches emulators and devices through adb's server and "
                "writes ~/.android")
    return None


def register():
    plugins.CONFIG_KEYS.update(android=android, emulatorPool=emulator_pool, emulatorRetention=emulator_retention)
    if sandbox_refusal not in plugins.SANDBOX_REFUSALS: plugins.SANDBOX_REFUSALS.append(sandbox_refusal)
