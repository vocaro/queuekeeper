"""What the dashboards show, as data: the web dashboard, the Claude pane and the Codex pane each draw it.

A library and no feature: it has no switch and no command, and each of the three requires it. It knows none of them.
`now` words the sections, `queue` and `overview` answer for a repository or for all, `flow` gives the flow map,
`farm` the Macs' line, `sources` the readings, `registry` and `repository` the repositories shown, and `panes` the
sections as a pane beside a conversation shows them.
"""
from queuekeeper import plugins


def register():
    from . import registry
    plugins.AFTER_EVENT.append(registry.note)
