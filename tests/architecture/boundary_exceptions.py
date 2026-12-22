"""The cross-component edges test_queuekeeper_imports.py lets stand (doc/developer_guide.md, "Dependency directions").

An entry names a rule, a source module and what it depends on, never a line, so an unrelated edit leaves it standing.
ALLOWED edges are how the design works and stay. TEMPORARY edges predate the check: each names what removes it, and
goes in the change that does. An entry whose edge is gone fails the check, so delete it. Add no TEMPORARY entry for new
code; use the supported alternative the failure names.
"""
from test_support.boundaries import CLI, LOADER, PRIVATE, Listed

ALLOWED = (
    Listed(CLI, "queuekeeper.isolated_execution", "queuekeeper.cli",
           "guest_main is the process entry inside a provider-owned identity: it runs the lane through cli.main"),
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

TEMPORARY = (
    # Command dispatch reached from below it.
    Listed(CLI, "queuekeeper.lane_timing", "queuekeeper.cli",
           "takes cli.project_name", "#624"),
    Listed(CLI, "queuekeeper.merge_queue", "queuekeeper.cli",
           "cli_project takes cli.project_name", "#624"),
    Listed(CLI, "queuekeeper.remote", "queuekeeper.cli",
           "wait_isolated takes cli.stoppable_sleep", "#624"),
    Listed(CLI, "queuekeeper.trends", "queuekeeper.cli",
           "takes cli.project_name", "#624"),
    Listed(CLI, "queuekeeper.plugins", "queuekeeper.cli",
           "Window.window_closed takes cli.this_mac", "#624"),
    Listed(CLI, "queuekeeper_mac_desktop.lane", "queuekeeper.cli",
           "takes cli.this_mac", "#624"),
    Listed(CLI, "queuekeeper.views", "queuekeeper.cli",
           "doctor_errors takes cli.load_plugins", "#624"),

    # Trusted providers loaded before any project plugin.
    Listed(LOADER, "queuekeeper.isolated_execution", "module spec in provider_for",
           "loads the clean-user provider by file", "#611"),
    Listed(LOADER, "queuekeeper.isolated_execution", "import_module in provider_for",
           "imports the Tart provider by a computed name", "#611"),

    # The device record's persistence, used by its clients.
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations._owned",
           "the ownership check", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._change",
           "extends the locked change", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._checked_elsewhere",
           "overrides a Record hook", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._exclusive",
           "takes the record's lock", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._named",
           "overrides a Record hook", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._placed",
           "overrides a Record hook", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_mobile.devices", "queuekeeper_mac_desktop.reservations.Record._replace",
           "writes the record", "#622 (on #621's operations)"),
    Listed(PRIVATE, "queuekeeper_apple.devices", "queuekeeper_mac_desktop.reservations._owned",
           "the ownership check, through mobile's re-export", "#622"),
    Listed(PRIVATE, "queuekeeper_apple.devices", "?._change",
           "a record's locked change", "#622"),
    Listed(PRIVATE, "queuekeeper_android.emulators.pool", "?._exclusive",
           "takes the record's lock", "#622"),
    Listed(PRIVATE, "queuekeeper_apple.simulators.pool", "queuekeeper_mobile.holds.Holds._release_by",
           "when a hold lapses", "#622 (a public name on mobile's Holds)"),
    Listed(PRIVATE, "queuekeeper_android.emulators.pool", "queuekeeper_mobile.holds.Holds._release_by",
           "when a hold lapses", "#622 (a public name on mobile's Holds)"),
)
