"""Creator-side Finder windows, held by a resident observer until a foreground run ends (#99).

Drivers call create(path), or `qk devices finder-window PATH`. Only this service's creation
results are eligible for cleanup. Tokens persisted in the lease are evidence, never replayable
window locators: if the observer is lost, a later process must leave those windows alone.
"""
import contextlib
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import uuid

from . import reservations

ENDPOINT = "QUEUEKEEPER_FINDER_ENDPOINT"
SWITCH = "QUEUEKEEPER_FINDER_WINDOWS"
LIMIT = 65536


class Unavailable(RuntimeError):
    pass


class CleanupIncomplete(RuntimeError):
    restored = False


def exchange(endpoint, message):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(60)
        connection.connect(endpoint)
        connection.sendall(json.dumps(message).encode() + b"\n")
        with connection.makefile("rb") as stream:
            line = stream.readline(LIMIT + 1)
        if not line or len(line) > LIMIT: raise Unavailable("the Finder observer's response was lost")
        reply = json.loads(line)
        if "error" in reply: raise Unavailable(reply["error"])
        return reply["result"]


def create(path):
    """Create a Finder window under this run's resident observer; return its opaque window record.

    It closes when the foreground run ends, even if the driver exits unsuccessfully. Only folders
    are accepted. This requires a foreground run (`qk remote admit --foreground` or a foreground lane).
    """
    endpoint = os.environ.get(ENDPOINT)
    if not endpoint: raise Unavailable("this foreground run has no resident Finder observer")
    folder = Path(path).expanduser().resolve(strict=True)
    if not folder.is_dir(): raise ValueError("a Finder window needs a folder")
    return exchange(endpoint, {"action": "create", "path": str(folder)})


class Session:
    def __init__(self, owner, record, *, backend=None):
        self.owner, self.record = owner, record
        entry = reservations.require_foreground(owner, record)
        self.identity = reservations.identity(entry)
        self.backend_factory = backend
        self.backend = None
        self.windows = {}
        self.problem = None
        self.uncertain = False

    def lease(self):
        entry = reservations.require_foreground(self.owner, self.record)
        if reservations.identity(entry) != self.identity:
            raise Unavailable("the creator's foreground lease has been replaced")
        return entry

    def check(self):
        entry = self.lease()
        if self.backend is not None and reservations.process_start(self.backend.pid) != self.start:
            raise Unavailable("the creator's Finder process has ended or been replaced")
        if self.problem: raise Unavailable(self.problem)
        return entry

    def open(self, path):
        # The native observer and every retained AX reference belong to this service's one thread.
        self.check()
        path = Path(path).resolve(strict=True)
        if not path.is_dir(): raise ValueError("a Finder window needs a folder")
        if self.backend is None:
            factory = self.backend_factory
            if factory is None:
                from .finder_accessibility import Observer
                factory = Observer
            self.backend = factory()
            self.start = reservations.process_start(self.backend.pid)
            if self.start is None: raise Unavailable("Finder ended before observation began")
        with self.record._exclusive():
            self.check()
            try: ref, number = self.backend.create(path, self.check)
            except Exception as error:
                self.uncertain |= getattr(error, "restored", True) is False
                raise
            token = "finder:" + uuid.uuid4().hex
            window = {"pid": self.backend.pid, "start": self.start, "token": token}
            self.windows[token] = {"ref": ref, "window": window, "number": number}
        # A creator never adopts a newer lease merely to retry a stale revision.
        for _attempt in range(3):
            entry = self.check()
            try:
                self.record.record_window(owner=self.owner, revision=entry["revision"], **window)
                return window
            except reservations.Stale: continue
        raise Unavailable("the foreground record kept changing while recording the created window")

    def close(self, token):
        if token not in self.windows: raise Unavailable("the token was not created by this observer")
        item = self.windows[token]
        if "result" in item: return item["result"]
        with self.record._exclusive():
            self.check()
            result = self.backend.close(item["ref"], self.check)
        item["result"] = result
        return result

    def settle(self):
        results = []
        for token, item in self.windows.items():
            try: result = self.close(token)
            except Exception as error:
                self.uncertain |= getattr(error, "restored", True) is False
                result = f"left: {error}"
            results.append({**item["window"], "result": result})
        return results

    def record_results(self, results):
        """Record cleanup under the captured lease, including its protected uncertainty reason.

        This is evidence, not a UI operation, so it can be written after the lease became
        uncertain. Generic update deliberately refuses uncertainReason; this operation owns it.
        """
        def change(current, _record):
            reservations._owned(reservations.FOREGROUND, current, self.owner)
            if reservations.identity(current) != self.identity:
                raise Unavailable("the creator's foreground lease has been replaced")
            updated = {**current, "finderWindows": results}
            if self.uncertain:
                reason = "a Finder close was not verified"
                previous = current.get("uncertainReason")
                if previous and reason not in previous: reason = f"{previous}; {reason}"
                elif previous: reason = previous
                updated.update(uncertain=True, uncertainReason=reason)
            return updated

        for _attempt in range(3):
            current = self.record.entry(reservations.FOREGROUND)
            try:
                return self.record._change(reservations.FOREGROUND, (current or {}).get("revision", 0), change)
            except reservations.Stale: continue
        raise Unavailable("the foreground record kept changing while recording Finder cleanup")

    def stop(self):
        if self.backend is not None: self.backend.stop()


class Server:
    def __init__(self, endpoint, session):
        self.session = session
        self.control = uuid.uuid4().hex
        self.problem = None
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(endpoint)
        self.listener.listen(4)
        self.listener.settimeout(.02)
        self.thread = threading.Thread(target=self.run, name="queuekeeper-finder", daemon=True)
        self.thread.start()

    def run(self):
        try:
            while True:
                try: connection, _address = self.listener.accept()
                except TimeoutError:
                    if self.session.backend is not None:
                        try: self.session.backend.pump(.01)
                        except Exception as error: self.session.problem = str(error)
                    continue
                stop = False
                with connection:
                    connection.settimeout(10)
                    try:
                        with connection.makefile("rb") as stream:
                            line = stream.readline(LIMIT + 1)
                        if len(line) > LIMIT: raise ValueError("Finder request is too large")
                        request = json.loads(line)
                        action = request.get("action")
                        if action == "create": result = self.session.open(request["path"])
                        elif action == "settle" and request.get("control") == self.control:
                            result, stop = self.session.settle(), True
                        else: raise ValueError("unknown Finder observer request")
                        reply = {"result": result}
                    except Exception as error:
                        reply = {"error": str(error)}
                    try: connection.sendall(json.dumps(reply).encode() + b"\n")
                    except OSError: pass  # A departed client never cancels cleanup of a window already created.
                if stop: break
        except Exception as error:
            self.problem = str(error)
        finally:
            self.session.stop()
            self.listener.close()


@contextlib.contextmanager
def guarded(owner, *, record, said, **_options):
    """Keep the creator service through the command and its guards, then close its windows under the same lease."""
    if os.environ.get(SWITCH) == "off":
        yield
        return
    with tempfile.TemporaryDirectory(prefix="qkf-") as directory:
        endpoint = str(Path(directory) / "s")
        session = Session(owner, record)
        server = Server(endpoint, session)
        previous = os.environ.get(ENDPOINT)
        os.environ[ENDPOINT] = endpoint
        try:
            yield
        finally:
            if previous is None: os.environ.pop(ENDPOINT, None)
            else: os.environ[ENDPOINT] = previous
            results = None
            try:
                results = exchange(endpoint, {"action": "settle", "control": server.control})
                for window in results:
                    said(f"queuekeeper: Finder window {window['token']}: {window['result']}")
                if results or session.uncertain:
                    session.record_results(results)
            except Exception as error:
                said(f"queuekeeper: Finder observer cleanup unavailable; its windows were left: {error}")
            finally:
                server.thread.join(timeout=5)
                if server.thread.is_alive():
                    raise CleanupIncomplete("Finder observer did not stop; keep the foreground until its work ends")
                if session.uncertain:
                    raise CleanupIncomplete("a Finder close was not verified; the foreground remains held")
