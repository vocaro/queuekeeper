# Isolation qualification evidence

This matrix tracks [#569](https://github.com/vocaro/queuekeeper/issues/569) and the
acceptance criteria in [#556](https://github.com/vocaro/queuekeeper/issues/556).
Use the [operator runbook](user_guide.md#qualifying-isolated-gates-on-dedicated-macs)
for independent real measurements. The following evidence is from synthetic fixtures
on landed Queuekeeper revisions. No live provider qualification is claimed.

| Capability | Synthetic evidence (landed revision) | Real qualification status |
| --- | --- | --- |
| Protected requirements, registration, planner, physical admission and durable ownership | `core.test_isolation`, `core.test_farm_environments`, `core.test_environment_placement`, `core.test_environment_attempts` | Provider-independent; real capacity and admission comparison pending |
| Inspection, probe and recovery | `core.test_environment_doctor` (#568, `dff132bfa0a1`, 5,155 gate passes) | Actual provider probes and interrupted recovery pending |
| Manual Tart discovery and verified optional archive | `mac_desktop.test_tart_host` (#561, `97678985f323`, 5,118 gate passes and one unrelated skip) | Actual Tart executable, archive and signing assessment pending |
| Packaged CLI runner and prepared candidate | `mac_desktop.test_tart_runner`, `mac_desktop.test_tart_baseline` (#584) | Strict and explicit fresh-provisioning paths, offline restore and preparation history, scoped diagnostics and disposable clone qualification use private fixtures; guest-wide account, data-protection key, privacy and all-console observations unavailable through the documented standard-login APIs. See [native CLI observation limits](developer_guide.md#native-cli-observation-limits). |
| Stopped template and restore setup | `mac_desktop.test_tart_baseline` (#562, `2447d9427494`, 5,179 gate passes) | Earlier compatible macOS and macOS 27 first-boot capability pending; attended passwords |
| Local clean-user deployment | `mac_desktop.test_clean_user_deployment` and `mac_desktop.test_clean_users` (#585; staged package, simulated signer/service manager, guarded drain, interrupted installation/removal and replacement) | Signing, runtime provenance, launchd approval, real service startup and native retirement still require the disposable pilot |
| Fresh account, isolation and retirement | `mac_desktop.test_clean_users` (#565, `5df95d9af259`, 5,190 gate passes) | Needs separately signed/deployed approved service and disposable unmanaged Mac; remote delivery and spares unavailable |
| CLI VM, local/remote delivery, evidence and disposal | `core.test_isolated_execution`, `mac_desktop.test_tart_attempt` (#564, `ace205e4bc81`, 5,210 gate passes and one unrelated skip) | Needs approved Tart and pinned prepared baseline runner; disconnected networking only |
| Queue selection, whole-lane retry, receipts and reuse prevention | `integration.test_merge_queue_isolation` (#566, `52e90c2e26bc`, 5,201 gate passes) | Real mixed gate, interruption and bisection pending |
| Guest login, Books and pre-consent privacy picker | `mac_desktop.test_tart_attempt` (#567, `f4b44b76db76`, 5,235 gate passes) | Needs pinned console runner, separate baselines and dedicated physical comparison; hardware audio, timing and devices remain native |
| Scoped desktop readiness and independent fresh-provisioning desktop qualification | `mac_desktop.test_tart_runner`, `mac_desktop.test_tart_baseline` (#586) | Independent scoped console and permission preflights; native capture and protected service are separately covered below. Actual speech, Books and picker consent remain unqualified. |
| Protected desktop broker and native authorized UI guard | `mac_desktop.test_desktop_service`, `mac_desktop.test_desktop_install`, `mac_desktop.test_desktop_native` (#586) | Synthetic authenticated parent/guest commands, interruption, restoration and offline delivery; compiled native Automation, Accessibility, continuous ScreenCaptureKit freshness latching, Focus and display assertion code. Actual service deployment, supported Focus layout, capture/frame behavior and comparison remain pending. |
| Protected command-capable picker and scratch staging | `mac_desktop.test_tart_picker`, `mac_desktop.test_desktop_native`, `mac_desktop.test_desktop_install`, `mac_desktop.test_desktop_service` (#586) | Compiled app, exclusive synthetic scratch and identity-fenced removal, private challenged driver and protected bundle delivery. Actual remote-panel interaction, untouched Documents consent, grant-free notification guard and physical comparison pending. The native guard refuses before app launch. |
| Books and VoiceOver observations | `mac_desktop.test_desktop_native`, `mac_desktop.test_desktop_service` (#586) | Compiled scoped account menu and published VoiceOver property reader, changed-phrase and cursor checks with synthetic observations. Complete signed-out unsynced empty library, attribution to the book and real reading are unresolved. Native reservation refuses before import. |
| Offline desktop starting-condition evidence | `mac_desktop.test_desktop_first_use`, `mac_desktop.test_desktop_service` (#586) | Two independently fingerprinted attended histories per app can both verify without establishing prior app use. Root-owned account/home continuity checkpoint and broker lease history distinguish replacement and broker reuse, with challenge-bound status and explicit unknown application facts. Fresh account creation, controlled first launch and app-specific measurements remain separately approved experiments. Neither profile is enabled. |
| Farm and historical view | #570 (`889af74f6986`, 5,161 gate passes), #571 (`d0d5ba44395f`, 5,223 gate passes) | Synthetic screenshot and scope checks completed; live Farm, Now, Codex, Claude, watch and post-disposal history comparison pending |

## Integrated synthetic checks

The #569 focused run passed 162 tests, zero skipped or unmeasured. It includes the
native-only path, mixed worker routing with separate host receipts, the command-line
boundary for both provider kinds with fresh attempt identities, all four local/remote
registration combinations, planner/doctor agreement, explicit interrupted export
recovery, provider-specific faults, and parsing the published configuration examples
against the isolation schema. This run used fake providers and private test directories.

## Real measurement record

No row below has been measured. The tool version, OS and guest/toolchain builds,
one-time restore/setup time, baseline fingerprint verification (full disk reads before and after clone), Tart copy-on-write clone creation, startup, work and disposal time, logical image size, physical baseline/peak/post-disposal disk growth and conservative admission budget and result are all pending unless recorded in a
subsequent approved pilot. Tart 2.43.0 is the pinned optional archive version,
not a measured installation. Synthetic fixture versions and identity values are
artificial and cannot establish platform compatibility.

| Combination | Status | Required operator input |
| --- | --- | --- |
| Eligible local or remote Mac, external Tart, prepared stopped CLI baseline | Pending | Approved disposable Apple Silicon Mac, compatible Tart and template, pinned runner, resource budget and window |
| Same CLI contract on sender and receiver | Pending | Second approved disposable Mac, existing trusted SSH relationship, same toolkit revision and matching contract |
| Direct archive installation | Pending | Separate approval to download and activate the pinned archive on disposable equipment |
| Earlier compatible macOS / macOS 27 assisted restore | Pending, capability dependent | Approved restore image provenance and attended setup on compatible hardware |
| Local clean-user | Pending | Approved unmanaged disposable installation and signed service deployment, UID range and retirement policy |
| Guest desktop / Books / pre-consent picker | Pending | Pinned console runner, dedicated physical test session, separate approved templates and synthetic fixtures |
| Outbound VM networking, remote clean-user and spare pools | Unavailable | Separate implementation and qualification |

For each attempted combination publish a comparison ID, date, toolkit revision,
provider and runner versions, actual macOS/Xcode builds and architecture, test counts
and disposition, setup/verification/clone/startup/work/disposal times, disk measurements, and whether
all owned resources were independently confirmed absent. Record skipped combinations
and the reason. Include operator-observed limitations and whether parent state outside
the approved changes was preserved. Keep raw captures, credentials, actual host names,
account names, hardware identifiers, private paths and personal artifacts off the public
record. Keep the original journal on the approved physical parent for recovery.

The integration and opt-in behavior are covered by synthetic tests. Closing #569 and
#556 requires actual operator-approved qualification of the supported combinations and
publication of the measured results. The presence of a Mac in a farm does not establish
permission to alter it.

For the CLI VM pilot, record both the explicit strict or fresh-provisioning choice
and its matching host profile. Use the project-specific placement and concurrency
settings if the project declares them. A remote-only, one-VM project is one
optional test case, whereas a single-Mac project and a project without an extra
cap exercise the neutral defaults. Measure independently runnable test/batch
lanes separately, and record the explicit suite-sharing boundary when several
tests intentionally execute together in one lane. A retry must have a different
guest identity and confirmed original disposal. Do not restore or install
software per attempt.
