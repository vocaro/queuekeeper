"""A read-only web page of the queue, served by this Mac: `qk serve`.

Home says in a glance what the queue is doing and whether it needs its owner; the other tabs hold the detail.
Each tab is a panel, a module of its own in `panels` with a script of its own beside it, found by its name: adding
one changes no other file, and one that fails shows its fault in its own tab (panels). The server (server) only
reads: the queue's snapshot and journal, its logs, and the Macs' admissions, all through queuekeeper.views. It
changes nothing in a queue, takes no request but GET and HEAD, and answers only a request whose Host names this Mac.
It serves 127.0.0.1 unless --bind names another address; --https adds a password to every read.
"""
from queuekeeper import plugins

HELP = "serve a read-only web page of the queue on this Mac"


def register():
    from . import command, registry, server
    plugins.COMMANDS["serve"] = (HELP, server.main)
    plugins.COMMANDS["dashboard"] = (command.HELP, command.main)
    plugins.AFTER_EVENT.append(registry.note)
