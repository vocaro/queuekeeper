"""Queuekeeper's Apple plugin: simulator pools, device reservations and the iOS test runners. It builds on the
Mac desktop plugin, which guards an unattended Mac's session. It imports the core; the core never imports it."""
# The plugins this one builds on, which load first (queuekeeper.plugins.load).
REQUIRES = ("queuekeeper_mac_desktop", "queuekeeper_mobile")


def register():
    """Add the plugin to the core (queuekeeper.plugins.load)."""
    from . import agents, command_options, disk, doctor, flakes, host_hooks, lane, lane_tests, missing_toolchain, settings, shims, stale_toolchain, stall_sample, system_crash, xcode_files
    from queuekeeper import plugins
    if shims.environment not in plugins.COMMAND_WRAPPERS:
        plugins.COMMAND_WRAPPERS.append(shims.environment)
    if stall_sample.commands not in plugins.STALL_EVIDENCE:
        plugins.STALL_EVIDENCE.append(stall_sample.commands)
    if stale_toolchain.host_fault not in plugins.HOST_FAULTS:
        plugins.HOST_FAULTS.append(stale_toolchain.host_fault)
    if missing_toolchain.host_fault not in plugins.HOST_FAULTS:
        plugins.HOST_FAULTS.append(missing_toolchain.host_fault)
    if system_crash.crash not in plugins.SYSTEM_CRASHES:
        plugins.SYSTEM_CRASHES.append(system_crash.crash)
    host_hooks.register(plugins)
    xcode_files.register(plugins)
    settings.register()
    command_options.register()
    agents.register(plugins)
    disk.register()
    doctor.register()
    lane.register()
    if lane_tests.READER not in plugins.TEST_READERS: plugins.TEST_READERS.append(lane_tests.READER)
    flakes.register()
    # By hand, since a diagnosis may have imported the adapter before the plugin was switched on.
    from . import apple_platform
    from queuekeeper_mobile import platforms
    platforms.register(apple_platform.PLATFORM)
