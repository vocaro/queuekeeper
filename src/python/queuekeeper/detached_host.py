"""The farm Mac's side of a setup that outlives its connection (detached.run; vocaro/queuekeeper#739).

An installer cut off partway can leave a Mac's tools broken, and the connection that asked for it ends whenever the
sending Mac sleeps. So the installer never runs on the connection: this program takes the whole request first, starts
the installer in a session of its own, with its output in files, and then only follows those files. Whatever becomes of
the connection or the sender, the installer runs to its end or to its time limit.

It is sent over SSH as offload_host.py is: it imports only the standard library and runs on Python 3.9. Its argument is
`{"root": FOLDER, "start": ID, "size": BYTES}`, with a request of that many bytes on standard input, or, on a later
connection, `{"root": FOLDER, "follow": ID, "offset": BYTES}`, the log's bytes heard already. A request cut short starts
nothing, and so does one that arrives only after a later connection asked for it and was told `N`. The request is `{"command": [...], "lock": NAME, "limit": SECONDS, "separate": BOOLEAN, "input": BASE64}`.
Installers that share a lock run one after another.

Each line it writes is a frame, MARK and a letter, then base64: `J` the installer is known here, `L` the log as it
grows, `O` the command's own standard output when `separate`, `E` the end, with the status as JSON, or `{}` when it
ended without one, as after a restart, and `N` that nothing is known here by that ID.

A run's folder, FOLDER/ID, holds `alive`, locked while its runner lives, `log`, `out` and `status.json`."""
import base64
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time

MARK = b"qk-setup:"
# Seconds between looks at a log, seconds an installer past its limit has to end before it is killed, and how long a
# finished run's folder is kept for a sender that has not come back.
POLL, STOP_WAIT, KEPT = 0.2, 10, 7 * 24 * 60 * 60
OVERRAN = 124


def frame(kind, data=b""):
    line = MARK + kind + b" " + base64.b64encode(data) + b"\n"
    while line: line = line[os.write(1, line):]


def ended(directory):
    """Whether the runner of directory's installer has gone: nothing holds its lock, which goes however it ended."""
    with (directory / "alive").open("rb") as alive:
        try: fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return False
    return True


def prune(root):
    for directory in root.iterdir():
        try:
            if directory.is_dir() and time.time() - directory.stat().st_mtime > KEPT \
                    and (not (directory / "alive").exists() or ended(directory)):
                shutil.rmtree(directory, ignore_errors=True)
        except OSError: pass


def install(root, directory, request):
    """Run the request's command, alone among those of its lock, and record how it ended."""
    def say(text): os.write(2, (text + "\n").encode())
    with (root / f"{request['lock']}.lock").open("a") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("setup: another setup is running on this Mac; this one starts when that one ends")
            fcntl.flock(lock, fcntl.LOCK_EX)
        limit, overran = request["limit"], False
        with (directory / "input").open("rb") as given, (directory / "out").open("wb") as out:
            try:
                # The installer inherits the lock, which it then keeps if this runner is killed.
                running = subprocess.Popen(request["command"], stdin=given, stdout=out if request["separate"] else 2,
                                           stderr=2, start_new_session=True, pass_fds=(lock.fileno(),))
            except OSError as error:
                say(f"setup: could not start: {error}")
                status = 127
            else:
                try: status = running.wait(limit)
                except subprocess.TimeoutExpired:
                    overran = True
                    say(f"setup: it reached its limit of {limit:g} s; stopping it")
                    for number in (signal.SIGTERM, signal.SIGKILL):
                        try: os.killpg(running.pid, number)
                        except ProcessLookupError: pass
                        try: running.wait(STOP_WAIT)
                        except subprocess.TimeoutExpired: continue
                        break
                    status = OVERRAN
        (directory / "input").unlink()
        staged = directory / "status.partial"
        with staged.open("w") as stream:
            json.dump({"status": status, "overran": overran}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, directory / "status.json")
        # For whatever the installer left running, such as a service, which holds the same lock.
        fcntl.flock(lock, fcntl.LOCK_UN)


def start(root, identity, size):
    """Take the whole request and start its installer apart from this connection. False, having started nothing, when
    the request was cut short."""
    # sshd's hangup when the connection goes; the installer inherits this, as under nohup.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    data = sys.stdin.buffer.read(size)
    if len(data) != size: return False
    request = json.loads(data)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    prune(root)
    directory = root / identity
    try: directory.mkdir(mode=0o700)
    except FileExistsError: return False  # follow() has said that nothing is here.
    (directory / "input").write_bytes(base64.b64decode(request["input"]))
    log = os.open(directory / "log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    # Held from before the runner starts, so that a follower never finds it free too early.
    with (directory / "alive").open("ab") as alive:
        fcntl.flock(alive, fcntl.LOCK_EX)
        child = os.fork()
        if child == 0:
            try:
                os.setsid()
                if os.fork() == 0:
                    nothing = os.open(os.devnull, os.O_RDONLY)
                    for source, target in ((nothing, 0), (log, 1), (log, 2)): os.dup2(source, target)
                    install(root, directory, request)
            except BaseException as error:
                os.write(log, f"setup: {type(error).__name__}: {error}\n".encode())
            finally:
                os._exit(0)
        os.waitpid(child, 0)
    os.close(log)
    return True


def follow(directory, offset):
    """Send the log from offset and what it gains until the installer ends, then how that was. It stops sooner when the
    sender goes, which changes nothing for the installer."""
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try: directory.mkdir(mode=0o700)
    except FileExistsError: pass  # start() has it, or is about to have its lock.
    else: return frame(b"N")  # The folder now keeps a request still on its way from starting.
    asked = time.monotonic()
    while not (directory / "alive").exists():
        if time.monotonic() - asked > STOP_WAIT: return frame(b"N")
        time.sleep(POLL)
    frame(b"J")
    with (directory / "log").open("rb") as log:
        log.seek(offset)
        while True:
            # Read before the log: what was written before the end is then all there.
            over = ended(directory)
            if chunk := log.read(1 << 16): frame(b"L", chunk)
            elif over: break
            elif select.select([0], [], [], POLL)[0] and not os.read(0, 4096): return
    out = directory / "out"
    if out.exists():
        with out.open("rb") as stream:
            while chunk := stream.read(1 << 16): frame(b"O", chunk)
    status = directory / "status.json"
    frame(b"E", status.read_bytes() if status.exists() else b"{}")


def main(request):
    root = Path.home() / request["root"]
    try:
        if "start" in request:
            if start(root, request["start"], request["size"]): follow(root / request["start"], 0)
            else: frame(b"N")
        else: follow(root / request["follow"], request["offset"])
    except BrokenPipeError:
        # Nothing is left to write to, at exit either.
        os._exit(0)


if __name__ == "__main__":
    main(json.loads(sys.argv[1]))
