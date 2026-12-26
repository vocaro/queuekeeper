"""The Now tab, whose address is still `queue`: the queues as every dashboard shows them (queuekeeper_sections.queue),
with a line from each of this dashboard's panels."""
from queuekeeper_sections import queue
from queuekeeper_sections.queue import summary  # noqa: F401 -- Home's line

TITLE, ORDER = "Now", 10


def lines(repository, source):
    from . import load
    return load("home").lines(repository, source)


def data(repository, query, source=None):
    return queue.data(repository, query, source, lines)


def everywhere(repositories, query, source=None):
    return queue.everywhere(repositories, query, source, lines)
