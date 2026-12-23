"""What the Apple plugin does around a lane's run and an admitted command's: the app registrations it keeps and
the VoiceOver state it puts back. The device windows a run waits in and the device pass it reads are the mobile
plugin's (queuekeeper_mobile.lane), which asks this one's platform about an iPhone or iPad (apple_platform). The
foreground a run holds is the Mac desktop plugin's (queuekeeper_mac_desktop.lane)."""
import contextlib

from queuekeeper import plugins
from queuekeeper_mobile import platforms
from . import app_builds, app_registrations, apple_platform, run_results, map_recorder, xctest_shards
from queuekeeper_mac_desktop import foreground, reservations
from .simulators import commands as simulator_commands, matrix, pool as simulator_pool
from .voiceover import state as voiceover_state
from .voiceover import tracking as cursor_tracking


@contextlib.contextmanager
def preserved_voiceover(owner, *, record, said, voiceover=None):
    """The Mac's VoiceOver state, kept for a run that holds its foreground (mac_desktop.foreground.GUARDS): read once
    the foreground is held, by voiceover when given, and put back before it is released. Always settled: the run's
    child driver may have died between a failed toggle and its own restoration, and nothing tells this process so.
    The foreground is released only once the original state has held (#137). The original is recorded in the entry
    as voiceOverOriginal, with the lease it was read under, for the run's own runner to restore over a session's
    unverified restoration (voiceover_state.recover_restoration; historical issue 416). A passive driver opts into
    voiceover.state.preserved(target=False) inside the lease itself."""
    with voiceover_state.preserved(owner, record=record, read_state=voiceover, said=said, settle=True) as original:
        current = record.entry(reservations.FOREGROUND)
        reserved, pid, start = reservations.identity(current)
        record.update(reservations.FOREGROUND, owner=owner, revision=current["revision"], voiceOverOriginal={
            "enabled": original, "reservedAt": reserved, "hostProcessIdentifier": pid, "hostProcessStart": start})
        yield


def recover_voiceover(entry, *, record, check, said):
    """Put back the VoiceOver state preserved_voiceover recorded for a run whose process is gone
    (foreground.RECOVERIES)."""
    evidence = cursor_tracking.restore(entry, record=record, check=check, said=said, recovery=True,
                                       field=cursor_tracking.CONFIGURED)
    try:
        evidence += cursor_tracking.restore(entry, record=record, check=check, said=said, recovery=True)
    except Exception as error:
        if evidence:
            raise cursor_tracking.RestorationFailed(f"{'; '.join(evidence)}; effective state unresolved: {error}") from error
        raise
    return evidence + voiceover_state.recover_abandoned(entry, record=record, check=check, said=said)


def abandoned_voiceover_problem(entry):
    return cursor_tracking.abandoned_problem(entry) or voiceover_state.abandoned_problem(entry)


ABANDONED_VOICEOVER = (abandoned_voiceover_problem, recover_voiceover)


def register():
    """Put the plugin's lane hooks and commands in the core."""
    platforms.register(apple_platform.PLATFORM)
    map_recorder.register()
    if preserved_voiceover not in foreground.GUARDS: foreground.GUARDS.append(preserved_voiceover)
    if cursor_tracking.preserved not in foreground.GUARDS: foreground.GUARDS.append(cursor_tracking.preserved)
    # Whatever the guard recorded is put back by itself for a run whose process is gone (vocaro/queuekeeper#496).
    if ABANDONED_VOICEOVER not in getattr(foreground, "RECOVERIES", [ABANDONED_VOICEOVER]):
        foreground.RECOVERIES.append(ABANDONED_VOICEOVER)
    for hooks, hook in ((plugins.AROUND_RUN, app_registrations.around_run), (plugins.REPORT_RESULTS, run_results.report),
                        (plugins.KEPT_COUNTS, run_results.counts),
                        (plugins.LOG_TOTALS, run_results.LOG_TOTAL),
                        (plugins.TEST_ALLOWANCE, matrix.default_test_allowance),
                        (plugins.LANE_TEST_ALLOWANCE, matrix.lane_test_allowance)):
        if hook not in hooks: hooks.append(hook)
    kept_here = getattr(plugins, "COMMAND_KEPT_HERE", None)
    # An older core recognizes a simulator in a command's words itself.
    if kept_here is not None and simulator_commands.kept_here not in kept_here:
        kept_here.append(simulator_commands.kept_here)
    # Each runs tests itself, so one started outside an admission is admitted first (cli.bare_runner).
    plugins.RUNNERS.update({("simulator-tests",), ("xctest",)})
    plugins.COMMANDS.update({
        "cursor-tracking": ("journal and restore effective or configured macOS VoiceOver cursor tracking", cursor_tracking.main),
        "simulator-tests": ("build a scheme's tests once and run them on several members of the project's simulator "
                            "pool side by side: qk simulator-tests --scheme S --runtime R --device T --device T; "
                            "-h for the rest", matrix.main),
        "simulator-pool": ("list, take, release, prune, reap or check members of the project's simulator pool under "
                           "device-record reservations: qk simulator-pool list|take|release|prune|reap|check; "
                           "-h for the rest", simulator_pool.main),
        "results": ("keep a test run's per-test outcomes and seconds, or read a test's history from retained "
                    "Xcode results: qk results keep|history; -h for the rest", run_results.main),
        "xctest": ("build a Swift package's tests once and run its XCTest classes in xctest processes of their own, "
                   "side by side, each reporting its skips: qk xctest [-j JOBS] [--filter REGEX]; "
                   "qk xctest -h for the rest", lambda arguments, project: xctest_shards.main(arguments)),
    })
    plugins.PARSED_COMMANDS.update({
        "app": ("run the last good build of the project's app: qk app run opens the newest kept Mac build, and "
                "qk app run --iphone or --ipad installs and launches the device build on that paired device, "
                "building origin/main first when the kept build is older; qk app keep builds and keeps one, as "
                "the merge queue does after each gated landing; qk app status lists them; qk app build builds "
                "this checkout as a probe build, which qk app run --app PATH (or --here) runs",
                app_builds.add_arguments, app_builds.execute, True),
    })
    if keep_app not in plugins.AFTER_LANDING: plugins.AFTER_LANDING.append(keep_app)


def keep_app(checkout, config, head, log, environment):
    """Keep the project's app at head once a gated batch has landed, when its configuration asks for one
    (app_builds.py): the build is started and left to run. Returns whether one was started."""
    if not app_builds.after_landing(config): return None
    return app_builds.spawn_keep(checkout, head, log, env=environment)
