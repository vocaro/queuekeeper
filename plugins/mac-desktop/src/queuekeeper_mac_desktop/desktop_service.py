"""Protected guest desktop broker and console protocol.

The broker runs in the disposable guest under a separate, privileged identity.
Project processes never receive its authentication key or write its journal.
No platform operations occur when this module is imported.
"""
import base64
import ctypes
import math
import pwd
import selectors
import signal
import socket
import struct
import subprocess
import sys
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

LIMIT = 64 * 1024
WORK_LIMIT = 256 * 1024 * 1024 * 4 // 3 + 1024 * 1024
MAX_CHALLENGES = 128
SOCKET_PATH = "/var/run/queuekeeper-desktop/control.sock"
RPC_AGENT = "/Library/Application Support/Queuekeeper/tart-guest-agent"
RELAY = "/Users/qk-test/.qk-guest"
ROOT = "/Library/Application Support/Queuekeeper/Desktop"
STATE = "/var/db/queuekeeper-desktop"
PROTOCOLS = {"desktop-v1-ui", "desktop-v1-books", "desktop-v1-picker"}
GRANTS = ["automation", "accessibility", "screen-capture"]
PHRASE = "The silver moon rises over the quiet lake"
EMPTY_LIBRARY = {"source": "Books", "signedIn": False, "iCloudSync": False, "items": []}
BASE = {"protocol", "attempt", "lease"}
TOKEN = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{64}")


class Refused(ValueError):
    """Only fixed, sanitized codes leave the protected broker, and the names of processes that a test left running."""
    def __init__(self, code, left=()):
        self.code = code
        self.left = [re.sub(r"[^A-Za-z0-9 ._()-]", "?", name)[:60] for name in left][:3]
        super().__init__(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def seal(key, value):
    return {"message": value, "mac": hmac.new(bytes.fromhex(key), canonical(value), hashlib.sha256).hexdigest()}


def unseal(key, envelope):
    if (not isinstance(envelope, dict) or set(envelope) != {"message", "mac"}
            or not isinstance(envelope["message"], dict) or not isinstance(envelope["mac"], str)
            or not hmac.compare_digest(seal(key, envelope["message"])["mac"], envelope["mac"])):
        raise Refused("authentication-required")
    return envelope["message"]


def same(value, expected):
    return canonical(value) == canonical(expected)


def require(value, expected):
    if not isinstance(value, dict) or any(key not in value or not same(value[key], want) for key, want in expected.items()):
        raise Refused("observation-refused")


def token(value):
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def positive(value):
    if type(value) is not int or value <= 0:
        raise Refused("observation-refused")
    return value


def fixture_bytes(book, encoded):
    if (not isinstance(book, dict) or set(book) != {"id", "name", "sha256"}
            or not isinstance(book["id"], str) or not isinstance(book["sha256"], str)
            or not SHA.fullmatch(book["sha256"])):
        raise Refused("fixture-mismatch")
    try:
        if str(uuid.UUID(book["id"])) != book["id"] or book["name"] != book["id"] + ".epub":
            raise ValueError()
        data = base64.b64decode(encoded, validate=True)
        if not 0 < len(data) <= LIMIT or hashlib.sha256(data).hexdigest() != book["sha256"]:
            raise ValueError()
    except (TypeError, ValueError):
        raise Refused("fixture-mismatch") from None
    return data


class Journal:
    """One clone, one durable lease; the directory is inaccessible to the workload."""
    def __init__(self, directory, *, owner=None, name="lease.json"):
        self.directory = Path(directory)
        self.owner = os.getuid() if owner is None else owner
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner or info.st_mode & 0o077:
            raise Refused("unsafe-journal")
        self.path = self.directory / name

    def load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1
                    or info.st_mode & 0o077 or not 0 < info.st_size <= LIMIT):
                raise Refused("unsafe-journal")
            record = json.load(stream)
            if not isinstance(record, dict):
                raise Refused("unsafe-journal")
            return record

    def save(self, record):
        raw = canonical(record)
        if len(raw) > LIMIT:
            raise Refused("journal-limit")
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".lease-", delete=False) as stream:
            path = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(path, self.path)
                fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                path.unlink(missing_ok=True)


def local_login_identity(uid, *, home=Path("/Users/qk-test"), read=None):
    """Return a scoped identity digest, never an account or app history claim."""
    if read is None:
        def read():
            return subprocess.run(["/usr/bin/dscl", ".", "-read", "/Users/qk-test",
                                   "GeneratedUID", "UniqueID", "NFSHomeDirectory"],
                                  capture_output=True, text=True, check=True, timeout=5).stdout
    try:
        lines = read().splitlines()
        fields = dict(line.split(": ", 1) for line in lines)
        if len(lines) != 3 or set(fields) != {"GeneratedUID", "UniqueID", "NFSHomeDirectory"}:
            return None
        guid = str(uuid.UUID(fields["GeneratedUID"]))
        if guid == str(uuid.UUID(int=0)) or fields["UniqueID"] != str(uid) or fields["NFSHomeDirectory"] != str(home):
            return None
        info = home.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            return None
        # Device numbers may change across boots. Directory inode and creation
        # time are continuity hints, never evidence of an empty or unused home.
        birth = getattr(info, "st_birthtime_ns", None)
        if birth is None:
            birth = int(info.st_birthtime * 1_000_000_000)
        if info.st_ino <= 0 or birth <= 0:
            return None
        return hashlib.sha256(canonical([uid, guid, info.st_ino, birth])).hexdigest()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


class LoginCheckpoint:
    """Root-owned checkpoint of login continuity since the broker observed it."""
    def __init__(self, journal, observe):
        self.marker = Journal(journal.directory, owner=journal.owner, name="login.json")
        self.observe = observe
        if self.marker.load() is None:
            # Do not retrospectively establish continuity for a used lease.
            identity = observe() if journal.load() is None else None
            self.marker.save({"identity": identity})

    def status(self):
        marker = self.marker.load()
        current = self.observe()
        if (not isinstance(marker, dict) or set(marker) != {"identity"}
                or not isinstance(marker["identity"], str) or not SHA.fullmatch(marker["identity"])
                or not isinstance(current, str) or not SHA.fullmatch(current)):
            return "unknown"
        return "matched" if hmac.compare_digest(marker["identity"], current) else "changed"


class Service:
    """The transaction coordinator; platform effects are confined to its adapter.

    The adapter supplies independent observations and performs bounded native
    operations. No expected fixture text or policy value is a substitute for it.
    """
    def __init__(self, journal, adapter, policy, runner, *, clock=time.monotonic, login_checkpoint=None):
        self.journal, self.adapter, self.policy, self.runner = journal, adapter, policy, runner
        self.clock = clock
        self.login_checkpoint = login_checkpoint
        self.record = journal.load()
        self.deadline = None
        self.recovery_attempted = False
        if self.record and self.record["phase"] != "restored":
            # A restarted broker cannot establish continuity. Only restoration
            # of its recorded original state is legal from this point.
            self.record["failure"] = "broker-interrupted"
            self.persist()

    def starting_conditions(self):
        lease = "no-lease-record" if self.record is None else (
            "restored" if self.record["phase"] == "restored" else "unresolved")
        facts = {"brokerLease": lease, "loginContinuity": self.login_checkpoint.status() if self.login_checkpoint else "unknown",
                 "applicationHistory": "unknown"}
        if self.policy["mode"] == "books":
            facts.update(booksAccount="unknown", booksSync="unknown", booksLibrary="unknown")
        if self.policy["mode"] == "picker":
            facts.update(documentsConsent="unknown", notificationSuppression="unknown", panelOwnership="unknown")
        return facts

    def persist(self):
        self.journal.save(self.record)

    def latch(self, reason):
        if self.record and self.record["phase"] != "restored":
            self.record["failure"] = self.record.get("failure") or reason
            self.persist()

    def authenticate(self, request, *, restoring=False):
        if (not isinstance(request, dict) or request.get("protocol") not in PROTOCOLS
                or any(not token(request.get(k)) for k in ("attempt", "lease", "challenge"))):
            raise Refused("invalid-request")
        if self.record is None:
            if request.get("operation") != "reserve":
                raise Refused("no-lease")
            return
        require(request, self.record["base"])
        if request["challenge"] in self.record["challenges"]:
            raise Refused("replayed-challenge")
        if len(self.record["challenges"]) >= MAX_CHALLENGES:
            raise Refused("challenge-limit")
        self.record["challenges"].append(request["challenge"])
        self.persist()
        if restoring:
            # A recovering parent may have only the base identity. Any additional
            # identifiers it supplies must agree with the journal.
            require(request, {key: value for key, value in self.record["binding"].items() if key in request})
        else:
            if (self.record.get("failure") or self.record["phase"] == "restoring"
                    or self.deadline is None or self.clock() >= self.deadline):
                self.latch("lease-expired-or-interrupted")
                raise Refused("lease-expired-or-interrupted")
            if request.get("operation") != "reserve":
                require(request, self.record["binding"])

    def response(self, request, fields):
        keys = BASE | {"operation", "challenge"}
        binding = {} if self.record is None else self.record["binding"]
        return {**{key: request[key] for key in keys}, **binding, **fields}

    def observe(self, *, reserve=False):
        current = self.adapter.observe()
        require(current, {
            "held": True, "exclusive": True, "active": True, "unlocked": True,
            "awake": True, "virtual": True, "displayAssertion": True, "guarded": True,
            "notificationsAbsent": True, "uninterrupted": True,
            "uid": self.policy["uid"], "consoleUid": self.policy["uid"],
            "dedicated": True, "standard": True, "width": self.policy["width"],
            "height": self.policy["height"], "context": "console",
            "runnerPath": self.runner["path"], "runnerSha256": self.runner["sha256"],
            "grants": [] if self.policy["mode"] == "picker" else GRANTS,
        })
        frame = positive(current.get("frame"))
        if frame <= self.record.get("frame", 0):
            raise Refused("stale-display")
        self.record["frame"] = frame
        target = current.get("target")
        require(target, {"bundle": self.policy["bundle"], "owned": True, "uid": self.policy["uid"]})
        if set(target) != {"bundle", "owned", "uid", "pid", "start", "window"}:
            raise Refused("observation-refused")
        for field in ("pid", "start", "window"):
            positive(target.get(field))
        positive(current.get("runnerPid"))
        if current["runnerPid"] == target["pid"] or not isinstance(current.get("session"), str):
            raise Refused("observation-refused")
        binding = {"session": current["session"], "runnerPid": current["runnerPid"], "target": target}
        if reserve:
            self.record["binding"] = binding
        else:
            require(current, {key: self.record["binding"][key] for key in ("session", "runnerPid", "target")})
            require(current, {"frontmostPid": target["pid"], "windowPid": target["pid"], "visible": True,
                              "responsibleBundle": target["bundle"], "responsiblePid": target["pid"],
                              "launch": "console"})
            if self.policy["mode"] == "picker":
                require(current, {"documentsConsent": "undetermined", "syntheticHome": True})
            else:
                require(current, {"automationPid": target["pid"], "axPid": target["pid"],
                                  "capturePid": current["runnerPid"], "captureWindow": target["window"],
                                  "captureSource": "on-screen", "captureFrame": frame})
                try:
                    tile = base64.b64decode(current["rgb"], validate=True)
                except (KeyError, TypeError, ValueError):
                    raise Refused("capture-unavailable") from None
                if len(tile) != 768 or tile == tile[:3] * 256:
                    raise Refused("capture-unavailable")
        self.persist()
        return current

    def reserve(self, request):
        if self.record is not None:
            raise Refused("lease-already-used")
        require(request, {"policy": self.policy, "protocol": "desktop-v1-" + self.policy["mode"]})
        duration = request.get("duration")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
            raise Refused("invalid-duration")
        if self.login_checkpoint and self.login_checkpoint.status() == "changed":
            raise Refused("login-identity-changed")
        original = self.adapter.snapshot(self.policy)
        if not isinstance(original, dict) or type(original.get("voiceOver")) is not bool:
            raise Refused("original-state-unknown")
        self.record = {"base": {key: request[key] for key in BASE}, "binding": {},
                       "phase": "reserving", "failure": None, "original": original,
                       "challenges": [request["challenge"]], "fixture": None, "restored": [],
                       "frame": 0}
        self.persist()  # Before any change in the native session.
        self.deadline = self.clock() + duration
        self.adapter.reserve(self.policy, original, self.record["base"])
        observed = self.observe(reserve=True)
        require(observed, {"voiceOver": original["voiceOver"]})
        self.record["phase"] = "reserved"
        self.persist()
        return observed

    def step(self, request):
        operation, phase, mode = request["operation"], self.record["phase"], self.policy["mode"]
        allowed = {
            ("reserved", "inspect"): "inspected",
            ("inspected", "stage"): "staged",
            ("staged", "library"): "library",
            ("library", "import"): "imported",
            ("imported", "read"): "read",
            ("staged", "open-documents"): "documents",
            ("documents", "cancel"): "canceled",
            ("canceled", "open-scratch"): "scratch",
            ("scratch", "select"): "selected",
            ("inspected", "before-work"): "ready",
            ("read", "before-work"): "ready",
            ("selected", "before-work"): "ready",
            ("worked", "after-work"): "finished",
        }
        if ((phase, operation) not in allowed
                or operation in {"library", "import", "read"} and mode != "books"
                or operation in {"open-documents", "cancel", "open-scratch", "select"} and mode != "picker"
                or operation == "stage" and mode == "ui"
                or operation == "before-work" and phase != {"ui": "inspected", "books": "read", "picker": "selected"}[mode]):
            raise Refused("operation-out-of-order")
        observed = self.observe()
        fields = {}
        if operation == "stage":
            book = request.get("fixture")
            data = fixture_bytes(book, request.get("data"))
            self.record["fixture"] = book
            self.record["binding"]["fixture"] = book
            self.persist()  # Journal intent before creating the file.
            fields = self.adapter.stage(book, data, self.record["base"]["lease"])
            expected = {"scratch": book, "regular": True, "private": True, "links": 1}
            require(fields, expected)
            if "fileIdentity" in fields:
                identity = fields.pop("fileIdentity")
                if (not isinstance(identity, dict) or set(identity) != {"device", "inode"}
                        or type(identity["device"]) is not int or type(identity["inode"]) is not int
                        or identity["inode"] <= 0):
                    raise Refused("fixture-identity-unknown")
                self.record["fileIdentity"] = identity
                self.persist()
            self.adapter.confirm_stage(book)
            fields = {key: fields[key] for key in expected}
        elif operation in {"library", "import", "read", "open-documents", "cancel", "open-scratch", "select"}:
            book = self.record["fixture"]
            if operation in {"import", "read", "select"}:
                require(request, {"only": book})
            if operation == "import":
                require(request, {"ifLibrary": EMPTY_LIBRARY})
                require(self.adapter.application("library", book), {"library": EMPTY_LIBRARY})
            fields = self.adapter.application(operation, book)
            expected = {
                "library": {"library": EMPTY_LIBRARY},
                "import": {"imported": [book], "library": {**EMPTY_LIBRARY, "items": [book["id"]]}},
                "read": {"voiceOver": True, "visibleBook": book["id"], "speechSource": "VoiceOver-published",
                         "speechPid": observed["target"]["pid"], "speechWindow": observed["target"]["window"],
                         "speechBook": book["id"], "phrase": PHRASE, "banner": False},
                "open-documents": {"directory": "synthetic-documents", "selected": [], "imports": []},
                "cancel": {"canceled": True, "imports": []},
                "open-scratch": {"directory": "private-scratch", "candidates": [book], "imports": []},
                "select": {"selected": [book], "imports": [book]},
            }[operation]
            require(fields, expected)
            fields = {key: fields[key] for key in expected}
        elif operation == "after-work":
            fields = self.record["work"]
            require(fields, {"loginSession": self.record["binding"]["session"], "quiescent": True})
        # Reobserve after a mutation; the pre-mutation sample is never returned as
        # evidence of subsequent work. The independent adapter latches any loss.
        if operation not in {"inspect", "before-work", "after-work"}:
            observed = self.observe()
            if operation == "read":
                require(observed, {"voiceOver": True})
        self.record["phase"] = allowed[(phase, operation)]
        self.persist()
        return {**observed, **fields}

    def restore(self, request):
        if self.record is None:
            raise Refused("no-lease")
        if self.record["phase"] == "restored":
            return self.record["restoration"]
        if self.record["phase"] != "restoring":
            self.record["restoringFrom"] = self.record["phase"]
            self.record["phase"] = "restoring"
            self.persist()
        steps = ("quiescent", "voiceRestored", "fixtureAbsent", "focusRestored",
                 "assertionReleased")
        for step in steps:
            if step in self.record["restored"]:
                continue
            outcome = self.adapter.restore(step, self.record)
            if outcome is not True:
                raise Refused("unrestored-" + step)
            self.record["restored"].append(step)
            self.persist()
        final = self.adapter.restored(self.record)
        expected = {"quiescent": True, "voiceRestored": True, "fixtureAbsent": True,
                    "focusRestored": True, "assertionReleased": True,
                    "released": True, "remaining": [], "unrelatedChanges": False,
                    "voiceOver": self.record["original"]["voiceOver"]}
        if self.policy["mode"] == "books":
            expected["library"] = EMPTY_LIBRARY
        require(final, expected)
        self.record.update(phase="restored", restoration=final)
        self.persist()
        return final

    def control(self, request):
        restoring = request.get("operation") == "restore"
        self.authenticate(request, restoring=restoring)
        try:
            if restoring:
                fields = self.restore(request)
            elif request["operation"] == "reserve":
                fields = self.reserve(request)
            else:
                fields = self.step(request)
            return self.response(request, fields)
        except Refused as error:
            if not restoring:
                self.latch(error.code)
            raise
        except Exception:
            if not restoring:
                self.latch("platform-operation-failed")
            raise Refused("platform-operation-failed") from None

    def tick(self):
        """Watch an idle lease as well as a running workload."""
        if not self.record or self.record["phase"] == "restored":
            return
        if not self.record.get("failure") and self.record["phase"] != "restoring":
            try:
                if self.deadline is None or self.clock() >= self.deadline:
                    raise Refused("lease-expired-or-interrupted")
                self.observe()
            except Exception as error:
                self.latch(error.code if isinstance(error, Refused) else "guard-interrupted")
        if (self.record.get("failure") or self.record["phase"] == "restoring") and not self.recovery_attempted:
            self.recovery_attempted = True
            try:
                self.restore({})
            except (OSError, ValueError):
                # The parent still owns disposal. Keep the journal for its
                # authenticated restoration request, rather than retrying a
                # potentially irreversible native mutation on every tick.
                pass

    def work(self, request, emit, disconnected):
        desktop = request.get("desktop")
        if not isinstance(desktop, dict):
            raise Refused("invalid-work")
        self.authenticate(desktop)
        if (desktop.get("operation") != "work" or self.record["phase"] != "ready"
                or request.get("attempt") != self.record["base"]["attempt"] or not token(request.get("challenge"))
                or type(request.get("timeout")) not in (int, float) or not math.isfinite(request["timeout"])
                or request["timeout"] <= 0):
            self.latch("invalid-work")
            raise Refused("invalid-work")
        self.record["phase"] = "working"
        self.record["workChallenge"] = desktop["challenge"]
        self.persist()
        end = min(self.deadline, self.clock() + request["timeout"])

        def guard():
            if disconnected() or self.clock() >= end:
                raise Refused("work-interrupted")
            check = getattr(self.adapter, "guard", None)
            if check is None:
                self.observe()
            else:
                check()

        # Do not expose the authentication envelope, private lease binding or
        # control credentials to the workload's standard-user process.
        safe = {**request, "desktop": True}
        try:
            self.observe()
            guard()
            result = self.adapter.work(safe, guard, emit, end)
            guard()
            self.observe()
            require(result, {"quiescent": True})
            if type(result.get("exitCode")) is not int or not 0 <= result["exitCode"] < 256:
                raise Refused("work-unconfirmed")
            self.record["work"] = {"workloadChallenge": desktop["challenge"], "loginSession": self.record["binding"]["session"],
                                   "quiescent": True, "exitCode": result["exitCode"]}
            self.record["phase"] = "worked"
            self.persist()
        except Exception as error:
            self.latch(error.code if isinstance(error, Refused) else "work-interrupted")
            self.adapter.stop_work()
            raise Refused(self.record["failure"], getattr(error, "left", ())) from None


# Native boundary and protected socket transport. The service's key and journal
# are accessible only to root; the console helper and workload run as qk-test.
# A relay receives only a signed envelope, never the key.

CONFIG = ROOT + "/config.json"
NATIVE = ROOT + "/runner"
PICKER_APP = ROOT + "/picker.app"
PICKER_NATIVE = PICKER_APP + "/Contents/MacOS/qk-picker"
PICKER_FILES = {"Contents/Info.plist", "Contents/MacOS/qk-picker", "Contents/_CodeSignature/CodeResources"}
BOOTSTRAP = ROOT + "/bootstrap.py"
SERVICE = ROOT + "/service.py"
PROBE = """import json, os, sys
request = json.load(sys.stdin)
print(json.dumps(dict(challenge=request['challenge'], attempt=request['attempt'], uid=os.getuid())))
"""


def regular_root(path):
    path = Path(path)
    if path.resolve(strict=True) != path:
        raise Refused("unsafe-service-file")
    for directory in path.parents:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Refused("unsafe-service-file")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022:
        raise Refused("unsafe-service-file")
    return path


def root_digest(path):
    path = regular_root(path)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def protected_runtime(python, *, owner=0):
    executable = Path(python["path"])
    prefix = executable.parent.parent
    if (Path(sys.executable).resolve() != executable or Path(sys.base_prefix).resolve() != prefix
            or not sys.flags.isolated or not sys.flags.no_site):
        raise Refused("service-runtime-mismatch")
    # The approved interpreter's standard library and dynamic dependencies
    # cannot be writable by the standard test login. Do not follow symlinked
    # trees into mutable user or project directories.
    for directory, dirs, files in os.walk(prefix, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                actual = path.resolve()
                if (info.st_uid != owner or not (actual.is_relative_to(prefix)
                        or actual.is_relative_to("/System/Library") or actual.is_relative_to("/usr/lib"))):
                    raise Refused("unsafe-service-runtime")
                # The python.org package ships links to nothing, for Tcl and Tk
                # headers. Only root could put a file where they point.
                if not actual.exists():
                    continue
                info = actual.lstat()
            if (info.st_uid != owner or info.st_mode & 0o022
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
                raise Refused("unsafe-service-runtime")


def check_hardened(path):
    signed = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(path)],
                            capture_output=True, timeout=10)
    details = subprocess.run(["/usr/bin/codesign", "-d", "--verbose=4", str(path)],
                             capture_output=True, text=True, timeout=10)
    entitlements = subprocess.run(["/usr/bin/codesign", "-d", "--entitlements", "-", str(path)],
                                  capture_output=True, timeout=10)
    if (signed.returncode or details.returncode or entitlements.returncode
            or not re.search(r"flags=[^\n]*\([^)]*\bruntime\b", details.stderr)
            or b"get-task-allow" in entitlements.stdout or b"get-task-allow" in entitlements.stderr):
        raise Refused("service-signature-mismatch")


def configuration(path=CONFIG):
    path = regular_root(path)
    if path.stat().st_mode & 0o077:
        raise Refused("unsafe-service-config")
    config = json.loads(path.read_bytes())
    fields = {"key", "policy", "runner", "python", "serviceSha256", "bootstrapSha256", "agentSha256"}
    if (not isinstance(config, dict) or set(config) not in (fields, fields | {"pickerManifest"})
            or not isinstance(config["key"], str) or not SHA.fullmatch(config["key"])
            or not all(isinstance(config[k], str) and SHA.fullmatch(config[k]) for k in ("serviceSha256", "bootstrapSha256", "agentSha256"))):
        raise Refused("invalid-service-config")
    policy = config["policy"]
    if (not isinstance(policy, dict) or set(policy) != {"mode", "bundle", "uid", "width", "height", "comparison"}
            or policy["mode"] not in ("ui", "books", "picker")
            or type(policy["uid"]) is not int or policy["uid"] < 501):
        raise Refused("invalid-service-config")
    user = pwd.getpwnam("qk-test")
    if user.pw_uid != policy["uid"] or user.pw_dir != "/Users/qk-test":
        raise Refused("invalid-service-config")
    for key in ("runner", "python"):
        artifact = config[key]
        if (not isinstance(artifact, dict) or set(artifact) != {"path", "sha256"}
                or not isinstance(artifact["path"], str) or not Path(artifact["path"]).is_absolute()
                or not isinstance(artifact["sha256"], str) or not SHA.fullmatch(artifact["sha256"])):
            raise Refused("invalid-service-config")
    if (config["runner"]["path"] != RELAY or root_digest(RPC_AGENT) != config["agentSha256"]
            or root_digest(NATIVE) != config["runner"]["sha256"]
            or root_digest(config["python"]["path"]) != config["python"]["sha256"]
            or root_digest(BOOTSTRAP) != config["bootstrapSha256"]
            or root_digest(SERVICE) != config["serviceSha256"]):
        raise Refused("service-artifact-mismatch")
    # This fixed, root-owned executable is the console worker. Project code may
    # signal it, which causes refusal, but must not be able to attach and alter
    # its observations. Require hardened runtime and no debugging entitlement.
    check_hardened(NATIVE)
    protected_runtime(config["python"])
    if policy["mode"] == "picker":
        verify_picker(config.get("pickerManifest"))
    elif "pickerManifest" in config:
        raise Refused("invalid-service-config")
    return config


def verify_picker(manifest):
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "bundle", "files"}
            or manifest["version"] != "qk-picker-2" or manifest["bundle"] != "org.queuekeeper.guest-picker"
            or not isinstance(manifest["files"], dict) or set(manifest["files"]) != PICKER_FILES):
        raise Refused("picker-artifact-mismatch")
    bundle = Path(PICKER_APP)
    directories = {"Contents", "Contents/MacOS", "Contents/_CodeSignature"}
    if {str(path.relative_to(bundle)) for path in bundle.rglob("*")} != PICKER_FILES | directories:
        raise Refused("picker-artifact-mismatch")
    for name, digest in manifest["files"].items():
        if root_digest(Path(PICKER_APP) / name) != digest:
            raise Refused("picker-artifact-mismatch")
    check_hardened(PICKER_APP)
    check_hardened(PICKER_NATIVE)


class PickerDriver:
    """One private inherited app channel, tied to the broker's durable lease."""
    def __init__(self, child, base, *, timeout=10):
        self.child = child
        self.base = {name: base[name] for name in ("attempt", "lease")}
        self.timeout = timeout
        self.book = None
        self.pending = bytearray()

    def command(self, operation, book=None, *, guard=None):
        expected_fields = {
            "ready": {"pid", "window"}, "stage": {"scratchVerified"},
            "open-documents": {"directory", "selected", "imports"}, "cancel": {"canceled", "imports"},
            "open-scratch": {"directory", "candidates", "imports"}, "select": {"selected", "imports"},
            "restore": {"imports", "panelClosed"},
        }
        if operation not in expected_fields or self.child.poll() is not None:
            raise Refused("picker-process-lost")
        if operation == "stage":
            self.book = book
        if book is None:
            book = self.book
        request = {**self.base, "challenge": os.urandom(16).hex(), "operation": operation}
        if book is not None:
            request["fixture"] = book
        raw = canonical(request) + b"\n"
        end = time.monotonic() + self.timeout

        def ready(selector):
            while True:
                if guard is not None:
                    try:
                        guard()
                    except Exception:
                        self.abort()
                        raise
                remaining = end - time.monotonic()
                if remaining <= 0:
                    self.abort()
                    raise Refused("picker-timeout")
                if selector.select(min(remaining, 0.2)):
                    return

        try:
            fd = self.child.stdin.fileno()
            os.set_blocking(fd, False)
            with selectors.DefaultSelector() as writer:
                writer.register(fd, selectors.EVENT_WRITE)
                while raw:
                    ready(writer)
                    count = os.write(fd, raw)
                    if count <= 0:
                        raise Refused("picker-process-lost")
                    raw = raw[count:]
            with selectors.DefaultSelector() as reader:
                reader.register(self.child.stdout, selectors.EVENT_READ)
                while b"\n" not in self.pending:
                    ready(reader)
                    chunk = os.read(self.child.stdout.fileno(), 4096)
                    if not chunk or len(self.pending) + len(chunk) > LIMIT:
                        raise Refused("picker-process-lost")
                    self.pending.extend(chunk)
            line, _, remaining = self.pending.partition(b"\n")
            self.pending = bytearray(remaining)
            reply = json.loads(line)
            require(reply, {name: value for name, value in request.items() if name != "fixture"})
            result = {name: value for name, value in reply.items() if name not in request and name != "documentsConsent"}
            if reply.get("documentsConsent") != "unknown" or set(result) != expected_fields[operation]:
                raise Refused("picker-observation-invalid")
            # AppKit does not provide this consent decision. Only an independent
            # native observer can establish it; the fixture cannot authorize itself.
            return result
        except (OSError, ValueError) as error:
            if isinstance(error, Refused):
                raise
            raise Refused("picker-process-lost") from None

    def abort(self):
        if self.child.poll() is None:
            try:
                if os.getpgid(self.child.pid) == self.child.pid:
                    os.killpg(self.child.pid, signal.SIGKILL)
                else:
                    self.child.kill()
            except ProcessLookupError:
                pass
            self.child.wait(timeout=2)

    def close(self):
        if self.child.poll() is None:
            try:
                self.child.stdin.close()
                self.child.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.abort()
        self.child.stdout.close()
        return self.child.poll() is not None


# What a clone's screen can still wait for before a test, in the order it comes up.
OPENING = ("service", "sign-in", "system-window", "app", "window", "front", "nothing")


def unrelated(path, parent, parent_path):
    """Whether a process is this service's own relay, which each request starts, or one macOS starts when it likes.
    An app from the system volume is neither: a test can leave one open. The extensions inside such an app are
    macOS's to start, as it does for Calendar, Messages and Safari shortly after a sign-in."""
    if path == RELAY and parent_path == RPC_AGENT:
        return True
    return parent == "1" and (path.startswith(("/System/Library/", "/usr/libexec/"))
                              or path.startswith(("/System/Applications/", "/System/Volumes/Preboot/Cryptexes/"))
                              and ".appex/Contents/MacOS/" in path)


# How long what a test left running has to end by itself.
SETTLE_SECONDS = 5


class NativeAdapter:
    """Root-side process supervision; the helper performs console API operations."""
    def __init__(self, config):
        self.config = config
        self.uid = config["policy"]["uid"]
        self.helper = None
        self.child = None
        self.work_group = None
        self.before = None
        self.left = []
        self.incoming = bytearray()
        self.abandoned = set()
        self.lost = False
        self.reserved = False
        self.picker = None

    def login_command(self, *args):
        return ["/bin/launchctl", "asuser", str(self.uid), "/usr/bin/sudo", "-n", "-u", "qk-test",
                "--", *args]

    def launch_helper(self):
        if self.helper is not None:
            if self.helper.poll() is None:
                return
            if self.reserved:
                raise Refused("console-helper-lost")
            self.helper.stdin.close()
            self.helper.stdout.close()
            self.incoming.clear()
            self.abandoned.clear()
            self.helper = None
        self.helper = subprocess.Popen(self.login_command(NATIVE, "desktop-console-v1"),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, start_new_session=True)

    def retire_helper(self):
        """End the idle helper; the next observation starts a new one."""
        helper = self.helper
        helper.stdin.close()
        try:
            helper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(helper.pid, signal.SIGKILL)
            helper.wait()

    def native(self, operation, **fields):
        self.launch_helper()
        try:
            request_id = os.urandom(16).hex()
            payload = canonical({"requestId": request_id, "operation": operation, **fields}) + b"\n"
            end = time.monotonic() + 15
            fd = self.helper.stdin.fileno()
            os.set_blocking(fd, False)
            with selectors.DefaultSelector() as writer:
                writer.register(fd, selectors.EVENT_WRITE)
                while payload:
                    remaining = end - time.monotonic()
                    if remaining <= 0 or not writer.select(remaining):
                        raise Refused("console-helper-timeout")
                    try:
                        count = os.write(fd, payload)
                    except BlockingIOError:
                        continue
                    if count <= 0:
                        raise Refused("console-helper-lost")
                    payload = payload[count:]
            with selectors.DefaultSelector() as selector:
                selector.register(self.helper.stdout, selectors.EVENT_READ)
                while True:
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise Refused("console-helper-timeout")
                    if (index := self.incoming.find(b"\n")) < 0:
                        if not selector.select(remaining):
                            raise Refused("console-helper-timeout")
                        chunk = os.read(self.helper.stdout.fileno(), min(4096, LIMIT + 1 - len(self.incoming)))
                        if not chunk or len(self.incoming) + len(chunk) > LIMIT:
                            raise Refused("console-helper-lost")
                        self.incoming.extend(chunk)
                        continue
                    response = json.loads(self.incoming[:index])
                    del self.incoming[:index + 1]
                    if not isinstance(response, dict):
                        raise Refused("console-helper-invalid")
                    if response == {"event": "guard-lost"}:
                        self.lost = True
                        if operation not in {"restore", "restored", "status"}:
                            self.abandoned.add(request_id)
                            raise Refused("console-guard-lost")
                        continue
                    received = response.pop("requestId", None)
                    if received in self.abandoned:
                        self.abandoned.remove(received)
                        continue
                    if received != request_id:
                        raise Refused("console-helper-invalid")
                    break
            if response.get("unsupported"):
                raise Refused("native-" + response["unsupported"] if response["unsupported"] in
                              {"notifications", "consent", "library", "speech", "capture", "console", "guard"} else "native-unavailable")
            if response.get("permission") in GRANTS:
                raise Refused("permission-" + response["permission"])
            if response.get("prompt") in GRANTS:
                raise Refused("prompt-" + response["prompt"])
            return response
        except (OSError, ValueError) as error:
            if isinstance(error, Refused):
                raise
            raise Refused("console-helper-lost") from None

    def status(self):
        try:
            answer = self.native("status", policy=self.config["policy"])
            # A helper started at the login window stays outside the login that follows.
            if not self.reserved and answer.get("testConsole") != "confirmed":
                self.retire_helper()
            # macOS tells a running program about Screen Recording only after a
            # restart. Wait until that is all that is missing, so that an open
            # Automation question keeps the program that asked it.
            elif (not self.reserved and answer.get("capturePreflight") == "refused"
                    and answer.get("accessibilityPreflight") == answer.get("automationPreflight") == "confirmed"):
                self.retire_helper()
            return answer
        except Refused:
            return {"testConsole": "unknown", "continuousGuard": "unavailable"}

    def ask_permissions(self):
        """Show macOS's own questions in the signed-in test account. Nothing here answers them."""
        try:
            return self.native("permissions", policy=self.config["policy"]) == {"asked": True}
        except Refused:
            return False

    def open_target(self):
        """Bring up the approved app in a clone that has just signed in; what it still waits for, in one fixed word."""
        waiting = "service"
        if self.status().get("testConsole") == "confirmed":
            try:
                waiting = self.native("open", policy=self.config["policy"]).get("waiting")
            except Refused:
                pass
        else:
            waiting = "sign-in"
        return waiting if waiting in OPENING else "service"

    def snapshot(self, policy):
        return self.native("snapshot", policy=policy)

    def reserve(self, policy, original, base):
        # After any potential native mutation a replacement helper cannot
        # establish uninterrupted ownership of this lease.
        self.reserved = True
        require(self.native("reserve", policy=policy, original=original), {"confirmed": True})
        if policy["mode"] == "picker":
            verify_picker(self.config.get("pickerManifest"))
            child = subprocess.Popen(self.login_command(PICKER_NATIVE, "--broker"),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, start_new_session=True)
            self.picker = PickerDriver(child, base)
            ready = self.picker.command("ready")
            positive(ready.get("pid"))
            positive(ready.get("window"))
            require(self.native("picker-ready", target=ready), {"confirmed": True})

    def observe(self):
        if self.lost:
            raise Refused("console-guard-lost")
        evidence = self.native("observe")
        evidence.update(runnerPath=self.config["runner"]["path"], runnerSha256=self.config["runner"]["sha256"])
        return evidence

    def guard(self):
        if self.lost:
            raise Refused("console-guard-lost")
        require(self.native("guard"), {"confirmed": True})

    def stage(self, book, data, lease):
        # Native helper writes only to its dedicated disposable home, as the
        # standard user. The broker never follows user-owned paths as root.
        staged = self.native("stage", fixture=book, data=base64.b64encode(data).decode("ascii"), lease=lease)
        if "fileIdentity" not in staged:
            raise Refused("fixture-identity-unknown")
        return staged

    def confirm_stage(self, book):
        if self.picker is not None:
            require(self.picker.command("stage", book, guard=self.guard), {"scratchVerified": True})

    def application(self, operation, book):
        if self.picker is not None:
            self.guard()
            reply = self.picker.command(operation, book, guard=self.guard)
            self.guard()
            return reply
        return self.native(operation, fixture=book)

    def uid_processes(self):
        """The paths of the test account's processes that a test could have started, by process and start time."""
        result = subprocess.run(["/bin/ps", "-axo", "uid=,pid=,ppid=,lstart=,comm="], capture_output=True,
                                text=True, timeout=5, check=True)
        rows = [words for line in result.stdout.splitlines() if len(words := line.split(None, 8)) == 9]
        paths = {words[1]: words[8] for words in rows}
        return {(int(pid), " ".join(started)): path for uid, pid, parent, *started, path in rows
                if uid == str(self.uid) and not unrelated(path, parent, paths.get(parent))}

    def work(self, request, guard, emit, end):
        source = request.get("bootstrap")
        if not isinstance(source, str) or (source != PROBE and
                hashlib.sha256(source.encode()).hexdigest() != self.config["bootstrapSha256"]):
            raise Refused("bootstrap-unapproved")
        self.before = self.uid_processes()
        with tempfile.TemporaryFile() as incoming:
            incoming.write(canonical(request))
            incoming.seek(0)
            self.child = subprocess.Popen(self.login_command(self.config["python"]["path"], "-I", "-c", source),
                                          stdin=incoming, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                               "HOME": "/Users/qk-test"}, start_new_session=True)
            self.work_group = self.child.pid
            pending = bytearray()
            total = 0
            final = None
            with selectors.DefaultSelector() as selector:
                selector.register(self.child.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    guard()
                    if time.monotonic() >= end:
                        raise Refused("work-interrupted")
                    for event, _ in selector.select(0.2):
                        chunk = os.read(event.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(event.fileobj)
                            break
                        pending.extend(chunk)
                        total += len(chunk)
                        if total > 64 * 1024 * 1024:
                            raise Refused("work-output-limit")
                        while (index := pending.find(b"\n")) >= 0:
                            frame = json.loads(pending[:index])
                            del pending[:index + 1]
                            require(frame, {"challenge": request["challenge"], "attempt": request["attempt"]})
                            if final is not None:
                                raise Refused("work-output-unbound")
                            if "stream" not in frame:
                                final = frame
                            emit(frame)
                while self.child.poll() is None:
                    guard()
                    time.sleep(0.05)
            if pending or final is None or self.child.returncode != 0:
                raise Refused("work-unconfirmed")
            status = 0 if source == PROBE else final.get("exitCode")
            if not self.quiescent(guard):
                raise Refused("work-not-quiescent", self.left)
            return {"exitCode": status, "quiescent": True}

    def leftovers(self):
        """The names of what the test started and is still there."""
        found = {Path(path).name for process, path in self.uid_processes().items() if process not in self.before}
        try:
            os.killpg(self.work_group, 0)
        except ProcessLookupError:
            return sorted(found)
        except PermissionError:  # macOS says this of a group whose last processes have ended but are not yet gone.
            pass
        return sorted(found) or ["a process of the test's group"]

    def quiescent(self, guard=lambda: None):
        """Whether nothing that the test started runs any more. One look is not enough: while a process ends, macOS
        lists it as "(name)" without its path, so one of its own looks like the test's."""
        if self.child is None:
            return self.before is None
        if self.child.poll() is None:
            return False
        end = time.monotonic() + SETTLE_SECONDS
        while True:
            self.left = self.leftovers()
            if not self.left:
                return True
            if time.monotonic() >= end:
                return False
            guard()
            time.sleep(0.1)

    def stop_work(self):
        if self.child is not None and self.child.poll() is None:
            try:
                os.killpg(self.work_group, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.child is not None:
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                return False
        return self.quiescent()

    def restore(self, step, record):
        if step == "quiescent":
            # If the broker died during a workload, its process ownership
            # cannot be re-established from a reused PID. Dispose the clone.
            if record.get("restoringFrom") == "working" and self.child is None:
                return False
            return self.stop_work()
        if step == "fixtureAbsent" and self.picker is not None:
            require(self.picker.command("restore"), {"imports": [], "panelClosed": True})
            if not self.picker.close():
                return False
            self.picker = None
        private_state = {key: record[key] for key in ("base", "binding", "original", "fixture", "restored")}
        if "fileIdentity" in record:
            private_state["fileIdentity"] = record["fileIdentity"]
        return self.native("restore", step=step, record=private_state).get("confirmed") is True

    def restored(self, record):
        private_state = {key: record[key] for key in ("base", "binding", "original", "fixture", "restored")}
        if "fileIdentity" in record:
            private_state["fileIdentity"] = record["fileIdentity"]
        evidence = self.native("restored", record=private_state)
        evidence["quiescent"] = self.quiescent()
        return evidence


def receive_exact(connection, size):
    data = bytearray()
    while len(data) < size:
        block = connection.recv(min(65536, size - len(data)))
        if not block:
            raise Refused("disconnected")
        data.extend(block)
    return data


def peer_uid(connection):
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise Refused("peer-unknown")
    # Darwin sys/un.h LOCAL_PEERPID. Inspect the actual process path rather
    # than a caller-provided executable name. This is additional fencing;
    # the root-only request MAC remains authoritative even if a guest agent
    # were compromised by another process of the same UID.
    pid = struct.unpack("i", connection.getsockopt(0, 2, 4))[0]
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)

    def process_path(process):
        buffer = ctypes.create_string_buffer(4096)
        if libproc.proc_pidpath(process, buffer, len(buffer)) <= 0:
            raise Refused("peer-unknown")
        return os.fsdecode(buffer.value)

    parent = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "ppid="], capture_output=True,
                            text=True, timeout=5, check=True).stdout.strip()
    launchd = subprocess.run(["/bin/launchctl", "print", "system/org.queuekeeper.tart-guest-rpc"],
                             capture_output=True, text=True, timeout=5, check=True).stdout
    pids = re.findall(r"^\s*pid = ([0-9]+)\s*$", launchd, re.MULTILINE)
    if (not parent.isdecimal() or pids != [parent] or process_path(pid) != RELAY
            or process_path(int(parent)) != RPC_AGENT):
        raise Refused("peer-refused")
    return uid.value


def serve_connection(connection, service, config, *, peer=peer_uid):
    # A same-UID project can open the socket, but cannot send a new authorized
    # message or obtain any private state: only signed requests are processed.
    connection.settimeout(30)
    if peer(connection) != config["policy"]["uid"]:
        raise Refused("peer-refused")
    size = struct.unpack("!Q", receive_exact(connection, 8))[0]
    if not 0 < size <= WORK_LIMIT + LIMIT:
        raise Refused("request-limit")
    request = unseal(config["key"], json.loads(receive_exact(connection, size)))
    if "desktop" not in request and size > LIMIT:
        raise Refused("request-limit")

    def emit(value):
        connection.sendall(canonical(seal(config["key"], value)) + b"\n")

    def disconnected():
        # The relay keeps its write end open after the length-prefixed request.
        with selectors.DefaultSelector() as selector:
            selector.register(connection, selectors.EVENT_READ)
            return bool(selector.select(0))

    try:
        if request.get("operation") == "status":
            if not token(request.get("challenge")):
                raise Refused("invalid-request")
            status = {"challenge": request["challenge"], "serviceSha256": config["serviceSha256"],
                      "bootstrapSha256": config["bootstrapSha256"], "runnerSha256": config["runner"]["sha256"],
                      "pythonSha256": config["python"]["sha256"], "agentSha256": config["agentSha256"],
                      "console": service.adapter.status(), "protected": True,
                      "startingConditions": service.starting_conditions()}
            if "pickerManifest" in config:
                status["pickerManifest"] = config["pickerManifest"]
            emit(status)
        elif request.get("operation") == "permissions":
            # Only before any test has run in this guest, and never for a baseline that must stay unasked.
            if not token(request.get("challenge")):
                raise Refused("invalid-request")
            asked = (service.record is None and config["policy"]["mode"] != "picker"
                     and service.adapter.ask_permissions())
            emit({"challenge": request["challenge"], "asked": asked})
        elif request.get("operation") == "open":
            if not token(request.get("challenge")):
                raise Refused("invalid-request")
            if service.record is not None or config["policy"]["mode"] != "ui":
                raise Refused("invalid-request")
            emit({"challenge": request["challenge"], "waiting": service.adapter.open_target()})
        elif "desktop" in request:
            connection.settimeout(2)
            service.work(request, emit, disconnected)
        else:
            emit(service.control(request))
    except Refused as error:
        if error.code.startswith("prompt-"):
            fields = {"prompt": error.code.removeprefix("prompt-")}
            if "desktop" in request:
                emit({"attempt": request.get("attempt"), "challenge": request.get("challenge"), **fields})
            else:
                emit(service.response(request, fields))
        else:
            emit({"error": error.code, **({"left": error.left} if error.left else {})})
    except (OSError, ValueError):
        service.latch("connection-interrupted")


def main():
    if os.geteuid() != 0:
        raise Refused("root-service-required")
    config = configuration()
    journal = Journal(STATE, owner=0)
    with os.fdopen(os.open(Path(STATE) / "broker.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint = None
        if config["policy"]["mode"] in {"books", "picker"}:
            checkpoint = LoginCheckpoint(journal, lambda: local_login_identity(config["policy"]["uid"]))
        service = Service(journal, NativeAdapter(config), config["policy"], config["runner"], login_checkpoint=checkpoint)
        path = Path(SOCKET_PATH)
        path.parent.mkdir(mode=0o755, exist_ok=True)
        directory = path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o022:
            raise Refused("unsafe-service-socket")
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
                raise Refused("unsafe-service-socket")
            path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            os.chmod(path, 0o666)
            listener.listen(4)
            listener.settimeout(0.25)
            operation_fd = os.open(Path(STATE) / "operation.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(operation_fd, "w") as operation:
                next_watch = 0.0
                while True:
                    if time.monotonic() >= next_watch:
                        # Keep the idle watchdog running even if refused peers
                        # continually connect to the same-UID socket.
                        fcntl.flock(operation, fcntl.LOCK_EX)
                        try:
                            service.tick()
                        finally:
                            fcntl.flock(operation, fcntl.LOCK_UN)
                        next_watch = time.monotonic() + 0.25
                    try:
                        connection, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with connection:
                        fcntl.flock(operation, fcntl.LOCK_EX)
                        try:
                            serve_connection(connection, service, config)
                        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                            # Unauthenticated clients cannot mutate the journal.
                            continue
                        finally:
                            fcntl.flock(operation, fcntl.LOCK_UN)


def check():
    """Say in one fixed word why the service would refuse to start, for the attended installer."""
    try:
        if os.geteuid() != 0:
            raise Refused("root-service-required")
        configuration()
        Journal(STATE, owner=0)
    except Refused as error:
        return error.code
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return "service-check-failed"
    return "ready"


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        print(check())
        sys.exit(0)
    try:
        main()
    except (OSError, ValueError):
        sys.exit(2)
