"""The dashboard's server: `qk dashboard`.

    /                                  the page, which is also every path below /all/ and /r/: / and /all/TAB
                                       show every repository at once, /r/REPOSITORY/TAB one of them
    /static/NAME                       the page's own script and styles
    /panels/NAME.js                    a panel's script
    /api/panels                        the panels, in tab order
    /api/repositories                  the repositories, each with what its queue is doing
    /api/all/panel/NAME                a panel's data for every repository, the request's query passed to the panel
    /api/r/REPOSITORY/panel/NAME       a panel's data for a repository, the request's query passed to the panel

Started from a Git checkout of Queuekeeper, it registers as a process that restarts itself (queuekeeper.restartable):
once that checkout's HEAD moves, as when the queue's worker fast-forwards the shared checkout after a landing, it
replaces itself with the same command from the new code, so a dashboard left open never holds the checkout behind
(vocaro/queuekeeper#159). Each answer names the commit it serves, by which an open page reloads itself after the
server has moved.

It answers GET and HEAD alone, and only a request whose Host names this Mac: a page elsewhere that pointed a name of its own
at this address would otherwise read the queue through its visitor's browser. It binds 127.0.0.1 unless told
otherwise, and says so when it is told. The optional HTTPS mode requires a password for every read.

A port another dashboard already serves is taken over: the server there, known by the header every answer of a
dashboard carries, is sent SIGTERM and the new one binds once it has gone. `--no-replace` refuses instead, and a port
some other program holds is always refused."""
import argparse
import base64
import hmac
import errno
import http.client
import http.server
import json
import os
import re
from pathlib import Path
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
import webbrowser

from queuekeeper import restartable, views
from queuekeeper_sections import overview, registry, repository
from . import panels

PORT, BIND = 8750, "127.0.0.1"
STATIC = Path(__file__).parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml"}
LOCAL = {"localhost", "127.0.0.1", "[::1]"}
POLICY = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


class Refused(Exception):
    def __init__(self, status, words):
        super().__init__(words)
        self.status = status


class App:
    """What the server serves: the repositories given, and those the registry lists, read again at each listing."""

    def __init__(self, given=()):
        self.given = [Path(root).resolve() for root in given]
        self.lock = threading.Lock()
        self.repositories = {}
        self.refresh()

    def refresh(self):
        roots = list(dict.fromkeys([*self.given, *registry.known()]))
        with self.lock:
            by_root = {found.root: found for found in self.repositories.values()}
            fresh = repository.named(roots)
            # One already served keeps what it has read.
            self.repositories = {name: by_root.get(found.root, found) for name, found in fresh.items()}
            for name, found in self.repositories.items(): found.name = name
            return dict(self.repositories)

    def repository(self, name):
        with self.lock: found = self.repositories.get(name)
        if found is None: found = self.refresh().get(name)
        if found is None: raise Refused(404, f"no repository is named {name}")
        return found

    def event_address(self, identifier):
        """Resolve an opaque journal event ID, even when repository display names collide."""
        for name, found in self.refresh().items():
            event = next((one for one in found.events() if one.get("id") == identifier), None)
            if event is None:
                continue
            address = f"/r/{quote(name, safe='')}/queue"
            if event.get("entry"):
                return address + "?" + urlencode({"entry": event["entry"]})
            if event.get("kind") == "gate.stuck":
                current = found.snapshot().get("round") or {}
                role = event.get("role")
                gate = (current.get("gates") or {}).get(role) or {}
                if current.get("round") and gate.get("began") and gate["began"] <= event.get("time", 0):
                    return address + "?" + urlencode({"gate": role, "round": current["round"]})
                return f"/r/{quote(name, safe='')}/activity"
            return address
        raise Refused(404, "no such queue event")

    def listing(self):
        return overview.listing(self.refresh())

    def answer(self, path, query):
        """The JSON a path below /api/ is answered with."""
        parts = [unquote(part) for part in path.split("/") if part]
        if parts == ["panels"]: return panels.listed()
        if parts == ["repositories"]: return self.listing()
        if len(parts) == 3 and parts[:2] == ["all", "panel"]:
            module = self.panel(parts[2])
            if not hasattr(module, "everywhere"): raise Refused(404, f"the {parts[2]} panel shows one repository at a time")
            return self.drawn(parts[2], lambda: module.everywhere(self.refresh(), query))
        if len(parts) == 4 and parts[0] == "r" and parts[2] == "panel":
            found = self.repository(parts[1])
            module = self.panel(parts[3])
            return self.drawn(parts[3], lambda: module.data(found, query))
        raise Refused(404, "no such address")

    @staticmethod
    def panel(name):
        try: return panels.load(name)
        except LookupError as error: raise Refused(404, str(error)) from None
        except Exception as error:  # noqa: BLE001
            raise Refused(500, f"the {name} panel did not load: {error}") from None

    @staticmethod
    def drawn(name, read):
        try: return read()
        except LookupError as error: raise Refused(404, str(error)) from None
        except Exception as error:  # noqa: BLE001
            raise Refused(500, f"the {name} panel has a fault: {error}") from None


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "queuekeeper"
    protocol_version = "HTTP/1.1"

    def log_message(self, *arguments):  # the server's own log would be one line a poll
        pass

    def send(self, status, body, kind, headers=()):
        self.send_response(status)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("Content-Security-Policy", POLICY), ("X-Content-Type-Options", "nosniff"),
                            ("Referrer-Policy", "no-referrer"), ("X-Queuekeeper-Commit", self.server.commit or "")):
            self.send_header(name, value)
        for name, value in headers: self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)

    def json(self, status, found):
        self.send(status, json.dumps(found).encode(), "application/json; charset=utf-8")

    def file(self, path):
        try: body = path.read_bytes()
        except OSError: raise Refused(404, "no such file") from None
        self.send(200, body, TYPES.get(path.suffix, "application/octet-stream"))

    def named_here(self):
        host = self.headers.get("Host") or ""
        # Without its port: an IPv6 address is in brackets, which hold colons of their own.
        host = host[:host.index("]") + 1] if host.startswith("[") and "]" in host else host.split(":")[0]
        return host in LOCAL or host.strip("[]") == self.server.bound or host.lower() == getattr(self.server, "public_host", None)

    def authorized(self):
        expected = getattr(self.server, "authorization", None)
        if expected is None: return True
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        return hmac.compare_digest(supplied, expected)

    def do_GET(self):
        url = urlsplit(self.path)
        try:
            if not self.named_here(): raise Refused(403, "this server answers only a request for this Mac by name")
            if not self.authorized():
                return self.send(401, b"Authentication required", "text/plain; charset=utf-8",
                                 (("WWW-Authenticate", 'Basic realm="Queuekeeper", charset="UTF-8"'),))
            path = url.path
            if path.startswith("/event/") and path.count("/") == 2:
                address = self.server.app.event_address(unquote(path.rsplit("/", 1)[1]))
                return self.send(303, b"", "text/plain; charset=utf-8", (("Location", address),))
            if path.startswith("/api/"):
                return self.json(200, self.server.app.answer(path[len("/api"):], dict(parse_qsl(url.query))))
            if path in ("/", "/r", "/all") or path.startswith(("/r/", "/all/")): return self.file(STATIC / "index.html")
            name = path.rsplit("/", 1)[1]
            if path == f"/static/{name}" and name in {found.name for found in STATIC.iterdir() if found.is_file()}:
                return self.file(STATIC / name)
            if path == f"/panels/{name}" and name.endswith(".js") and name[:-3] in panels.available():
                return self.file(panels.FOLDER / name)
            raise Refused(404, "no such address")
        except Refused as refused:
            self.json(refused.status, {"error": str(refused)})
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as error:  # noqa: BLE001
            with_suppressed(lambda: self.json(500, {"error": f"the server has a fault: {error}"}))

    do_HEAD = do_GET

    def refuse(self):
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = refuse


def with_suppressed(call):
    try: call()
    except Exception:  # noqa: BLE001
        pass


class Server(http.server.ThreadingHTTPServer):
    tls = None
    authorization = None
    public_host = None

    def finish_request(self, request, client_address):
        if self.tls is None:
            return super().finish_request(request, client_address)
        # The handshake takes place in the request's thread, with a bound on idle peers.
        request.settimeout(10)
        try:
            with self.tls.wrap_socket(request, server_side=True) as secured:
                super().finish_request(secured, client_address)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            pass

    def handle_error(self, request, client_address):
        # A browser drops a kept-alive connection while the handler waits for its next request, outside do_GET; that
        # is no fault of the server's, and socketserver would print its traceback.
        if isinstance(sys.exception(), ConnectionError): return
        super().handle_error(request, client_address)


def protected(cert, key, password_file, host):
    """Read credentials from an owner-only file, and require TLS for every authenticated request."""
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise ValueError("--host must name the HTTPS certificate's DNS host")
    info = password_file.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("--password-file must be a regular file readable only by its owner")
    password = password_file.read_bytes().rstrip(b"\r\n")
    if len(password) < 16 or b"\n" in password or b"\r" in password:
        raise ValueError("--password-file must contain one password of at least 16 bytes")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context, b"Basic " + base64.b64encode(b"queuekeeper:" + password), host.lower()


def make(given=(), port=PORT, bind=BIND, access=None):
    """A server of given repositories and the registry's, bound and not yet serving."""
    server = Server((bind, port), Handler)
    server.daemon_threads = True
    server.app, server.bound, server.commit = App(given), bind, None
    if access:
        server.tls, server.authorization, server.public_host = access
    return server


def dashboard_at(bind, port):
    """Whether a dashboard answers at bind:port: each of its answers names its commit, though the name may be empty."""
    host = {"": BIND, "0.0.0.0": BIND, "::": "::1"}.get(bind, bind)
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        connection.request("HEAD", "/api/panels")
        return connection.getresponse().getheader("X-Queuekeeper-Commit") is not None
    except (OSError, http.client.HTTPException): return False
    finally: connection.close()


def listeners(port):
    """The processes other than this one that listen on TCP port, as lsof finds them."""
    try: done = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True,
                               timeout=10)
    except (OSError, subprocess.SubprocessError): return []
    return sorted({int(word) for word in done.stdout.split() if word.isdigit()} - {os.getpid()})


def replaced(given, port, bind, address, wait=10):
    """A server bound at bind:port after the dashboard there was sent SIGTERM and let it go, or None with the reason
    printed when no single dashboard's process listens there or it would not go in time."""
    found = listeners(port)
    if len(found) != 1:
        print(f"queuekeeper: a dashboard serves {address}, but no single process of yours listens on port {port}",
              file=sys.stderr)
        return None
    pid = found[0]
    print(f"queuekeeper: stopping the dashboard already at {address} (PID {pid}); --no-replace keeps it", flush=True)
    try: os.kill(pid, signal.SIGTERM)
    except OSError as error:
        print(f"queuekeeper: cannot stop PID {pid}: {error}", file=sys.stderr)
        return None
    deadline = time.monotonic() + wait
    while True:
        try: return make(given, port, bind)
        except OSError as error:
            if error.errno != errno.EADDRINUSE or time.monotonic() > deadline:
                print(f"queuekeeper: cannot serve on {bind}:{port}: {error}", file=sys.stderr)
                return None
        time.sleep(0.1)


def warm(app):
    """Read what the first page will ask for, in the background as the server starts: each repository's journal and
    queue, the farm (whose reading then goes on in the background), and the Now tab for every repository. A server
    restarts itself after each landing that moves its checkout, so a page left open would otherwise wait on all of it
    at once, on a Mac the landing's own work may still keep busy. Whatever fails here is asked again by the page."""
    for path in ("/repositories", "/all/panel/queue"):
        try: app.answer(path, {})
        except Exception:  # noqa: BLE001 - the page's own request says what went wrong
            pass


def stopped(number, frame):
    raise KeyboardInterrupt


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk dashboard", description="Serve a read-only web page of every queue and "
                                     "Mac from this Mac, and open it in the default browser.", epilog="qk dashboard now prints what "
                                     "the Now tab shows as JSON, with no server; qk dashboard now -h explains it. The panes beside "
                                     "a chat run pane and codex-mcp. Write a repository's folder of one of those names as ./now.")
    parser.add_argument("repositories", nargs="*", type=Path, metavar="REPOSITORY", help="a repository to show, by a "
                        "path to a checkout of it, beside this project's and those whose queues have run while the "
                        "feature was on")
    parser.add_argument("--port", type=int, default=PORT, help=f"the port to serve on (default {PORT}; 0 for any free one)")
    parser.add_argument("--bind", default=BIND, metavar="ADDRESS", help=f"the address to serve on (default {BIND}, this "
                        "Mac alone); any other lets every machine that can reach it read the queue and its logs")
    parser.add_argument("--https", nargs=2, metavar=("CERT", "KEY"), type=Path,
                        help="use a trusted TLS certificate and private key for authenticated access")
    parser.add_argument("--password-file", type=Path, help="read the HTTPS password from an owner-only file")
    parser.add_argument("--host", help="DNS name on the HTTPS certificate")
    parser.add_argument("--no-open", action="store_true", help="serve the page without opening it in the browser")
    parser.add_argument("--no-replace", action="store_true", help="refuse a port another dashboard serves, rather "
                        "than stop that dashboard and serve in its place")
    args = parser.parse_args(argv)
    access = None
    if args.https or args.password_file or args.host:
        if not (args.https and args.password_file and args.host):
            parser.error("--https CERT KEY, --password-file and --host are required together")
        try:
            access = protected(*args.https, args.password_file, args.host)
        except (OSError, ValueError) as error:
            print(f"queuekeeper: cannot configure HTTPS: {error}", file=sys.stderr)
            return 2
    roots = []
    for folder in [Path(project or "."), *args.repositories]:
        folder = folder.resolve()
        root = Path(views.place(folder)["root"])
        if (root / ".git").is_dir(): roots.append(root)
        elif folder != Path(project or ".").resolve():
            print(f"queuekeeper: {folder} is no checkout of a repository", file=sys.stderr)
            return 2
    for root in roots: registry.add(root)
    try: server = make(roots, args.port, args.bind, access) if access else make(roots, args.port, args.bind)
    except OSError as error:
        taken = f"http://{'localhost' if args.bind == BIND else args.bind}:{args.port}/"
        ours = not access and error.errno == errno.EADDRINUSE and dashboard_at(args.bind, args.port)
        # A server restarting itself after a landing never stops one started since in its place.
        if ours and not args.no_replace and not os.environ.get(restartable.RESTARTED):
            server = replaced(roots, args.port, args.bind, taken)
            if server is None: return 2
        elif ours:
            print(f"queuekeeper: a dashboard already serves {taken}; without --no-replace, qk dashboard stops it and "
                  "serves in its place", file=sys.stderr)
            return 2
        else:
            print(f"queuekeeper: cannot serve on {args.bind}:{args.port}: {error}"
                  + ("; --port 0 serves on any free port" if error.errno == errno.EADDRINUSE else ""), file=sys.stderr)
            return 2
    address = (f"https://{args.host}:{server.server_address[1]}/" if access else
               f"http://{'localhost' if args.bind == BIND else args.bind}:{server.server_address[1]}/")
    print(f"queuekeeper: serving {len(server.app.repositories)} repositor{'y' if len(server.app.repositories) == 1 else 'ies'} "
          f"at {address}; Ctrl-C stops it", flush=True)
    if not access and args.bind not in (BIND, "localhost", "::1"):
        print(f"queuekeeper: {args.bind} is not this Mac alone: every machine that can reach it can read the queue "
              "and its logs", file=sys.stderr, flush=True)
    threading.Thread(target=warm, args=(server.app,), name="warm", daemon=True).start()
    checkout = restartable.code_checkout()
    if checkout:
        server.commit = restartable.head(checkout)
        restartable.register(checkout, f"the dashboard at {address}")

        def moved(old, new):
            print(f"queuekeeper: the toolkit at {checkout} moved from {old[:12]} to {new[:12]}", flush=True)
            server.server_close()
            restartable.restart()

        # The worker can advance HEAD as soon as the registration is visible.
        restartable.watch(checkout, moved, initial=server.commit)
    # A kill ends it as Ctrl-C does, so that it says it no longer runs (restartable.unregister).
    signal.signal(signal.SIGTERM, stopped)
    # A server that restarted itself has its page open already.
    if not args.no_open and not os.environ.get(restartable.RESTARTED): webbrowser.open(address)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        server.server_close()
        if checkout: restartable.unregister(checkout)
    return 0
