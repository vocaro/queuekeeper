"""Declared host-tool verification, also sent as a standalone program to another Mac."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*\Z")


def absolute(value):
    return isinstance(value, str) and bool(value) and (value.startswith("/") or value.startswith("~/")) and "\0" not in value


def validate(declarations):
    if not isinstance(declarations, dict):
        raise ValueError("toolchains must be an object keyed by host label")
    for label, entry in declarations.items():
        name = f"toolchains.{label}"
        if not NAME.fullmatch(label) or not isinstance(entry, dict) or set(entry) - {"paths", "tools"}:
            raise ValueError(f"Invalid {name}: use a host label with paths and tools")
        paths = entry.get("paths", [])
        if not isinstance(paths, list) or not all(absolute(path) and ":" not in path for path in paths):
            raise ValueError(f"{name}.paths must list absolute or ~/ executable directories")
        tools = entry.get("tools")
        if not isinstance(tools, dict) or not tools:
            raise ValueError(f"{name}.tools must be a nonempty object")
        for tool, settings in tools.items():
            name = f"toolchains.{label}.tools.{tool}"
            if not NAME.fullmatch(tool) or not isinstance(settings, dict) or set(settings) != {"verify"}:
                raise ValueError(f"{name} must declare verify (installation providers are not yet supported)")
            verify = settings["verify"]
            if not isinstance(verify, dict) or set(verify) not in ({"path"}, {"command"}, {"command", "atLeast"}):
                raise ValueError(f"{name}.verify needs a path or a command and optional atLeast")
            if "path" in verify and not absolute(verify["path"]):
                raise ValueError(f"{name}.verify.path must be absolute or start with ~/")
            if "command" in verify:
                command = verify["command"]
                if (not isinstance(command, list) or not command or not all(isinstance(x, str) and x and "\0" not in x for x in command)
                        or ("/" in command[0] and not absolute(command[0]))):
                    raise ValueError(f"{name}.verify.command needs an argv with a bare or absolute executable")
            if "atLeast" in verify and (not isinstance(verify["atLeast"], str) or not VERSION.fullmatch(verify["atLeast"])):
                raise ValueError(f"{name}.verify.atLeast must be a dotted numeric version")


def required(config, labels):
    return {label: config["toolchains"][label] for label in labels if label in config.get("toolchains", {})}


def environment(declarations, base):
    paths = [os.path.expanduser(path) for entry in declarations.values() for path in entry.get("paths", [])]
    if not paths:
        return dict(base)
    return {**base, "PATH": os.pathsep.join(dict.fromkeys([*paths, *base.get("PATH", os.defpath).split(os.pathsep)]))}


def numbers(version):
    return tuple(int(part) for part in version.split("."))


def at_least(found, wanted):
    actual, minimum = numbers(found), numbers(wanted)
    width = max(len(actual), len(minimum))
    return actual + (0,) * (width - len(actual)) >= minimum + (0,) * (width - len(minimum))


def check_tool(verify, env):
    if "path" in verify:
        path = os.path.expanduser(verify["path"])
        return {"path": path, "verdict": "ok" if Path(path).exists() else "missing"}
    command = verify["command"]
    path = shutil.which(os.path.expanduser(command[0]), path=env.get("PATH", os.defpath))
    if path is None:
        return {"verdict": "missing", "executable": command[0]}
    if not Path(path).is_absolute():
        return {"verdict": "unverified", "path": path}
    result = {"path": path, "verdict": "unverified"}
    try:
        done = subprocess.run([path, *command[1:]], cwd=Path.home(), env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return result
    if done.returncode:
        return {**result, "exitStatus": done.returncode}
    if "atLeast" in verify:
        # Version commands frequently name the program before the number and write to stderr (Java).
        match = re.search(r"(?<![\w.])v?([0-9]+(?:\.[0-9]+)*)(?![\w.])", done.stdout + "\n" + done.stderr)
        if match is None:
            return result
        found = match.group(1)
        return {**result, "version": found, "atLeast": verify["atLeast"],
                "verdict": "ok" if at_least(found, verify["atLeast"]) else "wrong version"}
    return {**result, "verdict": "ok"}


def verify(declarations, env):
    return {label: {tool: check_tool(settings["verify"], env) for tool, settings in entry["tools"].items()}
            for label, entry in declarations.items()}


def verify_each(declarations, base):
    """A setup check qualifies each label independently, even if tools coexist at different paths."""
    results = {}
    for label, entry in declarations.items():
        one = {label: entry}
        results.update(verify(one, environment(one, base)))
    return results


def passed(results):
    return all(result["verdict"] == "ok" for tools in results.values() for result in tools.values())


def lines(results):
    for label, tools in results.items():
        for name, result in tools.items():
            detail = result.get("path", result.get("executable", ""))
            if "version" in result:
                detail += f" ({result['version']}, requires {result['atLeast']} or newer)"
            if "exitStatus" in result:
                detail += f" (check exited {result['exitStatus']})"
            yield f"{label}: {name}: {result['verdict']} {detail}".rstrip()


def keep(project, revision, results, directory=None, *, declarations=None):
    """Keep only the latest advisory reading per project and label, never trust it in place of a fresh check."""
    if directory is None:
        directory = (Path(os.environ["HEAVY_SLOT_DIR"]) if os.environ.get("HEAVY_SLOT_DIR") else
                     Path.home() / "Library/Application Support/queuekeeper") / "toolchains"
    directory.mkdir(parents=True, exist_ok=True)
    for label, tools in results.items():
        key = hashlib.sha256(json.dumps([project, label]).encode()).hexdigest()
        payload = {"project": project, "label": label, "revision": revision, "checkedAt": time.time(),
                   "passed": passed({label: tools}), "tools": tools}
        if declarations is not None:
            payload["declarationSHA256"] = hashlib.sha256(json.dumps(declarations[label], sort_keys=True).encode()).hexdigest()
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as temporary:
            path = Path(temporary.name)
            try:
                json.dump(payload, temporary)
                temporary.flush()
                os.replace(path, directory / f"{key}.json")
            finally:
                path.unlink(missing_ok=True)


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    validate(request["toolchains"])
    results = verify_each(request["toolchains"], os.environ)
    keep(request["project"], request["revision"], results, declarations=request["toolchains"])
    print(json.dumps(results))
