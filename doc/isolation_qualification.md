# Isolation qualification evidence

This matrix tracks [#569](https://github.com/vocaro/queuekeeper/issues/569) and the
acceptance criteria in [#556](https://github.com/vocaro/queuekeeper/issues/556).
Use the [operator runbook](isolation_operator_guide.md#qualifying-isolated-gates-on-dedicated-macs)
for independent real measurements. The table tracks synthetic fixtures on landed Queuekeeper revisions and the
measured remote CLI comparison recorded below.

| Capability | Synthetic evidence (landed revision) | Real qualification status |
| --- | --- | --- |
| Protected requirements, registration, planner, physical admission and durable ownership | `core.test_isolation`, `core.test_farm_environments`, `core.test_environment_placement`, `core.test_environment_attempts` | Provider-independent. A real VM used the two slots and the one VM place that admission showed; [below](#runs-sent-from-another-mac) |
| Inspection, probe and recovery | `core.test_environment_doctor` (#568, `dff132bfa0a1`, 5,155 gate passes) | Remote Tart CLI probe and disposal measured below; an interrupted run and its recovery [measured below](#repeat-of-the-command-line-comparison) |
| Manual Tart discovery and verified optional archive | `mac_desktop.test_tart_host` (#561, `97678985f323`, 5,118 gate passes and one unrelated skip) | Pinned upstream archive and externally installed Tart executable verified; a Tart that Queuekeeper installs was not measured |
| Packaged CLI runner and prepared candidate | `mac_desktop.test_tart_runner`, `mac_desktop.test_tart_baseline` (#584) | Strict and explicit fresh-provisioning paths, offline restore and preparation history, scoped diagnostics and disposable clone qualification use private fixtures; guest-wide account, data-protection key, privacy and all-console observations unavailable through the documented standard-login APIs. See [native CLI observation limits](developer_guide.md#native-cli-observation-limits). |
| Stopped template and restore setup | `mac_desktop.test_tart_baseline` (#562, `2447d9427494`, 5,179 gate passes) | macOS 27 supervised native first boot measured; an earlier compatible macOS and a new setup-password rotation were not |
| CLI VM, local/remote delivery, evidence and disposal | `core.test_isolated_execution`, `mac_desktop.test_tart_attempt` (#564, `ace205e4bc81`, 5,210 gate passes and one unrelated skip) | Remote and local runs measured with the pinned runner, below; other contracts not measured |
| Queue selection, whole-lane retry, receipts and reuse prevention | `integration.test_merge_queue_isolation` (#566, `52e90c2e26bc`, 5,201 gate passes) | A queue gate that mixes a native and a real VM lane, with its retry and bisection, [measured below](#a-merge-queue-gate-that-mixes-native-and-vm-lanes) |
| Guest login, Books and pre-consent privacy picker | `mac_desktop.test_tart_attempt` (#567, `f4b44b76db76`, 5,235 gate passes) | Needs pinned console runner, separate baselines and dedicated physical comparison; hardware audio, timing and devices remain native |
| Scoped desktop readiness and independent fresh-provisioning desktop qualification | `mac_desktop.test_tart_runner`, `mac_desktop.test_tart_baseline` (#586) | Independent scoped console and permission preflights; native capture and protected service are separately covered below. Speech and picker consent are not supported. Books was only opened in the background, [recorded below](#desktop-tests-in-a-disposable-vm). |
| Protected desktop broker and native authorized UI guard | `mac_desktop.test_desktop_service`, `mac_desktop.test_desktop_install`, `mac_desktop.test_desktop_native` (#586) | Synthetic authenticated parent/guest commands, interruption, restoration and offline delivery; compiled native Automation, Accessibility, continuous ScreenCaptureKit freshness latching, Focus and display assertion code. Actual service deployment, supported Focus layout, capture/frame behavior and comparison remain pending. |
| Protected command-capable picker and scratch staging | `mac_desktop.test_tart_picker`, `mac_desktop.test_desktop_native`, `mac_desktop.test_desktop_install`, `mac_desktop.test_desktop_service` (#586) | Compiled app, exclusive synthetic scratch and identity-fenced removal, private challenged driver and protected bundle delivery. Actual remote-panel interaction, untouched Documents consent, grant-free notification guard and physical comparison pending. The native guard refuses before app launch. |
| Books and VoiceOver observations | `mac_desktop.test_desktop_native`, `mac_desktop.test_desktop_service` (#586) | Compiled scoped account menu and published VoiceOver property reader, changed-phrase and cursor checks with synthetic observations. Complete signed-out unsynced empty library, attribution to the book and real reading are unresolved. Native reservation refuses before import. |
| Automated desktop first boot and attended staging | `mac_desktop.test_tart_first_boot`, `mac_desktop.test_tart_baseline` (#586) | Explicit GUI recipe, protected service material checks, guest-only password prompt, administrator rotation and bounded attended desktop diagnostic window covered by synthetic boundaries. Actual GUI setup, service startup and independent app observations require the separate live pilot. |
| Offline desktop starting-condition evidence | `mac_desktop.test_desktop_first_use`, `mac_desktop.test_desktop_service` (#586) | Two independently fingerprinted attended histories per app can both verify without establishing prior app use. Root-owned account/home continuity checkpoint and broker lease history distinguish replacement and broker reuse, with challenge-bound status and explicit unknown application facts. Fresh account creation, controlled first launch and app-specific measurements remain separately approved experiments. Neither profile is enabled. |
| Farm and historical view | #570 (`889af74f6986`, 5,161 gate passes), #571 (`d0d5ba44395f`, 5,223 gate passes) | Synthetic screenshot and scope checks completed; Farm, Flow, Now, Activity and the panes' reading [measured below](#a-merge-queue-gate-that-mixes-native-and-vm-lanes) with real VMs. The panes' drawing of it, `qk watch` and a quarantined VM were seen only in synthetic runs. |

## Integrated synthetic checks

The #569 focused run passed 162 tests, zero skipped or unmeasured. It includes the
native-only path, mixed worker routing with separate host receipts, the command-line
boundary with fresh attempt identities (for VMs, and for the clean-user kind since removed), all four local/remote
registration combinations, planner/doctor agreement, explicit interrupted export
recovery, provider-specific faults, and parsing the published configuration examples
against the isolation schema. This run used fake providers and private test directories.
The later explicit System-keychain policy passed 164 focused tests and a
58-test recheck, then 5,379 queue gate tests with one skip at `d6f9e0689b16`.
The guest startup and remote receipt fixes passed 141 focused tests and
2,404 selected gate tests (211 classes) at `617de7cb884a`, with zero
failures or unmeasured tests in either queue gate.

## Real measurement record

The comparisons below measure one supported command-line contract and one desktop contract.
Strict verification, an earlier macOS, a Tart that Queuekeeper installed, two VMs at once and
removing a profile were not measured on real equipment. Newly instrumented Tart attempts record host-monotonic phase durations,
including each baseline verification, clone, boot/control readiness, guest verification,
workload transport, collection and disposal, plus boundary disk observations. The
[user guide](user_guide.md#running-a-command-line-lane-in-a-disposable-vm) describes
how to compare the receipts. Boundary samples can miss transient peaks and APFS file
allocation includes shared blocks. Exact exclusive clone growth, network-only time and
peak memory were not measured.

| Combination | Status | Required operator input |
| --- | --- | --- |
| Eligible local or remote Mac, external Tart, prepared stopped CLI baseline | Both measured below | None for the same combination |
| Same CLI contract on sender and receiver | Measured for a remote-only fresh-provisioning policy | Additional contracts and placement combinations need separately approved pilots |
| Direct archive installation | Verified external installation; managed activation not measured | Separate approved managed activation on disposable equipment |
| Earlier compatible macOS / macOS 27 assisted restore | macOS 27 assisted setup measured; earlier compatible macOS not measured | Approved restore image provenance and attended setup on earlier compatible hardware |
| Guest desktop, ordinary app (`ui`) | Measured for TextEdit, [recorded below](#desktop-tests-in-a-disposable-vm) | None for the same combination; the comparison with a physical Mac was not made |
| Guest desktop, special `books` and `picker` modes | Unsupported: both refuse every run | No supported way to read Books' whole library and sync settings, or macOS's undecided Documents consent |
| Networking in a VM | Not offered | None. [Isolated lanes have no network](user_guide.md#isolated-lanes-have-no-network) |

### Approved disconnected remote CLI comparison

On 2026-12-21 UTC, an approved Apple Silicon receiver (arm64, macOS 27.2,
build 26B123, host Python 3.15.3) qualified a managed CLI baseline on
macOS 27.3 (26C62) with Tart 2.43.0, Xcode 27.2 (27B52), approved guest
Python 3.14 or newer, and the then-packaged qk-cli-5 runner. The pinned upstream
Tart archive and its signature were verified; the executable was discovered as an
external installation. The local IPSW and offline materials were approved, and the
disconnected attended boot and preparation were recorded. Tart's ordinary IPSW
restore uses shared networking during installation. The later CLI preparation,
qualification and workload clones used disconnected data links.

The matching `fresh-provisioning` CLI profile and lane explicitly selected
`systemKeychain: allow-system-records`. In a separate matched control,
macOS was restored using a native Virtualization configuration with no network
devices. A standard guest login observed a System private-key record while
the keychain was locked, before installing Xcode, Python, the guest agent,
project code or custom credentials. The presence-only System query suppressed
interaction. This establishes the presence of a record in that control.
Identity, usability and origin of later records remain unmeasured.

The staged candidate and independent qualification clone reported a visible
System private-key record, with test-login and other categories unlisted.
The standard test identity, RPC parent, local mounts and disconnected addresses
were confirmed. The aggregate visible-file-key emptiness observation retained
its refusal. Guest-wide account, signing, privacy and console facts remained
unknown. Strict qualification and other provider combinations were not measured.

| Phase (elapsed wall time, including Queuekeeper checks) | Actual result |
| --- | --- |
| Restaging reviewed existing managed candidate, toolkit `d6f9e0689b16` | Staged, about 347 seconds; original restore policy and nine pinned offline materials preserved |
| Independent disposable clone qualification, same toolkit | Ready, about 309 seconds; measured profile retained |
| Isolation doctor probe, same toolkit | Verified, about 225 seconds; disposable clone absence confirmed |
| Initial workload delivery, same toolkit | No verdict, command exit 2 and no valid source receipt; original clone absence confirmed. Startup path alias and remote held-open sender shutdown defects reproduced synthetically. |
| Deliberately failing whole gate, toolkit `617de7cb884a` | Exit 1, one test failed; both markers were initially absent, then written and read back before the intentional assertion. Confirmed clone disposal. About 250 seconds end to end, including 174 seconds preparation, 5.9 seconds workload phase and less than one second collection and disposal. |
| Fresh whole gate, same toolkit | Exit 0, one test passed, zero skipped or unmeasured; both markers were absent and the retained receipt identified a distinct guest, same stopped baseline and same policy. Confirmed clone disposal. About 230 seconds end to end, including 157 seconds preparation, 5.6 seconds workload phase and less than one second collection and disposal. |

The two synthetic markers were one in the guest standard test account's actual
home and one in the guest-wide writable temporary directory `/private/var/tmp`.
The workload verified its virtual Mac and standard login before touching
either marker. No privileged write was required. All four disposable attempts
(the doctor probe, initial no-verdict delivery and both judged gates)
were independently confirmed absent. The qualified reusable baseline and the
earlier unqualified pilot candidates were stopped and retained. The final
read-only qualification plan remained ready with the same stopped fingerprint,
provisioning proof, pinned runner, classifier digest and reviewed materials.
No pilot lease, staging share, setup journal, admission holder or waiter remained.

The configured per-profile budget was one VM, 120 GiB logical image, 12 GiB
memory and two admission slots, with a 75 GiB host disk reserve. The APFS
volume had about 252.7 GiB available before restaging and 251.5 GiB after
the workload comparison. Those snapshots include unrelated host activity.
Peak usage attributable to these attempts and separate full-image verification,
clone and boot timing were not measured.

### Desktop tests in a disposable VM

On 2026-12-27 the `ui` profile qualified on an Apple silicon Mac with macOS 27.3 in the guest, Tart 2.43.0 and the
packaged runner `qk-cli-8`, disconnected from any network. A small synthetic project then typed into TextEdit with real
key presses, corrected the text and read it back through Accessibility: 2 of 2 tests passed, and a control
that expected the wrong text failed. Each run had its own copy of the VM, nobody clicked, and both copies were
confirmed gone.

On 2026-12-28 the lane [`desktop-vm-smoke`](isolation_operator_guide.md#qualifying-a-guest-desktop) passed 10 of 10
runs in a row at `2035484d12cf`, 2 of 2 tests each, in about three to four minutes a run.

The same day two trial lanes used the TextEdit profile to look at Apple Books and VoiceOver, with a synthetic EPUB:

| Trial | Result |
| --- | --- |
| Open the EPUB in Books behind TextEdit and read Books' window through Accessibility | Passed, with no permission question. Books showed its "Welcome to Apple Books" screen, which nothing pressed, so whether the book was imported is unknown. |
| The same, and start VoiceOver | No verdict: the guard ends a session in which VoiceOver is turned on or off. |
| The first form of the second trial, which left Books running | No verdict, naming Books as still running |

Not tried: a profile whose own app is Books, and any comparison with a physical Mac. The `books` and `picker`
modes stay unsupported.

### Repeat of the command-line comparison

On 2026-12-28, on the same Mac as the comparison above (Tart 2.43.0, macOS 27.3 guest, runner `qk-cli-5`, disconnected),
with a synthetic project and a run started on that Mac:

| Run | Result |
| --- | --- |
| Deliberate failure at `2035484d12cf`, which first left one marker in the test user's home and one in `/private/var/tmp` | Exit 1, one test failed |
| The same lane again | Exit 0, one test passed in a new VM that held neither marker |
| Sender killed with `kill -9` while its lane ran | No verdict. The VM kept running and held the Mac's VM limit; the next isolated run waited 90 minutes and ended with exit 75. `qk doctor --isolation … --repair` then removed the VM and confirmed the base VM's identity in 70 seconds. |
| The same interruption with the recovery that landed as `3198e2e2edf1` | The next isolated run removed the killed run's VM by itself and passed, about four minutes after it was started |

Every disposable VM was confirmed absent. Times and disk use of the first two runs:

| Phase, seconds | Failing run | Passing run |
| --- | --- | --- |
| Base VM checked before the clone | 65.8 | 71.8 |
| Clone | 0.02 | 0.02 |
| Base VM checked after the clone | 65.5 | 69.2 |
| Boot until the control channel answered | 11.2 | 14.0 |
| Guest checks | 16.1 | 20.6 |
| Whole preparation | 158.8 | 175.8 |
| Workload with its transport | 6.5 | 6.8 |
| Stop, and disposal | 0.2, 0.5 | 0.2, 0.5 |

The base VM's disk is 120.0 GB in size and holds 34.1 GB. Free space fell by 0.19 GB and 0.40 GB at the lowest
sample and was back to within 0.13 GB after disposal; these samples include whatever else the Mac did. Peak memory
was not measured.

### Runs sent from another Mac

On 2026-12-28 a second Apple silicon Mac, which has no VM of its own, sent the same project's lanes to the Mac above.
Both ran Queuekeeper `51b47e785d7b`:

| Run | Result |
| --- | --- |
| Native lane, then VM lane | Both exit 0, one test each. VM lane: preparation 175.8 s, workload with its transport 6.4 s, disposal 0.5 s |
| Sender killed with `kill -9` while its lane ran in the VM | No verdict. The receiving Mac noticed the lost connection, and 45 seconds later the VM was confirmed absent and its reservation released, with no command from anyone. |
| Sender at another Queuekeeper revision than the receiver | Exit 78, nothing ran, and the message names the Mac and the reason |
| Profile paused with `qk farm vm pause`, then resumed | Exit 78 while paused, with that reason. The base VM stayed, and the profile was ready again after `resume`. |

The dashboard's Farm tab was read every 15 to 20 seconds meanwhile. Each VM appeared under the receiving Mac with the
run's attempt reference and the two slots that Mac already showed as used, `1 of 1 VM slots used`. After disposal
the VM was gone, the count was zero and the profile was `Ready`.

### A merge queue gate that mixes native and VM lanes

On 2026-12-28 and 29 a synthetic project with its own `main` and queue required a native lane and a VM lane of every
change. It queued three: an ignore file, a harmless change, and one that fails only in the VM. The worker ran on a Mac
without a VM.

The first attempt found a defect. The VM lane failed as it should, but the queue gated the same batch four times and
never bisected it, since it knew the batch by a commit ID that each round changes. The synthetic tests had missed it
because their rounds took under a second. After the fix (`7d67f1818`) the same changes gave:

| Round | VM lane | Preparation | Disposal |
| --- | --- | --- | --- |
| Ignore file, alone | Passed; landed | 173.2 s | 0.7 s |
| Both others, first gate | Failed | 161.7 s | 0.6 s |
| Both others, second gate | Failed again, so bisected | 165.6 s | 0.8 s |
| Older half, the harmless change | Passed; landed | 177.2 s | 0.6 s |
| Newer half, the failing change | Failed | 168.4 s | 0.6 s |
| The failing change on the new `main` | Failed; sent back | 188.9 s | 0.7 s |

Each VM had an identity of its own and was confirmed absent afterwards. Every test ran whole, with one test counted. A
native round took 12 to 13 seconds on a free Mac, and a round with the VM lane four to five minutes. The queue also met,
without a wrong verdict:

- Another project's whole-Mac lane held the VM's Mac for hours. The VM lane waited 90 minutes at a time (exit 75), and
  after the third wait the entries came back with that reason.
- The other Mac's Queuekeeper moved to a newer revision during a wait. It refused the run (exit 78), the queue took the
  newer revision too, and the next round ran.

Farm, Flow, Now, Activity and the Claude pane's reading were recorded every 20 to 60 seconds. Farm showed each VM under
the right Mac, with `1 of 1 VM slots used`, and none after disposal. Now named the profile, Mac and attempt, and Activity
kept every attempt with `Disposal confirmed` and its result. The pane's reading, computed for the session that queued the
changes from the readings recorded for Now, gave the same reference. For about a minute after each admission, while the
base VM is verified, Now said `Placement unknown · Awaiting attempt observation`.

For each attempted combination publish a comparison ID, date, toolkit revision,
provider and runner versions, actual macOS/Xcode builds and architecture, test counts
and disposition, setup/verification/clone/startup/work/disposal times, disk measurements, and whether
all owned resources were independently confirmed absent. Record skipped combinations
and the reason. Include operator-observed limitations and whether parent state outside
the approved changes was preserved. Keep raw captures, credentials, actual host names,
account names, hardware identifiers, private paths and personal artifacts off the public
record. Keep the original journal on the approved physical parent for recovery.

The integration and opt-in behavior are covered by synthetic tests in every gate. The
operator-approved runs above measured one command-line and one desktop profile on macOS 27.3.
What they left out is listed as not measured; qualify such a combination on your own
equipment before you rely on it. The presence of a Mac in a farm does not establish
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
