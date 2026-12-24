"""The Android plugin's commands and its platform: `qk emulator-tests` and `qk emulator-pool`, and the Android
phones and tablets the shared device record holds (queuekeeper_mobile; android_platform)."""
from queuekeeper import command_list, plugins
from queuekeeper_mobile import platforms
from . import adb, android_platform, coverage, emulator_tests, gradle_tests
from .emulators import pool as emulator_pool


def prepare(root, config):
    """Before an admitted lane or command of a project that uses Android starts: this Mac's adb server, started from
    queuekeeper's own process, so that the lane's command, which ends with its supervision, does not own it."""
    if config and (config.get("android") or config.get("emulatorPool")): adb.start_server()


def register():
    platforms.register(android_platform.PLATFORM)
    coverage.register()
    if prepare not in plugins.PREPARE_LANE: plugins.PREPARE_LANE.append(prepare)
    if emulator_tests.report not in plugins.REPORT_RESULTS: plugins.REPORT_RESULTS.append(emulator_tests.report)
    # It runs tests itself, so one started outside an admission is admitted first (cli.bare_runner).
    plugins.RUNNERS.update({("emulator-tests",), ("gradle-tests",)})
    plugins.COMMAND_HEADINGS.update({"gradle-tests": command_list.TEST,
                                      "emulator-tests": command_list.TEST,
                                      "emulator-pool": command_list.MACS})
    plugins.COMMANDS.update({
        "gradle-tests": ("run a Gradle JVM Test task", gradle_tests.main),
        "emulator-tests": ("run an Android app's tests on several emulators at once", emulator_tests.main),
        "emulator-pool": ("list, take, release and prune the project's emulators", emulator_pool.main),
    })
