"""An operator's recorded maintenance window, executed on the receiving Mac."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from . import detached, farm, offload_host as host, providers, remote, resources

LIMIT = 180
VERSION = 1
# What a receiver answers while admission there holds or queues work, or cannot be read.
ADMISSIONS_LEFT = "admissions are active, waiting or unknown; inspect qk admissions now"


class Waiting(ValueError):
    """Known work remains; the owner can wait without preempting it."""


class Unconfirmed(Waiting):
    """The receiver did not answer the request: said is what is known of why, without a restart's advice."""

    def __init__(self, message, said):
        super().__init__(message)
        self.said = said


def arguments(operations):
    parser = operations.add_parser("restart", help="drain and restart a registered farm Mac")
    parser.add_argument("name")
    parser.add_argument("--reason")
    parser.add_argument("--wait", type=int, default=1800, metavar="SECONDS")
    parser.add_argument("--logout", action="store_true")
    parser.add_argument("--recover-setup", metavar="PROFILE")
    parser.add_argument("--retry-attended", action="store_true", help="owner confirms any earlier restart prompt was dismissed")
    parser.add_argument("--automatic", action="store_true", help="owner approves a graceful macOS request")
    phases = parser.add_mutually_exclusive_group()
    phases.add_argument("--plan", action="store_true", help="read only (default)")
    phases.add_argument("--apply", action="store_true", help="pause and drain; open the attended maintenance window")
    phases.add_argument("--verify", action="store_true", help="verify return and resume this operation")
    phases.add_argument("--cancel", action="store_true", help="owner confirms there is no outstanding restart request; preserve the pause")
    internal = operations.add_parser("_restart-receiver", help=argparse.SUPPRESS)
    internal.add_argument("request")


def identity():
    if any(os.environ.get(key) for key in (host.HARDWARE_VARIABLE, "QUEUEKEEPER_ISOLATED_GUEST",
            "HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE", "QUEUEKEEPER_DEVICE_RECORD", host.SCREEN_RECORDING)):
        raise ValueError("farm maintenance requires the physical host's shared observation and admission namespace")
    model = host.output(["/usr/sbin/sysctl", "-n", "hw.model"], timeout=5)
    if not model or not re.fullmatch(r"(?:Mac|iMac)[A-Za-z]*[0-9]+,[0-9]+", model):
        raise ValueError("cannot establish a physical Mac model")
    result = host.hardware_id()
    if not result: raise ValueError("cannot establish hardware UUID")
    return result


def boot():
    found = host.output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=5)
    if not found: raise ValueError("cannot establish boot identity")
    return found


def console():
    result = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
                            capture_output=True, timeout=10, check=True)
    root = plistlib.loads(result.stdout)
    found = host.screen(result.stdout)
    users = [item for item in root.get("IOConsoleUsers", []) if item.get("kCGSSessionOnConsoleKey") is True]
    user = users[0] if len(users) == 1 else {}
    if found["state"] == "unlocked" and (user.get("kCGSessionLoginDoneKey") is not True
            or not any(found.get(key) is False for key in ("IOConsoleLocked", "CGSSessionScreenIsLocked"))):
        found["state"] = "unknown"
    return {**found, "login": user.get("CGSSessionUniqueSessionUUID") or user.get("kCGSSessionAuditIDKey"),
            "uid": user.get("kCGSSessionUserIDKey")}


def journal():
    return host.admission_directory() / "farm-restart.json"


def read_journal():
    try: value = json.loads(journal().read_text())
    except FileNotFoundError: return None
    if (not isinstance(value, dict) or value.get("version") != VERSION
            or not host.attempt_id(value.get("id")) or value.get("state") not in ("requested", "complete", "cancelled")
            or not all(isinstance(value.get(key), str) and value[key] for key in ("sender", "parent"))
            or not isinstance(value.get("retired", []), list)
            or any(not host.attempt_id(item) for item in value.get("retired", []))):
        raise ValueError("the receiving Mac's maintenance record is unreadable")
    return value


def record(value):
    path = journal()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump({"version": VERSION, **value}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, path)
            fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        finally:
            staged.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode): raise ValueError("a maintenance lock is not a regular file")
        try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise Waiting(f"resource still locked: {path.name}") from None
        yield
    finally:
        os.close(descriptor)


def setup_proof(parent, profile):
    paths = providers.child_path()
    command = providers.tart_baseline_command({"restartProof": profile, "parentId": parent})
    result = subprocess.run(command, cwd="/", env={**os.environ, "PYTHONPATH": paths}, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=90)
    proof = json.loads(result.stdout)
    if (result.returncode or proof.get("action") != "restart" or proof.get("parentId") != parent
            or proof.get("profile") != profile or not re.fullmatch("[a-f0-9]{64}", str(proof.get("journalId", "")))):
        raise ValueError("interrupted setup is not proved safe to restart: " + str(proof.get("reason", proof.get("error"))))
    if not isinstance(proof.get("restartIdentity"), dict):
        raise ValueError("the provider did not establish durable APFS identity")
    return {"journalId": proof["journalId"], "identity": proof["restartIdentity"]}


def recovered_setup(item):
    """Require admission's own evidence, on this boot, that the dead supervisor's work ended: a recovery census, or
    a later request that freed its slots and found its process gone, none of its recorded processes left and no lock
    of its still held. The provider proves separately that the VM is stopped (setup_proof)."""
    directory = host.admission_directory()
    paths = [directory / name for name in (resources.PREVIOUS_LOG, resources.LOG) if (directory / name).exists()]
    entries, unreadable = resources.read_log(paths)
    if unreadable:
        raise ValueError("admission recovery evidence is unreadable")
    owner = item["owner"]
    started = float(owner["start"])
    admitted = set()
    for entry in entries:
        if entry.get("pid") != owner["pid"] or entry.get("kind") != "exclusive":
            continue
        if entry.get("label") != "Tart baseline " + item["profile"]:
            continue
        if entry["time"].timestamp() < int(started):
            continue
        if entry["event"] == "admitted": admitted.add(entry["identity"])
        if (entry["event"] == "recovered" and entry["identity"] in admitted
                and not entry.get("byHand") and not entry.get("unproven")
                and all(type(entry.get(key)) is int and entry[key] >= 0 for key in ("commands", "processes", "spaces"))):
            return
        if (entry["event"] == "reclaimed" and entry["identity"] in admitted and entry.get("process") == "ended"
                and entry.get("survived") == [] and entry.get("replaced") == [] and "unsignaled" not in entry):
            return
    raise ValueError("no matching confirmed admission recovery census for this setup")


def checkout_root():
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / remote.ROOT / "checkouts"


def sender_devices():
    record = host.device_record_whole()
    if record.get(host.DEFERRED):
        raise ValueError("the sending Mac's device record defers to another Mac; reconcile the farm's keeper")
    return record


def entry_held(entry):
    return (not isinstance(entry, dict) or entry.get("state") != "released"
            or entry.get("activeRun", False) is not False)


def devices_held(record):
    return any(map(entry_held, record["devices"].values())) or any(record.get("queues", {}).values())


def held_words(record):
    """The reservations devices_held finds in record, each with its session and since when, for a message."""
    said = []
    for name, entry in sorted(record["devices"].items()):
        if not entry_held(entry): continue
        entry = entry if isinstance(entry, dict) else {}
        said.append(f"{name} held by {entry.get('ownerChatID') or 'an unnamed session'}"
                    + (f" since {entry['reservedAt']}" if entry.get("reservedAt") else ""))
    said += [f"{len(waiting)} waiting for {name}" for name, waiting in sorted(record.get("queues", {}).items()) if waiting]
    return "; ".join(said)


def shared_devices_held(record):
    """Whether the sending Mac's record, as the farm's keeper, holds a device the other Mac may use. A pool simulator
    or emulator names the process that holds it (HOLDER) and runs on the sending Mac alone, so it says nothing of
    the Mac being restarted, whose own record drain() reads whole."""
    return devices_held(shared_devices(record))


def shared_devices(record):
    return {**record, "devices": {
        name: entry for name, entry in record["devices"].items()
        if not isinstance(entry, dict) or not isinstance(entry.get(host.HOLDER), dict) or host.physical_device_entry(entry)}}


def drain(parent, profile):
    reading = host.admissions_now()
    if (reading["state"] != "observed" or reading["holders"] != [] or reading["waiters"] != []
            or reading["checkpoints"] != [] or not isinstance(reading.get("unattributed"), list)):
        raise Waiting(ADMISSIONS_LEFT)
    maximum = reading["limits"]["slotsMax"]
    if type(maximum) is not int or maximum < 1: raise ValueError("cannot confirm the host slot budget")
    registry = host.EnvironmentRegistry(parent)
    data = registry.read()
    if any(item["leases"] or item.get("doctorReplacement") for item in data["registrations"]) or any(
            item["state"] != "released" for item in data.get("attempts", {}).values()):
        raise ValueError("there are unresolved environment reservations")
    setups = data.get("baselineSetups", {})
    reserved, model = host.environment_reservations(maximum)
    if profile:
        if len(setups) != 1:
            raise ValueError("expected exactly one unresolved baseline setup")
        item = next(iter(setups.values()))
        if (item["profile"] != profile or set(item["slots"]) != set(range(maximum)) or not item["model"]
                or reserved != set(range(maximum)) or not model or host.supervisor_alive(item["owner"]) is not False
                or item["owner"]["boot"] != boot()):
            raise ValueError("the unresolved setup does not account for the entire durable reservation")
        recovered_setup(item)
        proof = setup_proof(parent, profile)
    else:
        if setups or reserved or model:
            raise ValueError("environment setup or durable reservations still outstanding")
        proof = None
    # Slot files can outlive their holders. The apply path additionally takes every real slot and model lock.
    if profile and set(reading["unattributed"]) - reserved:
        raise ValueError("unattributed admission slots remain; inspect qk admissions now")
    devices = host.device_record_whole()
    if devices_held(devices):
        raise Waiting(f"foreground, device or simulator reservations remain: {held_words(devices)}")
    # Checkout locks cover offloaded work before and after its admission.
    root = checkout_root()
    if any(start is None or host.alive({"pid": pid, "start": start}) for pid, start in host.dispatchers(root)):
        raise Waiting("offloaded checkout work remains")
    return maximum, proof


def changed(old, current_boot, current_console):
    if old["logout"]:
        return (old["boot"] == current_boot and old["login"] is not None and current_console["login"] is not None
                and old["login"] != current_console["login"])
    return old["boot"] != current_boot


def pending_message(old, current_boot, current_console):
    if changed(old, current_boot, current_console):
        if old.get("setup"):
            return ("the new boot is observed; recover the interrupted setup with qk farm vm setup PROFILE "
                    "--host NAME --recover-setup --plan and --apply PLAN_ID, then run --verify")
        return "the requested change is observed; log into the original account, unlock its screen and run --verify"
    return ("the requested boot or login change has not been observed. Inspect the target console; "
            "if the Mac has not begun restarting or logging out, dismiss any outstanding prompt, then run "
            "--apply --retry-attended to open a new guarded window. The pause and journal remain. "
            "Do not repeat an automatic request.")


def work_locks(maximum):
    directory = resources.slot_directory()
    names = {f"slot{i}" for i in range(maximum)} | {"model"}
    # Check even out-of-range slot files from a formerly larger host budget.
    names.update(path.name for path in directory.glob("slot[0-9]*") if path.name[4:].isdigit())
    return [*(directory / name for name in sorted(names)), *checkout_root().glob("*/*.lock"),
            *(checkout_root().parent / detached.FOLDER).glob("*.lock"),  # An installer that is running (detached.run).
            *(host.admission_directory() / "landings").glob("*.lock")]


def coordination_locks(parent):
    directory = resources.slot_directory()
    return [directory / "coordination.lock", directory / "farm-queue-workers.lock",
            host.EnvironmentRegistry(parent).path.with_suffix(".lock"), host.admission_directory() / "tart" / "setup.lock"]


def preview_locks(parent, maximum):
    """Read and probe existing locks without creating files or retaining any locks."""
    record_path = host.record_path()
    paths = [*coordination_locks(parent), record_path.with_name(record_path.name + ".lock"), *work_locks(maximum)]
    for path in paths:
        try: descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError: continue
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode): raise ValueError("a maintenance lock is not a regular file")
            try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise Waiting(f"resource still locked: {path.name}") from None
        finally:
            os.close(descriptor)


def check_receiver_keeper(request):
    deferred = host.device_record_whole().get(host.DEFERRED)
    if not deferred: return
    if request.get("keeper") == request["parent"]:
        raise ValueError("the receiving Mac is the declared keeper but defers its physical device record")
    if deferred == request.get("senderName"): return
    if farm.find(deferred).get("id") != request["sender"]:
        raise ValueError("the receiving Mac defers its physical device record to an unverified Mac")


def fence(stack, request, profile):
    parent = request["parent"]
    for path in coordination_locks(parent):
        stack.enter_context(lock(path))
    stack.enter_context(host.record_lock())
    check_receiver_keeper(request)
    maximum, proof = drain(parent, profile)
    for path in work_locks(maximum):
        stack.enter_context(lock(path))
    return proof


def check_return(request, old, current_boot, current_console):
    if not changed(old, current_boot, current_console):
        raise ValueError(pending_message(old, current_boot, current_console))
    if old.get("setup"):
        data = host.EnvironmentRegistry(request["parent"]).read()
        receipt = data.get("baselineRecoveries", {}).get(old["profile"], {})
        if (not isinstance(receipt, dict) or receipt.get("journalId") != old["setup"] or receipt.get("boot") != current_boot
                or receipt.get("disposition") not in ("keep-candidate", "quarantine-candidate")):
            raise ValueError("review and apply the interrupted setup's post-boot recovery before verification: "
                             "qk farm vm setup PROFILE --host NAME --recover-setup --plan, then --apply PLAN_ID")
        if receipt["disposition"] == "quarantine-candidate":
            quarantine = data.get("baselineQuarantines", {}).get(receipt.get("resource"), {})
            if (not isinstance(quarantine, dict) or quarantine.get("journalId") != old["setup"]
                    or quarantine.get("boot") != current_boot or quarantine.get("profile") != old["profile"]
                    or quarantine.get("disposition") != "quarantine-candidate"):
                raise ValueError("the legacy setup quarantine receipt is incomplete")


def ready(request, old):
    current = console()
    check_return(request, old, boot(), current)
    if pwd.getpwuid(os.getuid()).pw_name != old["account"] or current.get("user") != old["account"] or current.get("uid") != old["uid"] or current["state"] != "unlocked":
        raise ValueError("log into the original SSH account at the Mac's console and unlock its screen")
    def probe(program, request):
        ran = subprocess.run([sys.executable, str(program), json.dumps(request)], capture_output=True, text=True,
                             timeout=90)
        if ran.returncode: raise ValueError("the foreground readiness probe failed; inspect qk remote foreground --host NAME")
        return json.loads(ran.stdout)

    screen = remote.foreground_readiness(probe)
    if screen is None: raise ValueError(remote.UNJUDGED)
    if screen["problems"]:
        raise ValueError("foreground is not ready; inspect qk remote foreground --host NAME")
    paths = providers.child_path()
    result = subprocess.run(providers.keychain_check_command(), cwd="/", env={**os.environ, "PYTHONPATH": paths},
                            capture_output=True, text=True, timeout=90)
    try:
        checked = json.loads(result.stdout) if result.returncode == 0 else {}
        unlocked = checked.get("keychain", {}).get("status") == "unlocked"
    except (ValueError, AttributeError):
        unlocked = False
    if not unlocked:
        raise ValueError("the work session's SSH login keychain is not confirmed unlocked; "
                         "inspect the owner-configured qk keychain keep-unlocked setup")
    load = os.getloadavg()[0]
    if host.memory_level() != 1 or load > (os.cpu_count() or 1):
        raise ValueError("startup load or memory pressure has not settled")
    final = console()
    if any(final.get(key) != current.get(key) for key in ("login", "user", "uid", "state")):
        raise ValueError("the expected console changed during readiness checks")
    return {"boot": boot(), "login": current["login"], "account": current["user"], "screen": current["state"],
            "foreground": "ready", "keychain": "unlocked", "load": load, "at": time.time()}


def receiver(request):
    host.environment_operator()
    if request["parent"] != identity() or request["sender"] == request["parent"]:
        raise ValueError("the receiving physical Mac's identity does not match")
    if request.get("profile") and request["logout"]:
        raise ValueError("interrupted baseline setup requires an actual reboot")
    account = pwd.getpwuid(os.getuid()).pw_name
    current_boot, current_console = boot(), console()
    if request["phase"] == "plan":
        old = read_journal()
        if old and old.get("state") not in ("complete", "cancelled") and old.get("id") != request.get("id"):
            raise ValueError("another maintenance operation is recorded on the receiving Mac")
        check_receiver_keeper(request)
        maximum, proof = drain(request["parent"], request.get("profile"))
        preview_locks(request["parent"], maximum)
        return {"status": "drained", "account": account, "consoleAccount": current_console.get("user"),
                "screen": current_console["state"], "boot": current_boot, "login": current_console["login"],
                "fileVault": host.output(["/usr/bin/fdesetup", "status"], timeout=5),
                "autoLogin": host.output(["/usr/bin/defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"], timeout=5),
                "slots": maximum, "setup": proof["journalId"] if proof else None}
    with lock(journal().with_suffix(".lock")):
        old = read_journal()
        if old and request["id"] in old.get("retired", []):
            raise ValueError("this maintenance operation has already been retired")
        if old and old["id"] == request["id"] and any(
                old.get(key) != request.get(key) for key in ("sender", "parent", "logout", "profile", "keeper")):
            raise ValueError("maintenance request does not match the recorded operation")
        if old and old["id"] != request["id"] and old["state"] not in ("complete", "cancelled"):
            raise ValueError("another maintenance operation is recorded on the receiving Mac")
        if request["phase"] == "cancel":
            if not old or old["id"] != request["id"]:
                retired = ([] if not old else [*old.get("retired", []), old["id"]])
                record({**request, "state": "cancelled", "retired": retired})
            elif old["state"] == "complete":
                raise ValueError("the receiver already verified this operation")
            else:
                record({**old, "state": "cancelled"})
            return {"status": "cancelled"}
        if request["phase"] == "verify":
            if not old or old["id"] != request["id"]:
                raise ValueError("no matching maintenance request reached this Mac")
            if old["state"] == "cancelled": raise ValueError("maintenance operation was cancelled")
            check_return(request, old, current_boot, current_console)
            with contextlib.ExitStack() as stack:
                fence(stack, request, None)
                verified = ready(request, old)
                record({**old, "state": "complete", "verified": verified})
            return {"status": "complete", "verified": verified}
        if old and old["id"] == request["id"]:
            if old["state"] in ("complete", "cancelled") or not request.get("retryAttended") or changed(old, current_boot, current_console):
                message = pending_message(old, current_boot, current_console) if old["state"] == "requested" else "request already " + old["state"]
                return {"status": old["state"], "message": message}
            if old["boot"] != current_boot or old["state"] in ("complete", "cancelled"):
                raise ValueError("the original boot or maintenance state changed")
        with contextlib.ExitStack() as stack:
            proof = fence(stack, request, request.get("profile"))
            current_boot, current_console = boot(), console()
            if (request["automatic"] and not request["logout"] and
                    host.output(["/usr/bin/fdesetup", "status"], timeout=5) != "FileVault is Off."):
                raise ValueError("FileVault status is enabled or unknown; use attended mode")
            if request["automatic"] and (current_console.get("state") != "unlocked"
                    or current_console.get("uid") != os.getuid()):
                raise ValueError("automatic request requires the SSH account's unlocked console; use attended mode")
            if current_console.get("user") != account and (request["automatic"] or request["logout"]):
                raise ValueError("automatic request needs the SSH account at the console; use attended mode")
            if request["logout"] and current_console["login"] is None:
                raise ValueError("cannot establish the starting console login")
            retired = [] if not old else list(old.get("retired", []))
            if old and old["id"] != request["id"]: retired.append(old["id"])
            state = {"id": request["id"], "sender": request["sender"], "parent": request["parent"],
                     "retired": retired, "keeper": request.get("keeper"), "account": account, "uid": os.getuid(), "boot": current_boot, "login": current_console["login"],
                     "logout": request["logout"], "profile": request.get("profile"),
                     "setup": proof["journalId"] if proof else None, "setupIdentity": proof["identity"] if proof else None,
                     "state": "requested",
                     "requestedAt": time.time(), "automatic": request["automatic"]}
            record(state)
            if request["automatic"]:
                action = "log out" if request["logout"] else "restart"
                try:
                    subprocess.run(["/usr/bin/osascript", "-e", f'tell application "System Events" to {action}'],
                                   stdin=subprocess.DEVNULL, timeout=30, check=True)
                except (OSError, subprocess.SubprocessError):
                    print("macOS did not confirm the request. Dismiss any pending prompt, then use --apply --retry-attended.",
                          file=sys.stderr, flush=True)
                    record({**state, "requestOutcome": "unconfirmed"})
                    return {"status": "requested", "message": pending_message(state, boot(), console())}
            else:
                print("Receiver drained and fenced. Owner: use the Apple menu now to "
                      + ("log out" if request["logout"] else "Restart") + "; do not force quit. "
                      "Then log into the SSH account and unlock its screen.", file=sys.stderr, flush=True)
            deadline = time.monotonic() + LIMIT
            while time.monotonic() < deadline:
                if request["logout"] and changed(state, boot(), console()): break
                time.sleep(2)
            record({**state, "requestOutcome": "window ended"})
            return {"status": "requested", "message": "maintenance window ended; " + pending_message(state, boot(), console())}


def call(mac, request, *, streaming=False):
    script = ('case "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}" in /*) ;; *) exit 1 ;; esac; '
              'python3 "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper/bin/qk" farm _restart-receiver '
              + shlex.quote(json.dumps(request)))
    try:
        result = subprocess.run([*remote.SSH, "-o", "StrictHostKeyChecking=yes", mac["ssh"], remote.login(script)],
                                env=remote.environment(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=None if streaming else subprocess.PIPE, text=True, timeout=LIMIT + 150)
    except (OSError, subprocess.SubprocessError):
        raise Unconfirmed("receiver connection interrupted; keep the Mac paused and verify before retrying",
                          "the connection to it was interrupted") from None
    if result.returncode:
        raise Unconfirmed("receiver did not confirm the request; keep the Mac paused and inspect/verify before retrying"
                          + (": " + result.stderr.strip() if result.stderr else ""),
                          (result.stderr or "").strip() or f"it did not say whether it has drained (exit {result.returncode})")
    reply = json.loads(result.stdout)
    if (not isinstance(reply, dict) or reply.get("version") != VERSION
            or reply.get("parent") != request["parent"] or reply.get("id") != request.get("id")
            or reply.get("phase") != request["phase"] or reply.get("logout") is not request["logout"]
            or reply.get("profile") != request["profile"]):
        raise ValueError("receiver reply does not match this maintenance request")
    allowed = {"plan": {"drained", "waiting"}, "apply": {"requested", "complete", "cancelled", "waiting"},
               "verify": {"complete", "waiting"}, "cancel": {"cancelled", "waiting"}}
    if reply.get("status") not in allowed[request["phase"]]:
        raise ValueError("receiver reported an unknown maintenance state")
    return reply


def checked_keeper(mac):
    """The Mac the farm names as its device record's keeper, or None for this one; refused when it is a third Mac."""
    keeper = farm.device_record()
    if keeper is not None and keeper["id"] != mac["id"]:
        raise ValueError("the device record keeper is another Mac; its reservations cannot be fenced here")
    return keeper


def request(mac, here, keeper, phase, **options):
    """What the receiver is asked in phase."""
    return {"version": VERSION, "parent": mac["id"], "sender": here, "senderName": host.mac_name(),
            "keeper": keeper["id"] if keeper else here, "phase": phase, "logout": False, "profile": None,
            "automatic": False, "retryAttended": False, **options}


def drain_reading(mac, request, keeper):
    """Whether the Mac has drained, by both Macs' records: {"status": "drained"} as the receiver answers it (drain),
    or "waiting" with a message. It changes nothing. A receiver that does not answer raises Unconfirmed."""
    if remote.running_on(mac["ssh"]):
        return {"status": "waiting", "message": "work this Mac sent there has not ended"}
    if keeper is None:
        record = sender_devices()
        if shared_devices_held(record):
            return {"status": "waiting", "message": "the farm device record has outstanding reservations: "
                                                    + held_words(shared_devices(record))}
    return call(mac, {**request, "phase": "plan"})


def main(args):
    host.environment_operator()
    mac = farm.find(args.name)
    here = identity()
    if not isinstance(mac.get("id"), str) or not mac["id"] or mac["id"] == here:
        raise ValueError("restart requires a registered remote physical Mac")
    if args.plan or not (args.apply or args.verify or args.cancel):
        return perform(args, mac, here)
    with lock(host.admission_directory() / ("farm-restart-sender-" + uuid.uuid5(uuid.NAMESPACE_OID, mac["id"]).hex + ".lock")):
        return perform(args, mac, here)


def perform(args, mac, here):
    phase = "verify" if args.verify else "cancel" if args.cancel else "apply" if args.apply else "plan"
    keeper = checked_keeper(mac)
    asked = request(mac, here, keeper, phase, logout=args.logout, profile=args.recover_setup, automatic=args.automatic,
                    retryAttended=args.retry_attended)
    if args.recover_setup and (not host.environment_label(args.recover_setup) or args.logout):
        raise ValueError("--recover-setup needs a valid VM profile and an actual reboot")
    if args.retry_attended and (not args.apply or args.automatic):
        raise ValueError("--retry-attended requires --apply without --automatic")
    if args.automatic and not args.apply:
        raise ValueError("--automatic requires --apply")
    if args.wait < 0: raise ValueError("--wait must not be negative")
    if phase == "plan":
        result = call(mac, asked)
        if remote.running_on(mac["ssh"]) or keeper is None and shared_devices_held(sender_devices()):
            result = {**result, "status": "waiting", "message": "the sending Mac has outstanding dispatches or device reservations"}
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "drained" else 75
    with farm.changing() as macs:
        current = farm.find(args.name, macs)
        if current["id"] != mac["id"] or current["ssh"] != mac["ssh"]:
            raise ValueError("registration changed")
        operation = current.get("restart")
        if operation is None:
            if args.verify or args.cancel: raise ValueError("no recorded maintenance operation")
            operation = {"id": uuid.uuid4().hex, "logout": args.logout, "profile": args.recover_setup,
                         "createdPause": current["state"] == farm.ACTIVE, "ssh": mac["ssh"], "parent": mac["id"],
                         "keeper": asked["keeper"], "sent": False}
            current["restart"] = operation
            if operation["createdPause"]:
                current.update(state=farm.PAUSED, pausedBecause=args.reason or "farm restart",
                               pause={"reason": args.reason or "farm restart", "owner": operation["id"],
                                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        if (operation["ssh"] != mac["ssh"] or operation["parent"] != mac["id"]
                or operation["keeper"] != asked["keeper"]
                or args.logout and not operation["logout"] or args.recover_setup and args.recover_setup != operation["profile"]):
            raise ValueError("maintenance registration or requested mode changed")
        if current["state"] != farm.PAUSED:
            raise ValueError("maintenance target must remain paused")
    asked.update(id=operation["id"], logout=operation["logout"], profile=operation["profile"])
    deadline = time.monotonic() + args.wait
    if phase == "apply" and not operation["sent"]:
        while True:
            pending = drain_reading(mac, asked, checked_keeper(mac))
            if pending["status"] == "drained": break
            print(pending.get("message", "waiting for receiver to drain"), file=sys.stderr, flush=True)
            if time.monotonic() >= deadline: return 75
            time.sleep(max(0, min(10, deadline - time.monotonic())))
        with farm.changing() as macs:
            current = farm.find(args.name, macs)
            if current.get("restart") != operation: raise ValueError("maintenance operation changed")
            operation = {**operation, "sent": True}
            current["restart"] = operation
    if phase == "cancel":
        result = call(mac, asked) if operation["sent"] else {"status": "cancelled"}
    else:
        while True:
            keeper = checked_keeper(mac)
            with (host.record_lock() if keeper is None else contextlib.nullcontext()):
                if keeper is None and shared_devices_held(sender_devices()):
                    result = {"status": "waiting", "message": "the farm device record has outstanding reservations"}
                else:
                    result = call(mac, asked, streaming=args.apply)
            if phase != "apply" or result["status"] != "waiting" or time.monotonic() >= deadline:
                break
            print(result["message"], file=sys.stderr, flush=True)
            time.sleep(max(0, min(10, deadline - time.monotonic())))
    print(json.dumps(result, indent=2))
    if (phase == "verify" and result["status"] == "complete") or (phase == "cancel" and result["status"] == "cancelled"):
        with farm.changing() as macs:
            current = farm.find(args.name, macs)
            if current.get("restart") != operation: raise ValueError("maintenance operation changed")
            if phase == "verify" and operation["createdPause"] and current.get("pause", {}).get("owner") == operation["id"]:
                current["state"] = farm.ACTIVE
                current.pop("pause", None)
                current.pop("pausedBecause", None)
            current.pop("restart")
        if phase == "verify":
            print("Check the affected project queues with qk queue status and qk queue doctor.")
        return 0
    return 75


def receive_main(raw):
    try:
        request = json.loads(raw)
        if (not isinstance(request, dict) or request.get("version") != VERSION
                or request.get("phase") not in ("plan", "apply", "verify", "cancel")
                or not all(isinstance(request.get(key), str) and request[key] for key in ("parent", "sender"))
                or request.get("keeper") not in (request["parent"], request["sender"])
                or not isinstance(request.get("senderName"), str) or not request["senderName"]
                or any(type(request.get(key)) is not bool for key in ("logout", "automatic", "retryAttended"))
                or request.get("profile") is not None and not host.environment_label(request["profile"])
                or request["phase"] != "plan" and not re.fullmatch("[0-9a-f]{32}", str(request.get("id", "")))
                or request["automatic"] and request["retryAttended"]):
            raise ValueError("invalid maintenance request")
        try:
            result = receiver(request)
        except Waiting as error:
            result = {"status": "waiting", "message": str(error)}
        print(json.dumps({**result, **{key: request.get(key) for key in ("version", "parent", "id", "phase", "logout", "profile")}}))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, ModuleNotFoundError) as error:
        print(str(error), file=sys.stderr)
        return 75
