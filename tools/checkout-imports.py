"""User-site bootstrap installed by install-checkout.py, outside any Queuekeeper checkout.

Only a Queuekeeper import selects a checkout. Ordinary Python invocations pay no Git or disk cost,
and existing import paths (including a lane's PYTHONPATH) take precedence over this registration.
"""
import os
import sys
from importlib.machinery import PathFinder


class CheckoutImports:
    def __init__(self, checkout, link):
        self.checkout = checkout
        self.link = link
        self.lease = None
        self.selected = None

    def find_spec(self, fullname, path=None, target=None):
        if path is not None or not (fullname == "queuekeeper" or fullname.startswith("queuekeeper_")):
            return None
        # An actual package on an explicit path wins. A checkout directory named queuekeeper on
        # sys.path is only a namespace package, so it must not hide the registered regular package.
        existing = PathFinder.find_spec(fullname, path, target)
        if existing is not None and existing.loader is not None:
            return existing
        if self.selected is None:
            self.select()
        return PathFinder.find_spec(fullname, self.selected, target) or existing

    def select(self):
        import json
        from pathlib import Path

        checkout, link = Path(self.checkout), Path(self.link)
        named = os.environ.get("QUEUEKEEPER_ROOT")
        if named:
            root = Path(named).expanduser().resolve()
            self.lease = self.hold(root)
        elif (checkout / ".git/HEAD").read_text().strip() == "ref: refs/heads/main":
            root = self.current(checkout, link)
        else:
            root = checkout
        manifest_path = root / "queuekeeper-workspace.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
        self.selected = [str(root / "src/python"), *(str(root / item["source"]) for item in manifest.values())]

    def hold(self, root):
        """A ready file's shared lock holds a landed pin for the interpreter's lifetime."""
        import fcntl

        ready = root.parent.with_name(f"{root.parent.name}.ready")
        if not ready.is_file(): return None
        lease = ready.open("rb")
        try:
            fcntl.flock(lease, fcntl.LOCK_SH)
            if not os.path.samestat(os.fstat(lease.fileno()), ready.stat()):
                raise FileNotFoundError(ready)
            # Like copies.used, record the use at most once per day.
            import time
            if time.time() - os.fstat(lease.fileno()).st_mtime > 24 * 60 * 60:
                os.utime(ready, None)
        except OSError:
            lease.close()
            raise
        return lease

    def current(self, checkout, link):
        """Use the newest validated copy, advancing it through the existing copy selector when needed."""
        import subprocess

        for attempt in range(2):
            root = link.resolve()
            try:
                lease = self.hold(root)
                if lease is None or not (root / "src/python/queuekeeper/cli.py").is_file():
                    if lease is not None: lease.close()
                    raise FileNotFoundError(root)
            except OSError:
                continue  # current may have changed while an older copy was being removed
            if attempt == 0:
                # Run the selector from the validated copy, never from mutable checkout code. -S avoids
                # running this bootstrap recursively. The selector keeps the previous copy on failure.
                ref = checkout / ".git/refs/remotes/origin/main"
                try: commit = ref.read_text().strip()
                except OSError:
                    try:
                        commit = next(line.split()[0] for line in (checkout / ".git/packed-refs").read_text().splitlines()
                                      if line.endswith(" refs/remotes/origin/main"))
                    except (OSError, StopIteration): commit = None
                if commit and root.parent.name != commit and not (link.parent / f"{commit}.failed").exists():
                    script = ("import sys; sys.path.insert(0, sys.argv[1]); from queuekeeper import copies; "
                              "copies.newest(sys.argv[2])")
                    env = dict(os.environ, QUEUEKEEPER_PINS_DIR=str(link.parent.parent))
                    try:
                        subprocess.run([sys.executable, "-S", "-c", script, str(root / "src/python"), str(checkout)],
                                       env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
                    except (OSError, subprocess.SubprocessError): pass
                    if link.resolve() != root:
                        lease.close()
                        continue
            self.lease = lease
            return root
        raise ImportError(f"Queuekeeper has no validated landed copy at {link}; run {checkout}/tools/install-checkout.py again")


def install(checkout, link):
    sys.meta_path.insert(sys.meta_path.index(PathFinder), CheckoutImports(checkout, link))
