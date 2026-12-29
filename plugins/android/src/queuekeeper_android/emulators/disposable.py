"""Private, single-run AVDs made by StaticSVG's two headless API 35 test runners.

The runner creates a new home, passes its AVD name and console port explicitly, disables
snapshots and terminates the emulator in finally. Neither a name nor an idle disk proves this.
Keep the log and private Android user folder beside the AVD, and never follow a recorded path.
"""
import hashlib
import os
from pathlib import Path
import re
import stat

from queuekeeper import disk
from queuekeeper_mobile import devices
from . import avd

CATEGORY = "android-test-avds"
# Benchmarks/Animation/clients/emulator.py and scripts/test-donner-android.py.
LAYOUTS = (("clients", r"avd(?:-r[0-9]+)?", "staticsvg-animation-client-api35"),
           ("css-sampling", r"android-avd(?:-retest)?", "staticsvg-donner-api35"),
           ("smil", r"android-avd(?:-retest)?", "staticsvg-donner-api35"))
FILES = frozenset("""
    initrd bootcompleted.ini version_num.cache hardware-qemu.ini cache.img.qcow2 userdata-qemu.img
    encryptionkey.img multiinstance.lock read-snapshot.txt config.ini qemu-version.txt userdata-qemu.img.qcow2
    netsim.ini emu-launch-params.txt cache.img emulator-user.ini encryptionkey.img.qcow2
    modem_simulator/iccprofile_for_sim_tel_alaska.xml modem_simulator/iccprofile_for_sim0.xml
    modem_simulator/modem_nvram.json modem_simulator/iccprofile_for_carrierapitests.xml
    modem_simulator/etc/modem_simulator/files/numeric_operator.xml
""".split())
DIRECTORIES = {"tmpAdbCmds", "modem_simulator", "modem_simulator/etc",
               "modem_simulator/etc/modem_simulator", "modem_simulator/etc/modem_simulator/files"}


def owned(info):
    return info.st_uid == os.getuid() and not info.st_mode & 0o022


def private_folder(path):
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and owned(info) and not (path / ".git").exists(follow_symlinks=False)
    except OSError:
        return False


def homes(tmp):
    """Walk only the known scratch layouts, checking each directory before looking inside it."""
    if disk.path_state(tmp) != "present": return
    roots = [tmp, *(p for p in tmp.iterdir() if re.fullmatch("staticsvg-[0-9a-f]{8}", p.name) and private_folder(p))]
    for root in roots:
        agents = root / "agents"
        if not private_folder(agents): continue
        for issue in sorted(agents.iterdir()):
            if not re.fullmatch("issue-[0-9]+", issue.name) or not private_folder(issue): continue
            for client, pattern, name in LAYOUTS:
                parent = issue / client
                if not private_folder(parent): continue
                for home in sorted(parent.iterdir()):
                    if re.fullmatch(pattern, home.name) and private_folder(home):
                        yield home, name


def inventory(folder):
    """All paths that may be removed, plus the log used to prove shutdown."""
    home = folder.parent
    expected = {folder, folder.with_suffix(".ini"), home / "emulator.log", home / "user"}
    if not private_folder(home / "user") or set(home.iterdir()) != expected:
        raise ValueError("unrecognized Android home")
    root = folder.lstat()
    entries = {folder: root}
    def visit(path):
        info = path.lstat()
        if not owned(info) or info.st_dev != root.st_dev: raise ValueError("ownership or volume changed")
        if stat.S_ISDIR(info.st_mode):
            if path != folder and str(path.relative_to(folder)) not in DIRECTORIES:
                raise ValueError("unexpected AVD directory")
            for child in sorted(path.iterdir()): visit(child)
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("linked or irregular AVD file")
        elif path.parent != folder.parent and str(path.relative_to(folder)) not in FILES:
            raise ValueError("unexpected AVD file")
        entries[path] = info
    visit(folder)
    visit(folder.with_suffix(".ini"))
    visit(folder.parent / "emulator.log")
    return entries


def proof(host, folder, entries):
    """The port and shutdown PID, only when all the runner's independent records agree."""
    name, home = folder.stem, folder.parent
    def lines(path):
        if path not in entries or entries[path].st_size > 1024 * 1024: raise ValueError("missing or oversized record")
        return path.read_text().splitlines()
    def settings(path, expected):
        found = {}
        for line in lines(path):
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or key in found: raise ValueError("ambiguous AVD settings")
            found[key] = value.strip()
        if not expected.items() <= found.items(): raise ValueError("AVD settings do not match the private run")

    settings(folder.with_suffix(".ini"), {"path": str(folder), "target": "android-35"})
    settings(folder / "config.ini", {"image.sysdir.1": "system-images/android-35/default/arm64-v8a/",
                                      "abi.type": "arm64-v8a"})
    settings(folder / "hardware-qemu.ini", {"avd.name": name, "avd.id": name, "android.avd.home": str(home),
                                            "disk.dataPartition.path": str(folder / "userdata-qemu.img"),
                                            "disk.cachePartition.path": str(folder / "cache.img"),
                                            "disk.encryptionKeyPartition.path": str(folder / "encryptionkey.img")})
    launch = lines(folder / "emu-launch-params.txt")
    sdk = str(host.home / "Library/Android/sdk/emulator/emulator")
    source = re.escape(str(host.home / ".codex/worktrees")) + "/[a-zA-Z0-9_-]+/StaticSVG"
    if len(launch) != 14 or not re.fullmatch(source, launch[0]): raise ValueError("unrecognized runner checkout")
    if not re.fullmatch("[0-9]{4}", launch[7]): raise ValueError("invalid emulator port")
    port = int(launch[7])
    if port not in avd.PORTS or launch[1:] != [sdk, "11", sdk, "-avd", name, "-port", str(port),
                                              "-no-window", "-no-audio", "-no-snapshot", "-no-metrics",
                                              "-gpu", "swiftshader_indirect"]:
        raise ValueError("unrecognized emulator launch")
    if not all(folder / key in entries for key in ("bootcompleted.ini", "userdata-qemu.img.qcow2", "multiinstance.lock")):
        raise ValueError("incomplete AVD")
    if entries[folder / "multiinstance.lock"].st_size: raise ValueError("unexpected emulator lock")
    log = "\n".join(lines(home / "emulator.log"))
    match = re.search(r"Wait for emulator \(pid ([1-9][0-9]{0,8})\) [0-9]+ seconds to shutdown gracefully", log)
    if not match or log.count("androidboot.qemu.avd_name=") != 1 or \
            f"androidboot.qemu.avd_name={name}\n" not in log[:match.start()] or \
            "Boot completed in " not in log[:match.start()] or \
            "Snapshots have been disabled by the user" not in log[match.end():] or \
            "Saving snapshot 'default_boot' took " not in log[match.end():]:
        raise ValueError("no matching boot and shutdown evidence")
    return port, int(match[1])


def reserved(name, port):
    path = devices.record_path()
    if path != devices.default_path() or disk.path_state(path) != "present" or not path.is_file():
        return "cannot verify the account's device record"
    before = path.lstat()
    record = devices.Record(path).load()
    after = path.lstat()
    if (before.st_ino, before.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
        return "device record changed"
    names = {name, f"avd:{name}"}
    serial = f"emulator-{port}"
    queues = record.get("queues", {})
    if not isinstance(queues, dict): return "invalid reservation queues"
    if any(key.casefold() in names | {serial} for key in queues): return "a reservation queue names the emulator"
    for key, entry in record["devices"].items():
        if not isinstance(entry, dict): return "invalid device record"
        identifiers = {str(value).casefold() for value in (key, entry.get("device"), entry.get("serial"))}
        if identifiers & names: return "known to the emulator pool"
        if entry.get("state") != "released" and (str(entry.get("port")) == str(port) or serial in identifiers):
            return "a reservation names the emulator port"
    return None


def in_use(host, usage, folder, port, pid):
    serial = f"emulator-{port}"
    if usage.of(folder.parent) or usage.naming(folder.stem) or usage.naming(serial):
        return "a process uses the emulator"
    try: os.kill(pid, 0)
    except ProcessLookupError: pass
    else: return "shutdown PID is still present"
    if not avd.ports_stopped(port): return "emulator ports not confirmed closed"
    if host.scoped:
        # Include the runner's --avd-home argument, in either spelling of /tmp.
        pattern = "|".join((folder.stem, serial, str(folder.parent).removeprefix("/private")))
        if reason := disk.scoped_use(host.run, folder.parent, pattern): return reason
    return reserved(folder.stem, port)


def fingerprint(entries):
    identity = hashlib.sha256()
    for path, info in entries.items():
        identity.update(str((str(path), info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)).encode())
    return identity.hexdigest()


def items(host, usage, sizes):
    found = []
    if not host.temp_roots: return found
    for home, name in homes(host.temp_roots[0][0]):
        folder = home / (name + ".avd")
        if host.target and host.target != str(folder): continue
        if not folder.is_dir(follow_symlinks=False): continue
        idle = None
        try:
            entries = inventory(folder)
            port, pid = proof(host, folder, entries)
            idle = host.now - max(info.st_mtime for info in entries.values())
            reason = "changed within the last hour" if idle < disk.window(host, 3600) else in_use(
                host, usage, folder, port, pid)
            identity = fingerprint(entries)
            if not reason and host.scoped and (disk.path_state(folder) != "present" or
                                               identity != fingerprint(inventory(folder))):
                reason = "changed while checking process use"
        except (OSError, devices.Refused, UnicodeError):
            reason = "could not verify the AVD, its device record or process use"
        except ValueError as error:
            reason = str(error)
        if reason:
            found.append(disk.Item(CATEGORY, str(folder), disk.KEPT, reason, sizes.of(folder), idle=idle))
            continue
        pointer = folder.with_suffix(".ini")
        found.append(disk.Item(CATEGORY, str(folder), disk.CANDIDATE,
                               f"private StaticSVG run shut down, no reservation or process, idle {disk.age(idle)}",
                               sizes.of(folder) + sizes.of(pointer), ["rm", "-r", "--", str(folder), str(pointer)],
                               idle, identity=identity))
    return found
