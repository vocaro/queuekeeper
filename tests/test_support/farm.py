"""A farm for a test: the Macs its farm.json names, in the test's HEAVY_SLOT_DIR namespace (queuekeeper.farm)."""
import contextlib
import json
import subprocess
import uuid
from unittest.mock import patch

from queuekeeper import farm, offload_host, remote

USES = ()


def mac(host, name=None, state=farm.ACTIVE):
    """A farm Mac reached at the SSH destination host, named name, else host."""
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_DNS, host)).upper(), "name": name or host, "ssh": host,
            "state": state, "added": "2026-11-15T00:00:00Z"}


def write(*hosts):
    """Make the farm the Macs reached at hosts, in that order: each an SSH destination, or a mac()."""
    path = farm.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    macs = [host if isinstance(host, dict) else mac(host) for host in hosts]
    path.write_text(json.dumps({"version": farm.VERSION, "macs": macs}))
    return path


@contextlib.contextmanager
def only(*hosts):
    """The farm as write(*hosts) makes it, for the block, and as it was after it."""
    path = farm.path()
    before = path.read_bytes() if path.exists() else None
    write(*hosts)
    try:
        yield path
    finally:
        if before is None: path.unlink(missing_ok=True)
        else: path.write_bytes(before)


def use(case, *hosts):
    """Make the farm write(*hosts)'s for the rest of the test case's test, in whatever namespace it runs in."""
    entered = only(*hosts)
    entered.__enter__()
    case.addCleanup(entered.__exit__, None, None, None)


# What `route -n get` says of an address reached each way, and the flags `ifconfig` gives its interface, as macOS 27.3
# printed them on 2026-12-24, with the addresses replaced: through a VPN's utun, through a router, and directly on the
# network this Mac is attached to.
VPN = ("", "utun9", "UP,HOST,DONE,WASCLONED,IFSCOPE,IFREF", "UP,POINTOPOINT,RUNNING,MULTICAST")
ROUTER = ("    gateway: 192.0.2.1\n", "en0", "UP,GATEWAY,DONE,STATIC,PRCLONING,GLOBAL",
          "UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST")
DIRECT = ("", "en0", "UP,HOST,DONE,LLINFO,WASCLONED,IFSCOPE,IFREF", "UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST")


@contextlib.contextmanager
def routes(ways, **settings):
    """Have ssh reach each host of ways at an address of its own, which this Mac reaches as ways says: VPN, ROUTER,
    DIRECT, or None for a route that cannot be read. settings are further `ssh -G` keywords every host has."""
    addresses = {host: f"192.0.2.{number}" for number, host in enumerate(ways, 10)}
    run = subprocess.run

    def answer(command, *arguments, **options):
        if command[0] not in ("/sbin/route", "/sbin/ifconfig"): return run(command, *arguments, **options)
        for host, way in ways.items():
            if way is None: continue
            gateway, interface, route, flags = way
            if command[0] == "/sbin/route" and command[-1] == addresses[host]:
                said = f"   route to: {addresses[host]}\n{gateway}  interface: {interface}\n      flags: <{route}>\n"
                return subprocess.CompletedProcess(command, 0, said, "")
            if command[0] == "/sbin/ifconfig" and command[1] == interface:
                return subprocess.CompletedProcess(command, 0, f"{interface}: flags=8051<{flags}> mtu 1280\n", "")
        return subprocess.CompletedProcess(command, 1, "", "route: writing to routing socket: not in table\n")

    with patch.object(remote, "ssh_settings", lambda host: {"hostname": addresses.get(host, host), **settings}), \
            patch.object(remote.subprocess, "run", answer):
        yield addresses


def choice(offered, *hosts):
    """Why an offer this Mac may take goes to this Mac's queue rather than to the Macs at hosts, else to the one
    asked last, all taken as reached; or None when one of them is offered it (remote.Offer.attempt)."""
    offered.hosts, offered.choosing = hosts or ((offered.host or "fake"),), True
    with patch.object(remote, "reachable"):
        try: offered.attempt()
        except remote.Loaded as loaded: return str(loaded)
    return None


def takes_foreground(case, on=True):
    """Have this Mac's own settings, in the test's HEAVY_SLOT_DIR namespace, say that it takes foreground work, or
    with on False say nothing of it, for the rest of the test case's test: what makes a Mac one whose foreground
    queuekeeper takes for a run, in this process and in every queuekeeper the test starts (offload_host.mac_settings,
    vocaro/queuekeeper#211). The settings are as they were after it."""
    path = offload_host.admission_directory() / offload_host.MAC_SETTINGS
    before = path.read_bytes() if path.exists() else None
    def restore():
        if before is None: path.unlink(missing_ok=True)
        else: path.write_bytes(before)
    case.addCleanup(restore)
    offload_host.mark_foreground(on)
    return path
