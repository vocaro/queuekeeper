"""Run an installer on a farm Mac so that neither a dropped connection nor this Mac's sleep can cut it off partway
(vocaro/queuekeeper#739). detached_host.py, which that Mac runs, starts it apart from the connection; this side sends
the request, shows the log as it grows and reconnects to collect the result."""
import base64
import json
from pathlib import Path
import select
import subprocess
import sys
import time
import uuid

from . import detached_host, processes

# Beside the farm's checkouts there.
FOLDER = "setups"
# The system's Python, which no installer replaces while it runs. Homebrew needs the command line tools it comes with.
PYTHON = "/usr/bin/python3"


class _Heard:
    """What the connections of one run have brought, in order."""

    def __init__(self, show):
        self.show, self.log, self.offset, self.out = show, b"", 0, b""
        self.known, self.absent, self.end, self.stray = False, False, None, []

    def take(self, line):
        if not line.startswith(detached_host.MARK):
            self.stray.append(line.decode(errors="replace").rstrip())
            return
        kind, _, data = line[len(detached_host.MARK):].partition(b" ")
        # ssh's own words can land inside a frame as the connection ends: ValueError, and the log is asked for again.
        data = base64.b64decode(data, validate=True)
        if kind == b"J": self.known = True
        elif kind == b"N": self.absent = True
        elif kind == b"O": self.out += data
        elif kind == b"E": self.end = json.loads(data)
        elif kind == b"L":
            self.offset += len(data)
            *lines, self.log = (self.log + data).split(b"\n")
            for each in lines: self.show(each.decode(errors="replace"))

    def close(self):
        if self.log: self.show(self.log.decode(errors="replace"))


def _carry(channel, heard, data, host):
    """Send data and take what channel brings until its end: its exit status. A line cut short is dropped."""
    pending = b""
    try:
        try:
            channel.stdin.write(data)
            channel.stdin.flush()
        except OSError: pass  # The connection has ended, which its output says.
        while True:
            if processes.requested() is not None:
                raise processes.Interrupted(processes.requested(), f"while following the setup of {host}, which goes on there")
            if not select.select([channel.stdout], [], [], 0.5)[0]: continue
            chunk = channel.stdout.read1(1 << 16)
            if not chunk: break
            *lines, pending = (pending + chunk).split(b"\n")
            try:
                for line in lines: heard.take(line)
            except ValueError: return 255
        # ssh's own last words may lack a newline; a frame without one is incomplete.
        if pending and not pending.startswith(detached_host.MARK): heard.take(pending)
        return channel.wait()
    finally:
        if channel.poll() is None: channel.terminate()
        channel.wait()
        for pipe in (channel.stdin, channel.stdout):
            try: pipe.close()
            except OSError: pass


def run(host, command, *, limit, lock, show, data=b"", separate=False, before="", refusal=None):
    """Run command, a list, on host with data as its input, and return (its status, its own standard output when
    separate, else b""). show is given each line of the log. It may run for limit seconds, and waits for any other of the
    same lock there. before is shell that runs first, on the connection, and may end it with the status refusal,
    whose words are shown and with nothing started.

    Raise remote.Unavailable when nothing was started, and remote.Lost when it was, or may have been, and no connection
    brought its end within limit and a margin of this Mac's waking time without contact."""
    from . import remote
    identity = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    request = json.dumps({"command": command, "lock": lock, "limit": limit, "separate": separate,
                          "input": base64.b64encode(data).decode("ascii")}).encode()
    source, root = Path(detached_host.__file__).read_text(), f"{remote.ROOT}/{FOLDER}"
    heard, name = _Heard(show), remote.called(host)

    def connect(words, sending=b""):
        script = remote.host_command(source, json.dumps({"root": root, **words}), python=PYTHON)
        channel = subprocess.Popen([*remote.SSH, *remote.moved(host), host, remote.login(before + script if sending else script)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   env=remote.environment())
        return _carry(channel, heard, sending, name)

    slept = remote.asleep()
    status = connect({"start": identity, "size": len(request)}, request)
    if heard.end is None and not heard.known:
        said = "\n".join(heard.stray)
        if refusal is not None and status == refusal:
            for line in heard.stray: show(line)
            return refusal, b""
        if 0 < status < 255: raise remote.no_toolkit(host, status, remote.last_line(said))
        # Any other end may have come after the whole request arrived.
        if status == 255 and (failure := remote.never_connected(host, said, slept)): raise failure
    contact = time.monotonic()
    if heard.end is None:
        print(f"queuekeeper: the connection to {name} ended. A setup that has started goes on there. Reconnecting to "
              "collect its result", file=sys.stderr, flush=True)
    while heard.end is None:
        was, heard.known, heard.absent, heard.out = heard.known, False, False, b""
        connect({"follow": identity, "offset": heard.offset})
        if heard.absent and not was:
            raise remote.Unavailable(f"the connection to {name} ended before the setup started there, and nothing was "
                                     "installed. Run it again")
        if heard.absent: raise remote.Lost(f"{name} no longer has the setup's record, so how it ended is unknown")
        if heard.end is not None: break
        if heard.known: contact = time.monotonic()
        else: heard.known = was
        if time.monotonic() - contact > limit + remote.REATTACH_GRACE:
            raise remote.Lost(f"no connection to {name} brought the setup's result, so how it ended is unknown. It stops "
                              f"there by itself at its limit of {limit:g} s. Run it again to check what is installed")
        paused = time.monotonic()
        while time.monotonic() - paused < remote.REATTACH_PAUSE and processes.requested() is None: time.sleep(0.2)
    heard.close()
    if "status" not in heard.end:
        raise remote.Lost(f"the setup ended on {name} without a result, as when that Mac restarts. Run it again to check "
                          "what is installed")
    return heard.end["status"], heard.out
