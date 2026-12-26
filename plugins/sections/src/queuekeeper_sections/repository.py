"""One repository as the panels read it: its queue's snapshot and journal, each read at most once a moment."""
from pathlib import Path
import threading
import time

from queuekeeper import views

FRESH = 1.0  # seconds a snapshot serves every panel that asks, however many tabs poll
RECENT = 20


class Repository:
    def __init__(self, name, root):
        self.name, self.root = name, Path(root)
        self.lock = threading.Lock()
        self.found = None  # the queue's folder, once the place view has found it
        self.read_at, self.state, self.journal_mark, self.journal = 0.0, None, None, []

    @property
    def directory(self):
        if self.found is None:
            found = views.place(self.root)
            if found["error"]: return Path(found["queue"])
            self.found = Path(found["queue"])
        return self.found

    @property
    def logs(self):
        return self.directory / "logs"

    def snapshot(self):
        with self.lock:
            if self.state is None or time.monotonic() - self.read_at > FRESH:
                self.state, self.read_at = views.snapshot(self.root, RECENT), time.monotonic()
            return self.state

    def events(self):
        """The journal's events, oldest first, read again only when its file has changed."""
        with self.lock:
            found = views.journal(None, known=self.journal_mark, directory=self.directory)
            if found["mark"] is None: return self.journal
            if found["events"] is not None: self.journal_mark, self.journal = found["mark"], found["events"]
            return self.journal


def named(roots):
    """A Repository for each of roots under a name of its own: its folder's, with a number after it for each
    later one of the same name."""
    found = {}
    for root in roots:
        name, number = Path(root).name, 2
        while name in found: name, number = f"{Path(root).name}-{number}", number + 1
        found[name] = Repository(name, root)
    return found


def each(repositories, read):
    """[(name, what read(repository) gives, None)] for each of repositories, in order, or (name, None, why) for one
    that raises, so that one repository that cannot be read leaves the others shown."""
    found = []
    for name, repository in repositories.items():
        try: found.append((name, read(repository), None))
        except Exception as error:  # noqa: BLE001
            found.append((name, None, str(error) or type(error).__name__))
    return found
