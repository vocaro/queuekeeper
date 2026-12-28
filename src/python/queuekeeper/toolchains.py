"""Declared host-tool verification, also sent as a standalone program to another Mac."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time


NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*\Z")
# How a verify may constrain the version its command prints, one of them at most, and how a report says each.
RULES = {"atLeast": "{} or newer", "version": "{}"}


def absolute(value):
    return isinstance(value, str) and bool(value) and (value.startswith("/") or value.startswith("~/")) and "\0" not in value


INSTALL_FIELDS = {
    "brew": {"package"}, "brew-cask": {"package"},
    "download": {"url", "sha256", "version", "directory"},
    "command": {"install"}, "script": {"script"},
}
OPTIONAL_FIELDS = {"command": {"fetch"}}
OWNER_ACTIONS = {"administrator", "license", "interactive"}


def argv(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(word, str) and word and "\0" not in word for word in value)


def dependencies(tools):
    """Order each declaration's tools, preserving declaration order when independent."""
    pending = dict(tools)
    ordered = []
    while pending:
        ready = [name for name, settings in pending.items()
                 if all(after in ordered for after in settings.get("after", []))]
        if not ready:
            raise ValueError("Toolchain dependency cycle: " + ", ".join(pending))
        for name in ready:
            ordered.append(name)
            del pending[name]
    return ordered


def validate_install(name, settings, tools):
    provider = settings.get("provider")
    expected = INSTALL_FIELDS.get(provider) if isinstance(provider, str) else None
    if "provider" in settings and expected is None:
        raise ValueError(f"{name}.provider is unknown")
    extra = set(settings) - {"verify", "after"}
    if expected is None:
        if extra:
            raise ValueError(f"{name} needs a provider for installation fields")
    elif not expected <= extra or extra - (expected | {"provider", "needs"} | OPTIONAL_FIELDS.get(provider, set())):
        raise ValueError(f"{name} must supply the fields for provider {provider}")
    after = settings.get("after", [])
    if (not isinstance(after, list) or not all(isinstance(item, str) and item in tools for item in after)
            or len(after) != len(set(after))):
        raise ValueError(f"{name}.after must list distinct tools in the same toolchain")
    needs = settings.get("needs", [])
    if (not isinstance(needs, list) or not all(isinstance(item, str) and item in OWNER_ACTIONS for item in needs)
            or len(needs) != len(set(needs))):
        raise ValueError(f"{name}.needs must list distinct owner actions")
    if provider in ("brew", "brew-cask"):
        if not isinstance(settings["package"], str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@+-]*(?:/[a-zA-Z0-9][a-zA-Z0-9_.@+-]*)*", settings["package"]):
            raise ValueError(f"{name}.package must name a Homebrew package")
        wanted = settings["verify"].get("version") if isinstance(settings["verify"], dict) else None
        if isinstance(wanted, str) and VERSION.fullmatch(wanted):
            series = re.search(r"@([0-9]+(?:\.[0-9]+)*)\Z", settings["package"])
            if not series or not has_prefix(series[1], wanted):
                raise ValueError(f"{name}.verify.version {wanted} is more than Homebrew's {settings['package']} promises: "
                                 "name a versioned package, such as node@26 for version 26, or use the download provider")
    if provider == "command":
        for field in ("install", "fetch"):
            command = settings.get(field)
            if field in settings and (not argv(command) or ("/" in command[0] and not absolute(command[0]))):
                raise ValueError(f"{name}.{field} needs an argv with a bare or absolute executable")
    if provider == "script":
        script = settings["script"]
        if (not isinstance(script, str) or not script or "\0" in script or "\n" in script
                or PurePosixPath(script).is_absolute() or script.startswith("~")
                or any(part in ("", ".", "..", ".git") for part in script.split("/"))):
            raise ValueError(f"{name}.script must name a tracked project-relative file")
    if provider == "download":
        from urllib.parse import urlsplit
        url = settings["url"]
        if (not isinstance(url, str) or not url.startswith("https://") or any(c.isspace() for c in url)
                or not urlsplit(url).hostname or urlsplit(url).username):
            raise ValueError(f"{name}.url must be an HTTPS download URL")
        if not isinstance(settings["sha256"], str) or not re.fullmatch(r"[0-9a-fA-F]{64}", settings["sha256"]):
            raise ValueError(f"{name}.sha256 must contain 64 hexadecimal digits")
        if not isinstance(settings["version"], str) or not settings["version"].strip() or "\0" in settings["version"]:
            raise ValueError(f"{name}.version must name the download's version")
        if not absolute(settings["directory"]):
            raise ValueError(f"{name}.directory must name an absolute or ~/ installation directory")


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
            if not NAME.fullmatch(tool) or not isinstance(settings, dict) or "verify" not in settings:
                raise ValueError(f"{name} must declare verify")
            validate_install(name, settings, tools)
            verify = settings["verify"]
            if not isinstance(verify, dict) or set(verify) not in (
                    {"path"}, {"command"}, *({"command", rule} for rule in RULES),
                    *({"command", rule, "precededBy"} for rule in RULES), {"python", "imports"}):
                raise ValueError(f"{name}.verify needs a path, a command with at most one of {' and '.join(RULES)} "
                                 "and with it an optional precededBy, or python and imports")
            if "path" in verify and not absolute(verify["path"]):
                raise ValueError(f"{name}.verify.path must be absolute or start with ~/")
            if "command" in verify:
                command = verify["command"]
                if (not isinstance(command, list) or not command or not all(isinstance(x, str) and x and "\0" not in x for x in command)
                        or ("/" in command[0] and not absolute(command[0]))):
                    raise ValueError(f"{name}.verify.command needs an argv with a bare or absolute executable")
            if "python" in verify:
                python, modules = verify["python"], verify["imports"]
                if (not isinstance(python, str) or not python or "\0" in python
                        or ("/" in python and not absolute(python))):
                    raise ValueError(f"{name}.verify.python needs a bare or absolute interpreter")
                if (not isinstance(modules, list) or not modules
                        or not all(isinstance(module, str) and MODULE.fullmatch(module) for module in modules)):
                    raise ValueError(f"{name}.verify.imports must list one or more dotted Python module names")
            rule = next((rule for rule in RULES if rule in verify), None)
            if rule and (not isinstance(verify[rule], str) or not VERSION.fullmatch(verify[rule])):
                raise ValueError(f"{name}.verify.{rule} must be a dotted numeric version")
            if "precededBy" in verify and (not isinstance(verify["precededBy"], str) or not verify["precededBy"].strip()):
                raise ValueError(f"{name}.verify.precededBy must be the text the command prints before its version")
        dependencies(tools)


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


def has_prefix(version, prefix):
    """Whether version begins with prefix, by whole components: 3.12.4 begins with 3.12, not with 3.1."""
    return numbers(version)[:len(numbers(prefix))] == numbers(prefix)


def requirement(verify):
    """The version that verify requires, as a report says it, or None."""
    return next((words.format(verify[rule]) for rule, words in RULES.items() if rule in verify), None)


def meets(verify, found):
    return has_prefix(found, verify["version"]) if "version" in verify else at_least(found, verify["atLeast"])


def check_imports(path, modules, env):
    """Check each module with the selected interpreter, within the usual per-tool timeout."""
    result = {"path": path, "imports": modules, "verdict": "unverified"}
    deadline = time.monotonic() + 15
    for module in modules:
        failure = {**result, "failedModule": module,
                   "remediation": f"Make {module} importable in {path} and repeat the check"}
        try:
            done = subprocess.run(
                [path, "-B", "-c", "import importlib, sys; importlib.import_module(sys.argv[1])", module],
                cwd=Path.home(), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                errors="replace", timeout=max(0, deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired):
            return failure
        if done.returncode:
            return {**failure, "exitStatus": done.returncode}
    return {**result, "verdict": "ok"}


def printed_version(output, preceded_by=None):
    """The first number a tool prints, which is its version, or the first after preceded_by, or None. A tool that prints
    another number first needs preceded_by: `q2 (quarto 2) 2.0.55`."""
    if preceded_by is not None:
        _, found, output = output.partition(preceded_by)
        if not found: return None
    match = re.search(r"(?<![\w.])v?([0-9]+(?:\.[0-9]+)*)(?![\w.])", output)
    return match and match.group(1)


def check_tool(verify, env):
    if "path" in verify:
        path = os.path.expanduser(verify["path"])
        return {"path": path, "verdict": "ok" if Path(path).exists() else "missing"}
    executable = verify["python"] if "python" in verify else verify["command"][0]
    path = shutil.which(os.path.expanduser(executable), path=env.get("PATH", os.defpath))
    if path is None:
        result = {"verdict": "missing", "executable": executable}
        if "/" not in executable:
            known = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]
            found = shutil.which(executable, path=os.pathsep.join(known))
            if found:
                result.update(verdict="off PATH", path=found)
        if "imports" in verify:
            result.update(imports=verify["imports"], remediation=f"Put {executable} on the toolchain's effective PATH")
        return result
    if not Path(path).is_absolute():
        return {"verdict": "unverified", "path": path}
    if "imports" in verify:
        return check_imports(path, verify["imports"], env)
    command = verify["command"]
    result = {"path": path, "verdict": "unverified"}
    try:
        done = subprocess.run([path, *command[1:]], cwd=Path.home(), env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return result
    if done.returncode:
        return {**result, "exitStatus": done.returncode}
    if requirement(verify):
        # Some version commands write to stderr (Java).
        found = printed_version(done.stdout + "\n" + done.stderr, verify.get("precededBy"))
        if found is None:
            return {**result, "requires": requirement(verify)}
        return {**result, "version": found, "requires": requirement(verify),
                "verdict": "ok" if meets(verify, found) else "wrong version"}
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


def valid_reading(result, verify):
    if not (isinstance(result, dict) and result.get("verdict") in ("ok", "missing", "off PATH", "unverified", "wrong version")
            and all(isinstance(result[key], str) for key in ("path", "executable", "requires", "version",
                                                             "failedModule", "remediation") if key in result)
            and ("imports" not in result or result["imports"] == verify.get("imports", []))
            and result.get("requires", requirement(verify)) == requirement(verify)
            and ("version" not in result or "requires" in result)
            and ("exitStatus" not in result or type(result["exitStatus"]) is int)):
        return False
    if result["verdict"] in ("ok", "wrong version"):
        if not os.path.isabs(result.get("path", "")):
            return False
        if "imports" in verify and (result.get("imports") != verify["imports"] or "failedModule" in result):
            return False
        if requirement(verify):
            found = result.get("version")
            if not found or not VERSION.fullmatch(found) or meets(verify, found) != (result["verdict"] == "ok"):
                return False
    return True


def complete(declarations, results):
    return isinstance(results, dict) and set(results) == set(declarations) and all(
        isinstance(results[label], dict) and set(results[label]) == set(entry["tools"]) and all(
            valid_reading(results[label][name], settings["verify"]) for name, settings in entry["tools"].items())
        for label, entry in declarations.items())


def passed(results):
    return all(result["verdict"] == "ok" for tools in results.values() for result in tools.values())


def lines(results):
    for label, tools in results.items():
        for name, result in tools.items():
            detail = result.get("path", result.get("executable", ""))
            if "version" in result:
                detail += f" ({result['version']}, requires {result['requires']})"
            elif "requires" in result and result["verdict"] == "unverified" and "exitStatus" not in result:
                detail += f" (printed no version; requires {result['requires']})"
            if "imports" in result:
                detail += " (imports " + ", ".join(result["imports"]) + ")"
            if "failedModule" in result:
                detail += f"; failed import {result['failedModule']}"
            if "remediation" in result:
                detail += f". {result['remediation']}"
            if "exitStatus" in result:
                detail += f" (check exited {result['exitStatus']})"
            if result["verdict"] == "off PATH":
                detail += " (add its directory to the toolchain paths)"
            yield f"{label}: {name}: {result['verdict']} {detail}".rstrip()


def record_directory():
    return (Path(os.environ["HEAVY_SLOT_DIR"]) if os.environ.get("HEAVY_SLOT_DIR") else
            Path.home() / "Library/Application Support/queuekeeper") / "toolchains"


def recorded(project, declarations):
    results = {}
    for label, entry in declarations.items():
        key = hashlib.sha256(json.dumps([project, label]).encode()).hexdigest()
        try:
            record = json.loads((record_directory() / f"{key}.json").read_text())
        except (OSError, ValueError):
            continue
        digest = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        if isinstance(record, dict) and record.get("declarationSHA256") == digest and complete({label: entry}, {label: record.get("tools")}):
            results[label] = record["tools"]
    return results


def keep(project, revision, results, directory=None, *, declarations=None):
    """Keep only the latest advisory reading per project and label, never trust it in place of a fresh check."""
    if directory is None:
        directory = record_directory()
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
    if request.get("recorded"):
        results = recorded(request["project"], request["toolchains"])
    else:
        declarations = request["toolchains"]
        results = (verify(declarations, environment(declarations, os.environ)) if request.get("combined")
                   else verify_each(declarations, os.environ))
        keep(request["project"], request["revision"], results, declarations=declarations)
    if request.get("requirePassed"):
        if complete(request["toolchains"], results) and passed(results):
            print("toolchains ready")
        else:
            print("; ".join(lines(results)))
            raise SystemExit(78)
    else:
        print(json.dumps(results))
