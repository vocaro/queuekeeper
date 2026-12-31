"""Network access that the operator approves for one run of a lane in a disposable VM.

A VM has no network of its own. A lane that names hosts reaches them through a proxy in the process that supervises the
VM, on the VM's Mac, and only while an approval made at a terminal on that Mac covers exactly that commit, lane, profile
and those hosts. An approval is used up by the run that takes it. It can also hand the run secrets, such as a signing
key, whose files it names: their contents are read when the run starts and go to the VM alone, never into a record here.
"""
import contextlib
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import time

from . import isolation, offload_host, sandbox

FOLDER = "vm-network-approvals"
LONGEST = 24 * 3600  # seconds an approval can last
SECRET = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
SECRET_BYTES = 64 * 1024
SHORTEST = 8  # characters of a secret's line worth hiding: a shorter one would hide ordinary words
HIDDEN = b"[secret removed]"
# A signed web token, which a tool makes from a key and could print.
TOKEN = re.compile(rb"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
LINE = 1024 * 1024  # bytes of a line held back before it is given in parts
OVERLAP = 8192
REFUSALS = 200  # different hosts kept as refused


def directory():
    return offload_host.admission_directory() / FOLDER


@contextlib.contextmanager
def locked():
    folder = directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"{folder} must be a folder of this account's that no other can read")
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield folder


def approvals():
    """The approvals that still hold, oldest first; one that has expired is deleted."""
    found = []
    with locked() as folder:
        for path in folder.glob("*.json"):
            record = json.loads(path.read_text())
            if record["expires"] <= time.time(): path.unlink()
            else: found.append(record)
    return sorted(found, key=lambda record: record["approved"])


def secret(path):
    """A secret's bytes, from a file that only this account can read."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"{path} must be a file of this account's that no other can read (chmod 600)")
        data = stream.read(SECRET_BYTES + 1)
    if not 0 < len(data) <= SECRET_BYTES: raise ValueError(f"{path} must hold up to {SECRET_BYTES // 1024} KB")
    return data


def approve(profile, commit, lane, network, files, seconds):
    """Record the operator's approval and return it. files is {NAME: path}."""
    offload_host.environment_key("tart", profile)
    network = isolation.endpoints("--allow", network)
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("give the whole 40-digit commit that the run uses")
    if not 0 < seconds <= LONGEST: raise ValueError("an approval lasts up to 24 hours")
    named = {}
    for name, path in files.items():
        if not SECRET.fullmatch(name): raise ValueError(f"name a secret in capital letters, digits and _, not {name!r}")
        path = Path(path).expanduser().absolute()
        try: secret(path)
        except OSError as error: raise ValueError(f"cannot read the secret {name}: {error.strerror}") from None
        named[name] = str(path)
    now = time.time()
    record = {"id": secrets.token_hex(8), "profile": profile, "commit": commit, "lane": lane, "network": list(network),
              "secrets": named, "approved": now, "expires": now + seconds}
    with locked() as folder:
        path = folder / f"{record['id']}.json"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream: json.dump(record, stream)
    return record


def revoke(identity):
    if not re.fullmatch("[0-9a-f]{16}", identity): raise ValueError("give the approval's ID as `qk farm vm network` lists it")
    with locked() as folder:
        try: (folder / f"{identity}.json").unlink()
        except FileNotFoundError: raise ValueError(f"no approval {identity}: it was used, revoked or has expired") from None


def covering(workload):
    """The approval that covers this run, or Unavailable, which says how to make one."""
    request = workload.requirement
    for record in approvals():
        if (record["profile"] == request.profile and record["commit"] == workload.project.commit
                and record["lane"] == workload.lane and tuple(record["network"]) == request.network
                and not workload.arguments): return record
    raise isolation.Unavailable(
        f"{workload.lane} at {workload.project.commit[:12]} asks for the network ({', '.join(request.network)}), and no "
        "approval on the VM's Mac covers it. Its operator approves one run there with `qk farm vm network`, for this "
        "commit, lane, profile and these hosts. A run with arguments of its own cannot be approved. Nothing ran")


class Grant:
    """What one run was approved: the hosts, and the secrets' contents, which no record or message may hold."""

    def __init__(self, network, values):
        self.network, self.secrets = tuple(network), values

    def __repr__(self): return f"Grant({', '.join(self.network)}; {len(self.secrets)} secrets)"


def take(workload):
    """Use up the approval that covers this run."""
    record = covering(workload)
    try: values = {name: secret(path) for name, path in record["secrets"].items()}
    except (OSError, ValueError):
        raise isolation.Unavailable("a secret that the approval names can no longer be read. Nothing ran") from None
    try: revoke(record["id"])
    except ValueError: raise isolation.Unavailable("another run has just used the approval. Nothing ran") from None
    return Grant(record["network"], values)


class PublicProxy(sandbox.Proxy):
    """The proxy for a VM: it reaches the named hosts only at public IPv4 addresses, whatever their names resolve to, so
    that no name leads to this Mac or its local network. IPv6 is left out, since a local machine can have a public one."""

    def __init__(self, network):
        super().__init__(sandbox.hosts(network))
        self.reached = {}

    def connect(self, host, port):
        found = {each[4][0] for each in socket.getaddrinfo(host.strip("[]"), port, socket.AF_INET, socket.SOCK_STREAM)}
        public = [address for address in sorted(found) if self.public(address)]
        if not public or len(public) != len(found): raise sandbox.Refused(f"{host} resolves to a local address")
        upstream = self.reach(public, port)
        with self.lock:
            target = f"{host.lower()}:{port}"
            self.reached[target] = self.reached.get(target, 0) + 1
        return upstream

    @staticmethod
    def public(address):
        parsed = ipaddress.ip_address(address)
        return parsed.is_global and not parsed.is_multicast

    @staticmethod
    def reach(addresses, port):
        for address in addresses[:-1]:
            with contextlib.suppress(OSError): return socket.create_connection((address, port), timeout=sandbox.PROXY_TIMEOUT)
        return socket.create_connection((addresses[-1], port), timeout=sandbox.PROXY_TIMEOUT)

    def names(self, name):
        """Whether the run may reach this name on some port."""
        return any(self.admits(name, port) for port in self.ports())

    def ports(self):
        return sorted({port for _, port in self.named})

    def refuse_name(self, name):
        """Record a name the VM looked up and was not given."""
        with self.lock:
            if name not in self.refused and len(self.refused) < REFUSALS: self.refused.append(name)

    def handle_tls(self, client, port):
        """A connection that a program made to a named host by itself, without asking a proxy: its first message says
        which, as TLS does in the clear. One that names none, or no host of the run's, is closed."""
        upstream = None
        try:
            client.settimeout(sandbox.PROXY_TIMEOUT)
            data = b""
            while (host := server_name(data)) is None:
                chunk = client.recv(65536)
                if not chunk or len(data) + len(chunk) > sandbox.PROXY_HEAD: host = ""; break
                data += chunk
            if not host or not self.admits(host, port): return self.refuse_name(f"{host or 'no name'}:{port}")
            try: upstream = self.connect(host, port)
            except sandbox.Refused: return self.refuse_name(f"{host}:{port}")
            with self.lock:
                if self.closed.is_set(): return
                self.open.update((client, upstream))
            upstream.sendall(data)
            self.relay(client, upstream)
        except OSError: return
        finally:
            for each in (client, upstream):
                if each is None: continue
                with self.lock: self.open.discard(each)
                with contextlib.suppress(OSError): each.close()

    def summary(self):
        """What the run reached and what was refused, for its log. Only hosts and ports, which hold no secret."""
        with self.lock:
            reached = ", ".join(f"{target} ({count})" for target, count in sorted(self.reached.items())) or "nothing"
            refused = ", ".join(sorted(printable(target) for target in self.refused)) or "nothing"
        return f"queuekeeper: guest network: reached {reached}; refused {refused}\n"


def server_name(data):
    """The host that the start of a TLS connection names (RFC 8446 and RFC 6066): None while more of it is to come, and
    '' when it names none or is no TLS."""
    message, at = b"", 0
    while True:
        if len(data) >= at + 1 and data[at] != 22: return ""
        if len(data) < at + 5: return None
        length = int.from_bytes(data[at + 3:at + 5], "big")
        if len(data) < at + 5 + length: return None
        message += data[at + 5:at + 5 + length]
        at += 5 + length
        if message[:1] not in (b"", b"\x01"): return ""
        if len(message) >= 4 and len(message) >= 4 + int.from_bytes(message[1:4], "big"): break
    def block(start, size):
        """(what a length of size bytes at start covers, where it ends)"""
        end = start + size + int.from_bytes(message[start:start + size], "big")
        if end > len(message): raise ValueError
        return message[start + size:end], end
    try:
        at = 4 + 2 + 32
        for size in (1, 2, 1): _, at = block(at, size)  # the session, the ciphers and the compressions
        extensions, _ = block(at, 2)
        at = 0
        while at + 4 <= len(extensions):
            length = int.from_bytes(extensions[at + 2:at + 4], "big")
            if extensions[at:at + 2] == b"\0\0":
                # A list with one entry: its length, the kind 0 for a host, the name's length and the name.
                name = extensions[at + 9:at + 4 + length]
                if extensions[at + 6] or len(name) != int.from_bytes(extensions[at + 7:at + 9], "big"): return ""
                return name.decode("ascii").lower()
            at += 4 + length
    except (ValueError, IndexError): pass
    return ""


def printable(target):
    return re.sub(r"[^A-Za-z0-9.:\[\]_-]", "?", target)[:260]


class Redactor:
    """Takes the secrets out of what a VM sent: each whole, each of its lines, and its text without line breaks, as well
    as any signed web token. It cannot know a secret that the VM's programs encoded in some other way."""

    def __init__(self, values):
        found = set()
        for value in values:
            lines = [line.strip() for line in value.split(b"\n")]
            body = b"".join(line for line in lines if not line.startswith(b"-----"))
            found.update((value.strip(), body, *(line for line in lines if not line.startswith(b"-----"))))
        self.found = sorted((each for each in found if len(each) >= SHORTEST), key=len, reverse=True)
        self.held = {}

    def clean(self, data):
        for each in self.found: data = data.replace(each, HIDDEN)
        return TOKEN.sub(HIDDEN, data)

    def feed(self, channel, data):
        """data of a stream, cleaned, with an unfinished line held back until the rest of it comes."""
        data = self.held.pop(channel, b"") + data
        end = data.rfind(b"\n") + 1
        if len(data) - end > LINE:
            data = self.clean(data)
            end = max(end, len(data) - OVERLAP)
        self.held[channel] = data[end:]
        return self.clean(data[:end])

    def rest(self, channel):
        return self.clean(self.held.pop(channel, b""))


def arguments(actions):
    command = actions.add_parser("network", help="approve one run of a lane in a VM on this Mac to reach the hosts it names",
                                 description="Run on the VM's own Mac, at a terminal. Without --commit, lists the approvals.")
    command.add_argument("profile", nargs="?")
    command.add_argument("--commit", metavar="SHA", help="the whole commit of the project that the run uses")
    command.add_argument("--lane")
    command.add_argument("--allow", action="append", default=[], metavar="HOST:PORT", help="a host the lane names (repeatable); "
                         "together they must be exactly the lane's isolation.network")
    command.add_argument("--secret", action="append", default=[], metavar="NAME=FILE",
                         help="a file on this Mac whose contents the run finds in its folder of secrets (repeatable)")
    command.add_argument("--hours", type=float, default=2, help="how long the approval waits for its run (default 2, at most 24)")
    command.add_argument("--revoke", metavar="ID", help="withdraw an approval that no run has used")


def line(record):
    named = f"; secrets {', '.join(sorted(record['secrets']))}" if record["secrets"] else ""
    until = time.strftime("%Y-%m-%d %H:%M", time.localtime(record["expires"]))
    return (f"{record['id']}  {record['profile']}  {record['lane']} at {record['commit'][:12]}  "
            f"{', '.join(record['network'])}{named}; until {until}")


def main(args):
    """`qk farm vm network`. farm.change_environment has checked that no project's run started it."""
    if args.revoke:
        revoke(args.revoke)
        print(f"Revoked {args.revoke}.")
        return 0
    if args.commit is None:
        if args.lane or args.allow or args.secret: raise ValueError("an approval needs --commit")
        for record in approvals(): print(line(record))
        return 0
    if not args.profile or not args.lane or not args.allow:
        raise ValueError("an approval needs PROFILE, --commit, --lane and --allow")
    files = {}
    for word in args.secret:
        name, equals, path = word.partition("=")
        if not equals or not path or name in files: raise ValueError("give each --secret once, as NAME=FILE")
        files[name] = path
    network = isolation.endpoints("--allow", args.allow)
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise ValueError("approve a VM's network yourself, at a terminal on this Mac")
    print(f"One run of {args.lane} at {args.commit} in a disposable VM of {args.profile} may reach:")
    for entry in network: print(f"  {entry}")
    if files:
        print(f"Its programs can read these secrets and send them to those hosts: {', '.join(sorted(files))}")
    print("Whatever the lane's command does there, such as an upload, is approved with it.")
    try: answer = input("Type approve to allow it, or press Return to cancel: ")
    except EOFError: answer = ""
    if answer.strip().lower() != "approve":
        print("Not approved; nothing changed.")
        return 1
    print("Approved: " + line(approve(args.profile, args.commit, args.lane, network, files, args.hours * 3600)))
    return 0
