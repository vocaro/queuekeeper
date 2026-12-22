"""The cross-component edges test_queuekeeper_imports.py lets stand (doc/developer_guide.md, "Dependency directions").

An entry names a rule, a source module and what it depends on, never a line, so an unrelated edit leaves it standing.
ALLOWED edges are how the design works and stay. TEMPORARY edges predate the check: each names what removes it, and
goes in the change that does. An entry whose edge is gone fails the check, so delete it. Add no TEMPORARY entry for new
code; use the supported alternative the failure names.
"""
from test_support.boundaries import CLI, LOADER, PRIVATE, Listed

USES = ()

ALLOWED = (
    Listed(CLI, "queuekeeper.isolated_execution", "queuekeeper.cli",
           "guest_main is the process entry inside a provider-owned identity: it runs the lane through cli.main"),
    Listed(LOADER, "queuekeeper.providers", "module spec in _load",
           "the trusted loader, before any project plugin: the toolkit's own clean-user adapter, from its file"),
    Listed(LOADER, "queuekeeper.providers", "import_module in _load",
           "the same loader: the toolkit's own Tart adapter, once the import path is shown to give that file"),
    Listed(LOADER, "queuekeeper.plugins", "import_module in load",
           "the registration path: loads the plugins a project's settings name"),
    Listed(LOADER, "queuekeeper.forwarding", "import_module in forward",
           "a moved module's forwarder imports the module it stands for"),
    Listed(LOADER, "queuekeeper.forwarding", "runpy in forward",
           "`python3 -m OLD` runs the module OLD moved to"),
    Listed(LOADER, "queuekeeper.visibility", "entry_points in available",
           "finds the installed visibility features"),
    Listed(LOADER, "queuekeeper_dashboard.panels", "import_module in load",
           "loads the dashboard's own panels by name"),
    Listed(LOADER, "queuekeeper_notify.channels", "import_module in state",
           "loads the notifier's own channels by name"),
    Listed(LOADER, "queuekeeper_apple.simulators.voiceover_capture", "import_module in runner",
           "the optional AXVerify runner, named by a constant and refused unless its API version matches"),
    Listed(LOADER, "queuekeeper_mobile.platforms", "entry_points in available",
           "finds the installed platform adapters"),
    Listed(LOADER, "queuekeeper_mobile.platforms", "import_module in discover",
           "imports the adapters the platform plugins declare"),
)

TEMPORARY = ()
