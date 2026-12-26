"""The Home tab: what the queue is doing in one line, three numbers for the day with the trend behind each
(queuekeeper_sections.overview), and a line from each other panel that has one to give."""
from queuekeeper_sections import overview

from . import available, load

TITLE, ORDER = "Home", 0
HIDDEN = True
NAME = __name__.rsplit(".", 1)[1]


def lines(repository, source):
    """A line from each other panel that has one, read from source (queuekeeper_sections.sources)."""
    def asked(name):
        module = load(name)
        return module.summary(repository, source) if hasattr(module, "summary") else None
    def order(name):
        try: return load(name).ORDER
        except Exception: return 1000  # noqa: BLE001 -- asked says the fault
    return overview.ordered([(name, order(name), lambda name=name: asked(name)) for name in available() if name != NAME])


def data(repository, query, usual=None, source=None):
    return overview.data(repository, query, usual, source, lines)
