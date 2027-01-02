# Queuekeeper developer guide

How Queuekeeper works inside, and how to change it. Read the [user guide](user_guide.md) first:
this guide assumes you know what a lane, a gate, admission and the farm are.

- [Working on Queuekeeper](#working-on-queuekeeper): the rules for changing this repository
- [Code map](#code-map): where each part lives
- [Hosted pull-request batches](#hosted-pull-request-batches): validation and durable GitHub publication
- [How it fits together](#how-it-fits-together): a landing end to end, admission and placement,
  plugins
- [The merge queue](#the-merge-queue): rounds, blame and bisecting, pushing, state and recovery
- [The build farm inside](#the-build-farm-inside): how a run reaches another Mac and comes back
- [Admission internals](#admission-internals): slots, queue order, supervision, lock reclamation
- [Scheduling](#scheduling): the goals, the rules in force and the choices behind them
- [Device, simulator and foreground internals](#device-simulator-and-foreground-internals): the
  platform plugins' records and rules
- [Visibility features](#visibility-features): the event journal, and writing a feature
- [Checks this repository runs](#checks-this-repository-runs): spelling and the docs check
- [Maintenance](#maintenance): changing Queuekeeper while work runs, moving a module,
  checking consumers, renaming a setting, the README's screenshots, the dashboard reel, the social
  preview card and [cutting a release](#cutting-a-release)

## Working on Queuekeeper

[AGENTS.md](../AGENTS.md) has the rules every session follows. In short:

- **Edit only in a linked worktree.** Keep the shared Queuekeeper checkout clean and on `main`
  because other projects may load Queuekeeper from it.
- **Every test and build goes through admission**, even a single test:

  ```sh
  python3 scripts/qk unittest -s tests integration.test_merge_queue_landing.Landing
  python3 scripts/qk admit -- COMMAND
  ```

  Before landing, run the focused tests that cover a change. The queue runs the full gate,
  `python3 scripts/qk run gate`, on each batch; running it by hand as well holds a whole Mac for as
  long as it runs and holds up the queue's landings. Do that when it is worth
  it: when asked, to reproduce a failure the queue reported, or after a broad change whose failures
  are cheaper to find first than by a bisect of the queue's batch.

- **Land through the queue**, with `python3 scripts/qk land --wait --json` in the background.
  Never push to `main`.
- **Add no hosted CI.** The queue's gate is this repository's only CI; see [No hosted CI](#no-hosted-ci).
- **Keep the parser and the schema in step.** A setting added to `config.py` goes into
  `src/python/queuekeeper/queuekeeper.schema.json` too.

Changing Queuekeeper while other projects' work runs on it has its own rules:
[Changing Queuekeeper while work runs](#changing-queuekeeper-while-work-runs).

## Code map

| Path | What it holds |
|---|---|
| `src/python/queuekeeper/cli.py` | Command dispatch and lane execution |
| `src/python/queuekeeper/merge_queue.py` | Submission, batching, workers and landing. With local validation the worker gates a batch and pushes the tested commits to `main` itself |
| `src/python/queuekeeper/hosted_batches.py`, `hosted_validation.py` | Publication through GitHub for `hosted` and `combined` validation: temporary batch pull requests, their merge and settlement, and the check evidence they need ([hosted batches](#hosted-pull-request-batches)) |
| `src/python/queuekeeper/queue_order.py` | The order waiting entries are taken in: the worker's choice, the trial at submission, `qk queue status`, the landing estimates and the views all read it here |
| `src/python/queuekeeper/failure_evidence.py` | What one look at a failed gate found, and the decisions the queue makes from those facts alone |
| `src/python/queuekeeper/failure_trace.py` | The search for the entry that brings a failure, by running only the failed test on parts of the batch |
| `src/python/queuekeeper/agent_cli.py`, `agent_results.py`, `agent_logs.py`, `recovery.py` | Structured results, resumable log reads and recovery advice |
| `src/python/queuekeeper/agent_setup.py`, `agent_hooks.py` | `qk agents`, which tells a project's agents how their work reaches main, through the queue or a pull request, and the Claude Code hooks it installs (`qk hook`) |
| `src/python/queuekeeper/plugin_approval.py` | `qk plugins` and which of a project's own plugins a command may load ([plugins](#plugins)) |
| `src/python/queuekeeper/pull_requests.py` | `qk pr check`, which runs lanes on a GitHub pull request merged with its base and posts each result as a `queuekeeper/LANE` commit status through `gh` |
| `src/python/queuekeeper/worktree_ownership.py` | Records of who made each scratch worktree, and recovery of one its maker left |
| `src/python/queuekeeper/worktree_links.py` | What a renamed or moved folder does to the links between worktrees and their repository: `qk doctor`'s findings, and the repair of Queuekeeper's own checkouts |
| `src/python/queuekeeper/resources.py` | Heavy-work admission on one Mac, and the commands that read its logs and print them |
| `src/python/queuekeeper/admission_reporting.py` | What the admission log and capacity readings say: the text of `qk admissions log` and `qk admissions usage` ([reporting](#reporting-on-the-admission-log)) |
| `src/python/queuekeeper/slot_sources.py` | What asked for the whole Mac, and whether the foreground was asked for beside it, in words |
| `src/python/queuekeeper/remote.py` | The sending side of work on another Mac: surveys, offers and dispatch |
| `src/python/queuekeeper/placement.py` | Which Macs may take work and in what order, [from readings alone](#what-decides-and-what-reaches-the-macs) |
| `src/python/queuekeeper/offload_host.py` | The standalone receiver of that work, run by the other Mac's system Python before any checkout: it imports nothing from the toolkit ([the build farm inside](#the-build-farm-inside)) |
| `src/python/queuekeeper/detached.py`, `detached_host.py` | Installers on another Mac that outlive the connection, and the standalone program there that starts and follows them ([setup](#installers-that-outlive-the-connection)) |
| `src/python/queuekeeper/isolated_execution.py`, `isolated_transport.py`, `isolated_wire.py` | Isolated work: dispatch to the trusted receiver on the physical Mac, and the guest bootstrap ([execution](#isolated-workload-execution)) |
| `src/python/queuekeeper/environment_attempts.py` | The host-owned lifecycle of each isolated attempt ([recovery](#environment-attempt-recovery)) |
| `src/python/queuekeeper/mac_setup.py` | `qk farm setup`: one Mac's plan or install for every known project |
| `src/python/queuekeeper/toolchain_plan.py`, `toolchains.py` | Committed installation plans and standalone host-tool verification |
| `src/python/queuekeeper/toolchain_upgrade.py` | `qk remote setup --upgrade`: compares the Macs' versions, and upgrades through `toolchain_install` |
| `src/python/queuekeeper/toolchain_install.py` | Their installation on the receiving Mac: `fetch` downloads without admission, since even one slot would keep whole-host work waiting, and `execute` installs under an exclusive one |
| `src/python/queuekeeper/config.py`, `src/python/queuekeeper/queuekeeper.schema.json` | Project settings |
| `src/python/queuekeeper/isolation.py` | Lane isolation requirements and checks before loading project code |
| `src/python/queuekeeper/providers.py` | The toolkit's own environment providers: each lane kind's provider, and how its code is found and started ([trusted providers](#trusted-providers)) |
| `src/python/queuekeeper/sandbox.py` | A lane's Seatbelt sandbox: its profile, the words that start its command under it, the refusals read from the kernel's log while it runs, and doctor's check that each Mac applies one |
| `src/python/queuekeeper/plugins.py` | Plugin hooks. The core never imports a plugin directly |
| `src/python/queuekeeper/parameters.py` | How [the options and operations plugins add](#adding-options-to-a-core-command) join the core's commands, and what a refusal says of a plugin that is not loaded |
| `src/python/queuekeeper/copies.py`, `packaged.py` | The copy the installed `qk` runs from, and the commit that a release installed by Homebrew is kept as ([the copy `qk` runs](#the-copy-qk-runs), [a release from a package manager](#a-release-from-a-package-manager)) |
| `src/python/queuekeeper/lane_record.py`, `lane_results.py` | What a lane's run reports: the record a test runner writes, and the counts read from it or from the log ([the lane-result record](#the-lane-result-record)) |
| `src/python/queuekeeper/node_test_reporter.mjs` | The reporter that writes that record for Node's test runner |
| `src/python/queuekeeper/events.py` | The event journal |
| `src/python/queuekeeper/command_list.py` | What `qk --help` lists: the core's commands in one line each, under the headings a plugin's commands join through `plugins.COMMAND_HEADINGS` |
| `src/python/queuekeeper/views.py` | The public read API that every UI goes through ([views](#views-the-one-way-a-ui-reads-the-core)); `environment_views.py` holds the farm's public environment facts, and `queue_views.py` prints `qk queue activity`, `log-summary` and `trends` |
| `src/python/queuekeeper/visibility/` | The switch that finds and loads the visibility features |
| `src/python/queuekeeper/docs.py` | The docs check |
| `plugins/` | Separately packaged platform and visibility plugins |
| `plugins/mac-desktop/src/queuekeeper_mac_desktop/readiness.py` | Whether a Mac is ready for foreground work started over SSH, judged on that Mac ([foreground internals](#foreground-internals)) |
| `plugins/visibility-dashboard/src/queuekeeper_dashboard/` | The web dashboard: its panels, its server and its page, which only draws ([Python decides](#python-decides-the-page-draws)) |
| `plugins/sections/src/queuekeeper_sections/` | What every dashboard shows: `sources.py` reads, `now.py` and `flow.py` decide what the Now tab, the panes and the flow maps show, and `panes.py` gives a pane its reading |
| `plugins/visibility-claude-pane/`, `plugins/visibility-codex-pane/` | The panes beside a Claude and a Codex conversation, each a feature with the plugin its app installs |
| `queuekeeper-workspace.json` | Which plugins a checkout is composed of |
| `tests/` | Component suites, `integration/`, architecture checks and `test_support/` fixtures |
| `tools/` | The install, release and screenshot scripts; `probes/` holds diagnostic scripts run by hand |
| `tools/queuekeeper.rb` | The template of the Homebrew formula, which `tools/release.py` fills in for the tap ([cutting a release](#cutting-a-release)) |

Tests set up host isolation first (`import host_isolation`); follow the neighboring tests, and see
[Test fixtures and plugins](#test-fixtures-and-plugins).

A focused test run can see the core default in a plugin slot such as `plugins.DEVICES` or
`plugins.FOREGROUND`. In the full gate, another test in the same process may already have
discovered the plugin that fills the slot. Read the slot when forming the assertion. If a test
needs a stub, finish any plugin discovery first and replace the slot itself with
`patch.object(plugins, "DEVICES", stub)`. Give the stub every attribute the code under test reads.

A test that acts when the code under test sleeps replaces that module's own `time`, as in
`patch.object(remote, "time", wraps=time, sleep=step)`. `patch.object(remote.time, "sleep", step)`
replaces the sleep of the whole process, so another thread, or `subprocess` waiting for a command to
exit, runs `step` early (vocaro/queuekeeper#684). A patch that only skips the wait may use either.

### Test fixtures and plugins

A test module asks for two things apart from each other.

**Host isolation is mandatory and registers nothing.** `tests/host_isolation.py` redirects this
Mac's admission, files, SSH, GitHub and device listings. A plugin's functions that reach the
screen, running apps or a paired device are replaced as soon as their module is imported, by a
fixture, a test or `plugins.load`, so no choice of fixtures leaves one out. `host_isolation.GUARDS`
lists them; a plugin that gains such a function adds it there and to `GuardTests` in
`test_host_isolation`.

**Plugin registration is requested.** A module that needs a plugin's hooks, lane keys or settings
imports its fixture from `tests/test_support/`, after `import host_isolation`. Take the smallest
one that covers the module. Each names in `REGISTERS` every plugin that importing it registers:

| Fixture | Registers |
|---|---|
| `desktop_host` | Mac desktop |
| `mobile_host` | Mac desktop, Mobile |
| `android_host` | Mac desktop, Mobile, Android |
| `apple_host` | Mac desktop, Mobile, Apple |
| `plugins` | The same as `apple_host`: the composition for tests across components, which consumer projects import too |

A component's suite takes its fixture in the package's `__init__.py`. The `integration/`, `core`,
`mcp` and `visibility` suites register nothing there, so a module in them that needs a plugin
imports the fixture itself:

```python
import host_isolation
from test_support import desktop_host  # noqa: F401 -- registers Mac desktop
```

Don't rely on another module having loaded a plugin: `qk unittest` runs modules in processes of
their own. `PluginFixtureTests` in `test_host_isolation` checks in fresh processes that the
integration bootstrap registers nothing, that each fixture registers what it declares, and that
import order does not matter.

#### Who owns a test or a helper

A test, a package initializer and a helper under `tests/` may depend on what its owner may, and that holds
through any chain of helpers: `tests/architecture/test_test_ownership.py` follows each file's imports, wherever
they are in it, and fails with the file, the chain and what its owner allows. A component may depend on itself,
the core and what `queuekeeper-workspace.json` says it `requires`. A file's owner comes from where it is and what
it declares, never from a list of files:

| File | Its owner |
|---|---|
| A test or helper in the suite of one component, such as `tests/apple` | That component |
| A test or initializer in `tests/core` | The core |
| A helper in `tests/test_support` or another shared folder | What its `USES` or `REGISTERS` names |
| A test in `tests/visibility`, the suite the features share | The feature its name gives (`test_notify.py`, `test_dashboard_now.py`), else what its `USES` names |
| A test in `tests/integration` or `tests/architecture` | What the fixtures it imports register, and what its `USES` names |
| A shared initializer, such as `tests/visibility/__init__.py`, and `tests/host_isolation.py` | The core |

`USES` is a tuple of component names at the module's top level, beyond the core, which every file may use.
**A new helper declares it**, `USES = ()` for one that needs no plugin:

```python
USES = ("queuekeeper_mac_desktop",)   # or (), or for a fixture that registers plugins, REGISTERS
```

A test in `tests/visibility` needs `USES` only when its name gives no feature, or when it composes several:
`USES = ("queuekeeper_dashboard", "queuekeeper_notify")`. A helper in that suite's own folder declares too.
The features are those the workspace's `visibility` keys name. **To request an integration fixture**, import it
from `tests/test_support` as [above](#test-fixtures-and-plugins); name a plugin in an integration module's `USES`
only to import it without registering it.

The check reads source, so a module loaded from a file or imported in a program a test starts is not seen.

#### Dispatch tests

`tests/integration/test_remote.py` and the `test_remote_*.py` modules beside it run the real `qk` against a fake
other Mac: a home directory behind a stand-in `ssh`. Each module holds one behavior's class, so that one behavior
can be run by itself, and each sets `shard_by = "test"`. Their classes subclass `RemoteCase` in
[tests/test_support/remote_farm.py](../tests/test_support/remote_farm.py), which makes the fake Macs and the project
they work on. Put a new test in the class of the behavior it checks. A helper that only that class uses goes in the
class; one that several use goes in `remote_farm.py`, which every dispatch class reaches.

`RemoteCase` also commits a copy of this toolkit for each test, which is what a dispatch sends and most of what its
setup costs. A test needs that copy when it dispatches: when the other Mac runs the sent launcher, a push or a
snapshot carries the toolkit, or a checkout slot, a connection or a receipt there is what the test looks at. A test that
reads only this Mac, or that patches the call that would send, is marked `@without_toolkit`. Its toolkit is then a
folder that is not there, so a test marked wrongly fails when it sends rather than sends this checkout.

A [function map](#narrowing-a-gate-by-a-function-map) still chooses all of these classes for a change to the toolkit's
source: copying the toolkit reads every file of it, and a child the recorder cannot follow (`-I`, or an environment of
its own) marks its class opaque. Both are conservative, since the fake Mac runs the copy, whose functions the map does
not see.

## Hosted pull-request batches

`hosted_batches.py` extends the PR queue's ordered integration with a journal under the
common Git directory in `queuekeeper-queue/hosted-batch.json`. Write the batch identity,
base, candidate head and entries before publishing its unique temporary branch. The branch
is created and retired by an exact ref lease. A batch PR is discovered by the recorded
branch, repository, exact head and marker before a create or merge is retried. A combined
local gate's receipts are retained on the exact candidate while remote validation waits.

The merge request records authorization before calling GitHub, binds to the checked head,
and depends on strict, non-bypassed server-side branch protection. Settlement proves the
returned merge's parents and tree against the journal, checks reachability from fetched
`origin/main`, and confirms each original PR is merged at its queued head. An unanswered
merge is reconciled from GitHub and Git before trying it again. Keep the journal until all
entries settle and the temporary branch is retired. Base drift or withdrawal requires a new
candidate, and candidate failures reuse the queue's ordered split. The configured App ID
and exact commit bind each check receipt (`hosted_validation.py`).

**The round and the queue** meet only at `hosted_batches.run_round(round, operations)`, so that neither has to
know the other's state or recovery order (vocaro/queuekeeper#626):

- `Round` holds the inputs: the chosen entries, the base and main's settings there, the folders.
- `Operations` is all the round may ask of the queue: read an entry; integrate, stage and gate the exact
  candidate; take out entries whose original pull request or checks no longer qualify; and record or drop the
  candidate's evidence. A pull request qualifies by the round's own `original_lapse`, the checks by the queue's
  rules, and the queue settles what either refuses. `HostedOperations` in `merge_queue.py` answers it on a
  `Worker`.
- The outcome says what is left to do. `Idle`: nothing was. `Continued`: the entries are already moved.
  `Requeue`: they go back to the queue. `Rejected`: the queue bisects them, or sends a lone one back, then
  calls `discard`, which removes the journal.
  `Merged`: the merge is proved, and the journal still unsettled; the queue settles the remaining entries,
  then calls `retire`, which journals the batch settled and retires its branch and journal.

Only `Worker.hosted_round` acts on an outcome, counting the bisect and moving or settling entries. A round
returns `Requeue` after it has retired its candidate, and writes nothing between proving a merge
and returning `Merged`. So until a candidate is retired, a worker that dies leaves its journal for the next to
go on from; after that, its entries are still waiting and are taken again.

A failure, of the hosted checks or of the combined local gate, is journaled as `rejected` before anything is
retired. The round then closes the batch pull request and deletes its branch, but keeps the journal until the
queue has settled or split the entries. A worker that finds `rejected` finishes that without publishing or checking
again, but only while the failure still fits: if `main` moved, or an entry left the queue or its original pull
request no longer qualifies, the batch is retired and what still waits is requeued for a new candidate
(vocaro/queuekeeper#594). The split itself is the worker's memory, as in a local queue: a worker that dies after
`discard` and before the next batch is journaled starts again from the whole batch.
`tests/integration/test_hosted_write_order.py` spells out each path's order of writes, and `tests/architecture/test_hosted_boundary.py` keeps the boundary.

## How it fits together

### A landing, end to end

1. **`qk land`** finds the commits the branch has and `origin/main` lacks, replays them onto
   `origin/main` and every entry ahead in a scratch worktree, and runs the preflight lanes there.
   A conflict or finding refuses the entry with nothing queued.
2. **The entry is queued** under a Git ref of the queue's own, so the branch can move or vanish.
   Queue state is in the repository's Git directory, guarded by a lock, so every worktree shares
   it.
3. **A worker starts** if none runs: one per repository. Each round it fetches `origin/main`,
   takes every waiting entry as one batch, and cherry-picks it into a checkout of its own. It
   first follows Queuekeeper's own `origin/main`, so an old worker never misreads newer settings.
4. **The gate's lanes are placed and admitted** like any other lane (below). Entries arriving
   meanwhile are gated *stacked* on the batch's tip, on another Mac.
5. **On a pass**, the result is recorded, then the exact tested commits are pushed. A
   documentation-only batch skips the code gate and runs the docs lanes instead.
6. **On a failure**, the worker reruns failed tests alone, then looks for one culprit, then
   bisects, gating both halves at once on different Macs.
7. **On no verdict**, it waits for the Mac to settle and runs again. Three in a row send back the batch.

Every change of state is appended to [the event journal](#the-event-journal).
[The merge queue](#the-merge-queue), below, has the worker's rules in full.

### Admission and placement

**Admission** is per Mac: one first-come, first-served queue that every lane, `qk admit` command
and gate passes through, in `src/python/queuekeeper/resources.py`. Three slots are guaranteed;
more open one at a time while the CPU is under that Mac's `busyLimit`, memory pressure is normal
and the Mac has settled since the last admission. Over its limit a Mac admits only its first job.
Whole-host and exclusive requests take every slot, and an older request holds later ones back so
nothing starves. Admission never preempts, and an owner that has died holds nothing. Each Mac's
numbers come from its own `admission-limits.json`; `qk admissions limits` prints them. The
[user guide](user_guide.md#admission) covers using it; [Admission
internals](#admission-internals), below, covers its files and mechanics.

**Placement** picks the Mac. Of the Macs with room, judged by each Mac's own admission rules,
the work goes to the one with the most headroom under its own CPU limit, with the farm's order
breaking ties. A waiting whole-host gate takes a place in the queue of every Mac that can run
it, runs on the first to admit it and gives up the others. What a Mac accepts (whole-host gates,
exclusive work, model runs, foreground work, labels) is in its own `mac-settings.json`, never in
a rule naming a Mac.

**Dispatch** pushes the exact commit over SSH into one of four warm checkouts per project on
the target Mac, runs the lane there under that Mac's admission, and journals the run on that Mac
so the sender can reattach after a dropped connection.

### Lane isolation

The user guide says [which setups have been tested](user_guide.md#tested-isolation-setups) on real Macs. The [dedicated Mac pilot](#qualifying-isolated-gates-on-dedicated-macs)
uses the same registration, admission, execution and recovery interfaces as the routine gate.

[Requiring a clean VM](user_guide.md#requiring-a-clean-vm) describes the contract.
A VM is the only kind. A kind that gave each attempt a new account on the Mac itself was built and removed before
any release. On macOS 27.3 it could not delete the accounts it made without Full Disk Access, which only a person
can grant, and such an account still shares the Mac's system files and System keychain ([vocaro/queuekeeper#573](https://github.com/vocaro/queuekeeper/issues/573)).
`isolation.declarations` checks the lane objects before `config.parse` imports any plugin.
Keep these checks data-only. In particular, an ordinary group runs its members under one
admission, and a quick check can bypass `qk run` entirely. `NOT_PREFLIGHT` also keeps a
declared requirement out of the worker's unadmitted commands.

For a run, `cli.main` defers pinning and project startup until the core parser has identified
the lane and any one-run requirement. `isolation.operator` reads the initiating Mac's policy
from its admission directory, keyed by the resolved main checkout so changing a project's
name cannot relax it. `isolation.resolve` accepts only identical requirements. Check the whole
selection before starting its first command. An invalid request gives exit 2 and a valid
requirement gives exit 78 until an executor can cover the entire workload.

For a landing, read the fetched base and the submitted commit as JSON before project
startup. `merge_queue.check_landing` uses the queue's existing path and docs selection.
The worker checks again on a new base and on the integrated batch. `Worker.gate` keeps
the protected requirements alongside the checkout's own for the final check before quick
commands, reuse probes and project launchers. A worker that can no longer meet a requirement
holds the entry without a verdict. A lane merely defined outside the selection needs no
provider. Exercise all of this with synthetic projects and the tests' private admission
directory.

### Placement and admission for environments

`remote.isolated_placement` reads only the eligible physical parents' capacity, checks
hardware UUID, registration and placement protocol versions, the exact verified contract
and guest GUI capability, and uses the same `spare` and `most_headroom` rules as ordinary
placement. It checks for conflicting verified contracts across the selected parents.
An older survey without these environment fields can still place native work. A
temporary shortage or unread host remains a waiting candidate. A missing capability,
pending or paused profile, uncertain lease or incompatible contract is a refusal.
Treat `EnvironmentPlacement` as an offer, never as proof that the receiver will admit it.

The host's `environment-limits.json` gives the total VM count, memory and disk
constraints and each provider/profile's resource cost. `offload_host.environment_capacity`
advertises resource facts only, with no provider lookup. A reservation stores its own
cost privately, so a subsequent budget edit cannot release its memory or disk charge.
Both providers count toward the common memory and disk budget, and VM claims across
all profiles count toward the same VM limit.

`resources.EnvironmentClaim` couples a surveyed registration to the receiving Mac's
ordinary `Admission`. Its width is the greater of the lane's requested width and the
profile's cost. Admission takes its slot locks in normal queue order, then under the
same coordination lock the registry rechecks the revision, contract, source identity,
runner protocol, GUI and current resource budget. A temporary refusal returns all
partial slot claims before the next attempt and keeps the same queue place. A
permanent refusal gives the slots back and leaves the queue. There is no cloning at
survey or claim time. Losing offers never acquire a lease.

The successful admission and its attempt are written together in the host's registry.
`EnvironmentClaim.attempt` is the future executor's `environment_attempts.Attempt`.
Use `prepare`, `run` and `dispose` in order. An unused claim releases immediately.
An unconfirmed end retains its registry reservation and physical CPU, memory and disk
charges and raises `processes.Unconfirmed`, even if the admission process's locks are gone.
The ordinary dispatch path continues to refuse an isolated lane until an applicable
executor exists. No host foreground path is entered for an isolated request.

### Environment attempt recovery

The host records the dispatch ID, generated attempt ID and resource name, random ownership
marker, physical UUID, profile revision, reservation token, resource costs, slots, model reservation and
supervisor's boot UUID, process start and random owner token before allocation.
Every transition compares both the owner and the attempt revision; registry replacement
makes the journal and the reservation indivisible. The `environment-attempts` indicator
means an unreadable journal must retain the Mac's slots. Keep the registry outside disposable
homes and checkouts. Older registrations without this indicator continue to support native work.

`remote.environment_attempt` reads an attempt on its original physical parent by attempt or
dispatch ID. A replay of a dispatch raises `ExistingAttempt` with the original public journal.
The public result has no reservation token, resource name, identity, marker or private evidence.
A released attempt can be read after its profile is removed or the sender disconnects.

Provider operations take a finite timeout and must bound their subprocesses and helpers.
The adapter receives a snapshot of the attempt, including the marker and baseline identity.
Creation must verify that baseline. Observation must establish quiescence, exact ownership
and state, or absence of the exact incarnation and any outstanding create/remove operation.
An absence reading identifies the search by marker, generated name and known concrete identity.
Looking up a generated name alone is insufficient. A new owner may recover an identity lost
between creation and its journal write only when the provider proves the private marker.
The provider must compare the marker and identity again at the point of running, collecting or
removing an object. The registry lock is never held during lifecycle provider calls.

`environment_attempts.recover` transfers ownership only after proving the old supervisor has
ended, including reboot and PID reuse, or after the old supervisor has explicitly relinquished
it. `Attempt.dispose` is shared by both recovery and normal teardown. It persists collected
evidence in durable host storage before disposal, verifies absence afterwards, and publishes the result and releases
the budget together. An abandoned run gives no verdict. If observation, collection or disposal
is uncertain, the journal remains quarantined and charged. A later independent recovery can
retry it. `isolated_execution.execute` calls `environment_doctor.recover_waiting` whenever its survey
is busy: it recovers each attempt whose recorded supervisor is proved gone once per wait, on another
Mac through that Mac's own `doctor --repair --attempt`. It leaves an attempt without a supervisor to
an explicit repair, since the run that gave it up may still be retiring it. `environment_doctor.inspect_lanes` calls `remote.isolated_placement` with diagnostic
capacity readings (the CPU sample is never written) and exposes public registry and lease facts.
`environment_doctor.attempt_findings` shares the recovery command with queue doctor. The default
doctor reads the isolation state only. Explicit target commands bypass project startup and confirm
the parent hardware identity on the receiving Mac.

`environment_doctor.probe` uses `EnvironmentClaim` and ordinary admission, then the same
`Attempt.prepare` and `Attempt.dispose` as execution. A trusted adapter's bounded `probe` method
returns the exact attempt identity and runner marker, measured contract, tool version and the
synthetic checks described by `probe_facts`. The probe stores only an allowlisted reason and tool
version against the registration revision. It never writes a command verdict. The last observation
expires after a day. `environment_doctor.repair` uses the same conditional supervisor takeover and
disposal path as ordinary attempt recovery. Without a provider it can release an abandoned
unused reservation but cannot touch a created resource.

A future provider can offer `replacement_recipe` (an operator-authorized SHA-256 recipe) and
`stage_replacement` (bounded, idempotent by nonce). Staging must fence outstanding mutations,
validate the replacement through a disposable copy, and keep the existing baseline untouched.
A stage must use the provider's own durable cleanup and recovery for any disposable verification
resource. Doctor persists the staging intent before calling the provider and compares the exact
owner and registration revision before changing the binding. Active leases prevent replacement.
Only a validated managed replacement can become the new generation. The old baseline is retained.
Provider paths require explicit operator setup and verification before they can run a workload.
Use `core.test_environment_attempts` for synthetic lifecycle, interrupted transitions and recovery.

### Isolated workload execution

`isolated_execution` is the trusted direct-run and queue path, called by `cli` before project pinning,
startup or plugin loading. The adapter and remote transport selectors are owned by the toolkit
([trusted providers](#trusted-providers)). The Tart adapter is reached on
another Mac through the trusted remote transport. The ordinary remote program checks the incoming
commit before running match probes, checkout setup or provision. The queue resolves effective
requirements before starting project code, then starts the isolated supervisor from its own trusted
toolkit for each selected isolated lane.

The sender resolves the requirement from data, verifies the clean working tree without Git
filters, and packs exactly the selected commit, tree and blobs for the project, toolkit and pinned
siblings. It sends no working checkout, repository configuration or Git history. The receiver
checks the requested contract against its local policy, verifies the commit and sibling inputs
without a checkout and takes physical admission using `EnvironmentClaim`. `stage` and
`guest_main` belong inside the provider's fresh identity. The provider must invoke the latter from
the trusted staged toolkit in a fresh process with `guest_environment`. The guest's ordinary
lane pipeline executes there, with its own local admission. A guest marker restricts nested
commands and does not authorize bypassing requirement resolution. Only a [qualified guest desktop](#guest-desktop-runner)
can run isolated GUI work. Series, unsupported nesting and uncommitted snapshots are refused.

The execution adapter records the workload identity in the attempt journal, binds collection to
that identity and retains bounded
allowlisted files under the host admission directory before verified disposal. The provider implements the lifecycle's
`inspect`, `create`, `observe` and `dispose`, plus `run_workload` with a finite timeout, a stop
callback and an output-frame callback, and `collect_workload` with the attempt ID, workload
identity and regular-file byte transfers. The provider must confirm that it reads regular files
without following links, has stopped the workload before collecting and bounds the transfer. A stale or invalid receipt cannot publish a verdict. The
provider's cancellation callback reports stops to its supervisor. Use `core.test_isolated_execution`
with the synthetic receiver for this path. `isolation_receipts` records the selected parent and dispatch
before delivery. A released result must match the exact requirement and profile revision and carry
verified evidence and absence from the receiver. A pending dispatch for the same lane and revision
must be resolved at its original parent before a fresh attempt. The queue keeps per-attempt facts
on its entries and uses the whole-lane receipt for count history and publication. The provider adapters
implement allocation, transport, guest process supervision and recovery. Providers can report their
installed version as an operator-authored `provider_version` string. The receipt also records the
trusted toolkit revision and the registered OS and toolchain contract.

### Network for one approved VM run

A lane's `isolation.network` names hosts. `guest_network` in the core holds the operator's approvals, the proxy and the
redaction, and `tart_relay` in the Mac desktop package carries the VM's connections to it.

- **Approval.** `execution.receive` looks for a covering approval before admission, so that an unapproved run takes no
  place, and uses it up once admitted, before the VM is made. The registration's contract still says `network: none`: the
  approval belongs to a run, not to a profile.
- **Ethernet.** Xcode and `URLSession` take no proxy from the environment, and report that they are offline on a Mac without
  a default route. The VM's test account cannot set a system proxy. So `tart_ethernet` answers at the Mac's end of the VM's Ethernet, which
  otherwise nobody reads. It gives the VM an address by DHCP and answers DNS: a named host is `127.0.0.1`, where the VM's
  relay listens on that port, and any other name does not exist. It forwards no packet. It starts only after `verify_guest`
  has checked the VM without a network, as for every other run.
- **Relay.** A front process in the VM listens on localhost and passes each
  connection's descriptor to a waiting carrier, a `tart exec -i` of its own whose input and output end on the Mac. One
  exec for each connection avoids a multiplexing protocol, and keeps Tart's limit of about 32 MB sent to the guest on one
  exec ([openai/tart#1492](https://github.com/openai/tart/issues/1492)) to a single connection. A download
  larger than that on one connection fails.
- **Policy.** `PublicProxy` is the [sandbox](user_guide.md#sandboxing-a-lane)'s proxy with one more rule: it resolves a name
  itself, refuses it if any address is not public IPv4, and connects to the address it checked. For a connection made
  without a proxy it reads the host from the TLS client's first message, and it closes one that names none. Everything in
  the VM is untrusted, so no decision is made there.
- **Proof before work.** `Relay.open` has the VM try public addresses and each of the Mac's own directly, and ask the proxy
  for an unnamed host. Any answer to the first, or anything but a refusal of the second, ends the attempt before the
  workload or a secret is sent. If the front process ends during the run, the run is canceled without a verdict.
- **Secrets** are read when the approval is used, held in memory, and sent in the bootstrap's request, never in the workload,
  whose identity is journaled. `Redactor` cleans the output before it is printed or retained.

`core.test_guest_network`, `mac_desktop.test_tart_relay` and `mac_desktop.test_tart_ethernet` cover these on this Mac, with both of the VM's processes run
locally. `mac_desktop.test_tart_attempt` covers the whole attempt with a synthetic Tart.

### Trusted providers

The Mac desktop package has two roles. As a [plugin](#plugins) it registers lane behavior in projects
that list it. As the toolkit's environment provider it runs for isolated lanes and operator commands,
before any project plugin loads and whether or not a project lists it. `providers.py` alone names that
second role: the provider of each lane kind (`BY_KIND`), the lifecycle adapters (`adapter`), the Tart
setup program (`tart_setup_program`), the [readiness probe](#foreground-internals) (`readiness_program`),
and the path and words of the separate processes that run guest setup, the restart proof and the keychain
check (`child_path`, `tart_baseline_command`, `keychain_check_command`). `offload_host.py` stands alone and checks provider names itself.

Nothing a project controls chooses what runs. A checkout takes the folder its workspace manifest names,
and an installed Queuekeeper only a package installed in the same folder as the core. Only a checkout has
lifecycle adapters: `adapter` gives an installed Queuekeeper none, so it runs no isolated lane. An adapter that
must be imported as a member of the package is refused when the import path gives another file. A
separate process gets a `PYTHONPATH` of the toolkit's folders and `/` as its working folder, since
Python puts that folder first for `-m` and `-c`, and the standalone setup program gets no
`PYTHONPATH`. Which Queuekeeper runs at all is the launcher's choice, not this module's. A missing or
refused provider means no adapter: ordinary lanes run, and isolated ones are refused.

`core.test_providers` covers this with synthetic providers and a decoy package.
`architecture.test_provider_loading` keeps provider names and the kind mapping in `providers.py`, and
the [loader check](#dependency-directions) approves its two loads.

### Plugins

A plugin teaches Queuekeeper a platform. A project lists its package in `plugins`, and the
plugin registers commands, lane behavior and checks through the hooks in `plugins.py`. The
core never imports a plugin, and platform behavior stays in its plugin. A plugin that fails to
load stops the run with exit 70 rather than running without it. The Mac desktop package's
[environment providers](#trusted-providers) are a separate role, which no project registers.

A plugin with a `path` is the project's code, so `config.load_project_plugins` asks
`plugin_approval.left_out` first. A new core command that runs the project's work joins
`plugin_approval.WORK`, and a plugin's joins `plugins.WORK`; any other must work with the project's
own plugins left out. Code that deletes by a list such plugins add to, as runtime pins are, deletes
nothing on it while `plugins.LEFT_OUT` names any. What a working command starts inherits
`QUEUEKEEPER_PROJECT_WORK`, which names the project, and a dispatch its own variable, so nested and
farm checkouts need no approval and leave no record.

`queuekeeper-workspace.json` names each plugin's source folder and the plugins it `requires`; the
architecture tests hold each plugin's imports to that list. `checkout.activate` puts every folder on
the import path of a checkout's `qk` and its children. A process that runs a single module, such as a
consumer's helper, takes `checkout.python_roots(*modules)` instead (`qk python-path` for one not in
Python): the core, each module's plugin and everything that plugin requires, transitively. Keep
`requires` complete when a plugin starts importing another, or the children of such callers lose it.

A command that serves one platform goes under that platform's name, as `qk android emulator-tests` and
`qk unity test` do, so that `qk --help` gains one line per platform and not one per tool. Its plugin registers
them together with `plugins.add_group(NAME, LINE, HEADING, ACTIONS, runners=...)`, where `ACTIONS` is
`{action: (help, main)}` and `runners` names the actions that run tests or other heavy work themselves, which
are admitted first when they are started by hand. One that reads variables from the shell that starts it names those
that are set through `plugins.CALLER_VARIABLES`, and then stays on this Mac, also after `qk admit --`, since they do
not go to another.
A command that several platforms share, such as `qk devices`, or that is about the Macs themselves keeps a name of its own.

A project's own tooling imports some plugin functions, such as `queuekeeper_apple.simulators.speech.hold_mute`,
and it often stubs them in its tests, which keep passing when the real function changes shape. So a change to
a public function's return shape (a value added, removed or reordered, or a different type) goes in
`CHANGELOG.md` under `Unreleased`, under `### Breaking changes` when a caller that worked before can fail,
and its subject says so. Return a `NamedTuple` or a dataclass, not a bare tuple, from a function that
consumers call, so a caller can read the fields it needs by name.

Each plugin has a README of its own: [Apple](../plugins/apple/src/queuekeeper_apple/README.md),
[Android](../plugins/android/src/queuekeeper_android/README.md),
[Mobile](../plugins/mobile/src/queuekeeper_mobile/README.md), which the Apple and Android plugins
share, [Unity](../plugins/unity/src/queuekeeper_unity/README.md)
and [Mac desktop](../plugins/mac-desktop/src/queuekeeper_mac_desktop/README.md).

#### Mobile platform adapters

A platform built on the Mobile plugin registers a `queuekeeper_mobile.platforms.Platform` two ways, which stay
separate:

- **In a project**, the plugin's `register()` switches the platform on. Only the plugins the project lists, and
  those they require, are registered, so a platform that is merely installed or on disk stays off.
- **Without a project**, `python3 -m queuekeeper_mobile.devices` (which another Mac runs before a dispatch) and
  the record's upkeep call `platforms.discover()`, which imports every declared adapter module, in the order of
  the adapters' names. Importing the module registers its platform. Both call it only when nothing is registered.

`platforms.adapters()` imports each declared adapter and puts `PLATFORMS` back as it was, so that
`platforms.unrecognized()` can name the plugin a project lacks, for a device no platform switched on knows,
without switching it on. A second import registers nothing, so the Apple and Android plugins' `register()`
also registers its adapter's `PLATFORM`.

A plugin declares its adapter in two places that must agree: `"mobile_platform": {"NAME": "PACKAGE.MODULE"}` in
its entry in `queuekeeper-workspace.json`, for a checkout, and the same `NAME = "PACKAGE.MODULE"` under
`[project.entry-points."queuekeeper.mobile_platforms"]` in its `pyproject.toml`, for an installed distribution. It
requires `queuekeeper_mobile`, and Mobile neither depends on it nor names it: `tests/architecture/test_mobile_adapters.py`
checks both.

#### Mobile test results

`qk apple simulator-tests` and `qk android emulator-tests` share `queuekeeper_mobile.results` and `RunBase`, and
`qk apple results keep` shares its formatting and replay. Neither platform imports the other. The line between them:

| A platform | The Mobile plugin |
|---|---|
| Reads its native results (a result bundle, an instrumentation's output) into cases `{test, outcome, seconds, reason?}` and a `Tested` per part: counts, failed and unmeasured tests, raw files, and why the part is incomplete | Words the per-test and totals lines and replays kept files |
| Keeps its own fields and files beside the common `run`, `keptBy`, `status` and `seconds`, and its failure records | Writes those common fields (`write_kept`) |
| Decides each part's status, and its provisioning, reset, cleanup and instrumentation | Writes each part's [lane-result record](#the-lane-result-record) |

A part is a device kind, or one of its `--repeat` runs, and on Android each of its shards; an iOS device's
shards and recorded units are shares of its one record (`results.together`). Every part of a run is written
incomplete before any work starts, so a run stopped early is not passed. A line that states a part's count or
outcome goes through `RunBase.finish` or `say_part`, which keep it in the record's `echoed`. An Android shard
with no class to run leaves no record. `qk apple results keep` writes no record: its script runs xcodebuild itself and
can retry it, or run other tests beside it, so its lane is read from its log. With a toolkit from before the
records, the runners write none.

The [MCP server](../plugins/mcp/src/queuekeeper_mcp/README.md) is packaged the same way but is no
plugin: a project does not list it, and it imports nothing from Queuekeeper. It runs the
project's launcher, or for a project without one its own Queuekeeper's command with `--project`,
with `--json` for each tool, so the commands stay the authority for every
result, and it implements the stdio protocol with the standard library.

### Adding options to a core command

A parameter of `qk` belongs to a plugin when, without the plugin, it would be refused or do nothing. The plugin defines
it, describes it and acts on it, so `qk` lists and takes it only while the plugin is loaded. A parameter stays in the
core when it is the one-run form of something the core does with no plugin, as `qk run --unlocked-screen` is of the
lane key `unlockedScreen`.

**Options.** Subclass `plugins.Options`, name the `command` they join, and register an instance in the plugin's
`register` with `plugins.add_options`:

```python
class Colour(plugins.Options):
    command = ("run",)              # or ("remote", "admit") for an operation of a grouped command

    def add(self, parser):
        parser.add_argument("--colour", metavar="NAME", help="paint the lane's report")

    def lane_arguments(self, args):
        return ["--colour", args.colour] if args.colour else []
```

The core asks what the options mean, and never reads one by name:

| Method | What it gives the core |
|---|---|
| `answer(root, config, args)` | The exit status of what the options do in place of the command, or `None` to go on |
| `lane_arguments(args)` | Words put before the caller's own arguments to the lane that runs |
| `work(args, work)` | What the run needs of its Mac, set on a `plugins.Work`: the foreground, devices, commits |
| `forwarded(args)` | The words that ask the same of the `qk admit` this command starts on another Mac, or tells the caller to run |

Each method raises `ValueError` for a combination it refuses. `usage` replaces how the command's usage line shows the
options. Every option begins with `--` and is optional; a plugin adds no positional argument.

**Operations.** `plugins.add_operation("remote", "foreground", HELP, ADD_ARGUMENTS, EXECUTE)` adds `qk remote
foreground`. `EXECUTE(root, args, config)` returns the exit status. A command of a plugin's own uses `COMMANDS`,
`PARSED_COMMANDS` or `add_group` instead, and a reading of a Mac uses `HOST_READS`.

**Conflicts stop the command.** Two plugins that add one option or operation to a command are refused with both names,
and so is one that the core has, or would read as the beginning of its own (`--iso` for `--isolation`). The command
exits 70, as for a plugin that does not load. A visibility feature's conflict is said, and its option left out.
`plugins.CLOSED_COMMANDS` lists the commands that take no options from plugins: they read their own arguments.

**Commands read before plugins load.** `run`, `remote run`, `preflight`, `pre-push`, `land` and `queue` decide what needs
[isolation](#lane-isolation) before any project code runs, and a plugin is project code. So they are read twice. The
first reading has the core's options alone. When it leaves an option unread, the option's value could be the word that
looks like the lane, so `parameters.refuse_unread` takes each word that could name a lane or commit to name one, and
refuses with exit 2 if any of them may need isolation. Otherwise the plugins load, and the whole parser reads the words
again. A plugin's option therefore never runs with an isolated lane. `--help` runs nothing, so it loads the plugins first,
and shows the core's options when one fails.

**A plugin that is not loaded.** An unknown command, option or operation exits 2. To explain the error,
`parameters.inventory` loads the plugins that come with Queuekeeper in a separate process. For a command it records
the first plugin to register the name. For example, Mac desktop supplies `qk devices` and Mobile extends it.
If no plugin supplies the command, the error directs the user to `qk help`. The core keeps no list of plugins' commands or options.

`tests/architecture/test_command_parameters.py` fails when the core defines a parameter that a plugin adds, or one whose
name or help speaks of a platform and is not in its short list of reasons.

### Adding a configuration key

A key a plugin adds to `queuekeeper.json`, at the top level or in a lane, is written in four places, and
`tests/architecture/test_config_keys.py` fails when they disagree:

- **The core's parser** (`config.py`) declares the owner: `PLUGIN_CONFIG_KEYS` for a top-level key, and both
  `LANE_KEYS` and `PLUGIN_LANE_KEYS` for a lane key. `parse` refuses a key whose plugin is not switched on,
  naming the package to list. A key the core itself takes goes in `TOP_LEVEL_KEYS` or `LANE_KEYS` alone.
- **The schema** (`src/python/queuekeeper/queuekeeper.schema.json`) lists it, since an editor loads no plugin. A lane key goes in the
  lane's `properties` and in the `command` form's `propertyNames`.
- **The plugin's `register`** adds its validator to `plugins.CONFIG_KEYS` or `plugins.LANE_KEYS`. Only the declared
  owner registers it. A plugin that needs another's key names that plugin in `REQUIRES`.
- **The test** takes a valid value of the key, with which it parses a project that has the plugin and one that
  does not.

The core and the plugins are released together at one version, so a key reaches a project when the Queuekeeper it
runs has all four: before a project's `queuekeeper.json` uses the key, every Mac needs that release or landed
commit. A project can name the release with
[`queuekeeper.minimum`](user_guide.md#the-release-a-project-needs), which warns an older one. Renaming or removing a key is
[Renaming or retiring a setting](#renaming-or-retiring-a-setting). A plugin in a project's own folder can add a lane
key with no declaration in the core; `parse` accepts it once the command has loaded the plugin.

### Adding to the agent rule and guard

A plugin adds text to the end of the rule `qk agents setup` writes through `plugins.AGENT_RULES`, and refuses an
agent's Bash command through `plugins.AGENT_GUARDS`, which is asked about each simple command's words. The Apple
plugin uses both for a project with a `simulatorPool` (`queuekeeper_apple/agents.py`). The Android plugin adds only a
rule, for a project with an `emulatorPool` (`queuekeeper_android/agents.py`).
Give the text the form of the rule's own groups: a bold label, a blank line and bullets, ending in a newline.
`agent_setup.rule_for` puts a blank line before each.

The hooks and `qk agents` run before the project's plugins load, and the guard runs before every Bash command an
agent gives. So the core declares, in `config.PLUGIN_AGENT_KEYS`, each top-level key whose plugin adds to either,
with a pattern, or `None` when the plugin adds only to the rule. The guard loads the key's owner, about 0.13 s, only when a command matches the pattern and the
project sets the key; every other command costs one search of its text. `agent_hooks.agent_parts` loads that
owner alone, so a project's own broken plugin changes nothing. When the owner does not load, the guard lets the
command through, and `qk agents setup` writes nothing rather than a rule without its part.

### The lane-result record

A test runner says what it ran in a record (`lane_record.py`), so that its wording is no input to
the core. Where a lane has records, their counts and failed tests stand whatever its log says of the
same tests, in the verdict (`cli.judge`), the receipt's `tests`, the count history, a group member's
counts and the summary that ends `qk run`. What the merge queue and `qk queue result` report they
read from that summary. `plugins.REPORT_RESULTS` is unchanged: it only prints a runner's per-test
lines after a lane, and nothing is measured from it.

A record is one JSON file, `lane-results/NAME.json`, in the results folder of one run of one lane
(`QUEUEKEEPER_RESULTS_DIR`), one for each part its producer counts apart, such as a device or a
shard. `qk run` empties that folder before the run and brings it back from another Mac, so the
folder says which run, and which lane of a group, a record belongs to; a nested lane's records come
up into `results/LANE/` of the lane around it with the rest of its results and count there. Each run also gets a
token in `QUEUEKEEPER_RUN_TOKEN`, which the record keeps. When the command ends, a record in the
lane's own `lane-results/` with another run's token, or another group member's, is renamed to
`NAME.json.stale` and not counted.

| Field | Meaning |
|---|---|
| `schema`, `schemaVersion` | `queuekeeper.lane-result` and `1` |
| `producer`, `part` | Who wrote it, and what it covers. Writing the same pair again replaces the record |
| `run` | The run's token, or null when the writer was given none |
| `complete` | Whether every test of the part has its outcome |
| `incompleteBecause` | Why not, in a few words |
| `counts` | `passed`, `failed`, `skipped`, `unmeasured`: each test in exactly one, an expected failure as passed. Required when complete |
| `failures` | `{name, location?}` of failed tests, `location` as `FILE:LINE` |
| `unmeasuredTests` | `{name, reason?}` of tests left unmeasured |
| `artifacts` | `{kind, path}` of the raw files the record was read from, each path relative to the results folder |
| `echoed` | The lines the producer printed that state a count or an outcome the record holds |
| `wholeLane` | True when every count in the lane's log repeats the records |
| `repeats` | The runs of a `--repeat` series the record covers |
| `countedApart` | True when the part selects tests of its own, so that its count is also held to its own history. Absent otherwise |
| `superseded`, `passed` | Set by the core on a nested lane's records, as below |

Counts are per test execution: a test run three times counts three times, so a record of a series
sums every run. Where any record of a lane states `repeats`, every one must. A `--repeat N` run is
a series of N only if the fewest runs any record states, and the log's own series line where there
is one, is N.

**Nested lanes.** A nested lane's records come up into `results/LANE/` of the lane around it and
count there. They decide nothing for that lane, whether a failed test, an unmeasured one, an
incomplete record or one that cannot be read: the nested `qk run` has judged them, and a script may
tolerate its failure. Only the lane's own records, and the lines of its own log, decide its verdict,
so a nested test line reporting `Unmeasured:` that reaches the outer log still counts. The summary
still names nested failures and says a nested record's gap.

A retry replaces what it retried, and a second selection adds to the first. When the same nested lane
runs again, the records of an earlier run that did not pass are marked `superseded` (kept, under
`NAME.superseded-ID.json`), and count, fail and leave unmeasured nothing more; only their `echoed`
lines are still taken out of the outer log. Those of a run that passed stay and count, under
`NAME.passed-ID.json`, so `qk run --here suites -- A` and then `-- B` sum. A run is marked passed
when it concludes with status 0, so one that was killed did not pass, and one still running when
another of the same lane hands up its results is taken as not passed. Other files in `results/LANE/`
stay. A nested lane's `wholeLane` speaks for its own log only: handed up, it becomes the lines of that
log that state a count or an outcome, which are taken out of the outer log once each. `wholeLane` is
read only from the lane's own `results/lane-results/`.

A later field that a reader of version 1 can ignore keeps the version. A change to what a field
means raises it.

**Reading and writing.** `lane_record.write(producer, part, complete=..., counts=..., ...)` checks
and writes a record whole, and returns None outside a lane. `lane_record.read(results)` returns the
valid records and why any other could not be read. `lane_record.measure(log, results)` reads both
together: `counted`, `unmeasured`, `gaps` and `totals`.

**A producer's obligations.**

1. Write the part's record with `complete=False` before the work it reports on starts, and again
   with `complete=True` only once every selected test has an outcome. A producer that is killed or
   stopped between the two leaves the run unmeasured. A run whose collection failed stays
   incomplete, and says why.
2. State every test execution in `counts`, and exit nonzero when one failed: the command's status
   decides a failure. A lane's own record that counts a failure beside its command's exit 0 leaves the
   run unmeasured, so count a test that a retry within the run passed as passed.
3. List in `echoed` each line it printed that states a count or an outcome the record holds,
   exactly as printed. Where it streams a whole tool's output, so that the log's totals are the
   record's, set `wholeLane` instead. A lane holding such a record reads no count from its log, so
   every runner in it must write records. Lines are matched whole, leading and trailing spaces
   aside: a wrapper that prefixes a producer's lines, such as with a time or a device name, defeats
   the match and counts them twice.
4. Translate its own platform's files into the record. Keep them as they are, and name them under
   `artifacts`.
5. Write into the environment's results folder, with the environment's token.

**Precedence.** For each lane, and each member of a group:

| What the results folder holds | What is counted |
|---|---|
| Records | Their counts, plus what the log counts once each `echoed` line is taken out, so that another runner in the same lane still counts. With `wholeLane`, their counts alone |
| No record | The log alone (`lane_results`), with a plugin's per-device results and the failure records: older runs, a tool run directly, and projects with no platform plugin |

A test the log itself reports unmeasured leaves the run unmeasured, record or none.

**Per-device results.** A lane with no record may still hold results that a plugin kept in its
results folder, such as those of `qk apple results keep`, which writes no record, or a run by an older
toolkit. Their layout is the plugin's alone: `plugins.KEPT_COUNTS` readers return their `passed`,
`failed`, `skipped` and `unmeasured` tests, and `qk run`'s summary takes these where they hold more
than the log tells (`plugins.kept_counts`). The Apple plugin's reader is `run_results.counts`. A
project that does not load the plugin that kept the files does not read them: its summary counts
from the log and the failure records alone, and says when it has no counts. A totals line a plugin's runner prints,
such as `qk apple results keep`'s, is read the same way, through `plugins.LOG_TOTALS`. That arises only where
a lane starts Queuekeeper for another project, whose results come up into this one's, since the
commands that keep such files come with the plugin.
`tests/architecture/test_kept_results_layout.py` keeps the layout out of the core.

**Partial evidence.** A run whose command ended 0 is unmeasured (exit 3), never passed, when a
record of the lane's own is incomplete, counts or names an unmeasured or a failed test, or cannot be
read (malformed, over 4 MiB, or another schema version). A failed command stays failed. Each reason
is printed as an `Unmeasured:` line (a test the log already names as `[NAME]` is not said twice), and the summary says `incomplete evidence:`. An unreadable
record counts nothing, and the log is counted beside it. A missing record says nothing: the lane is read from its
log, which is why the incomplete record is written first. A record of another run is as if absent.

**Testing a producer.** `tests/test_support/lane_record_contract.py` holds the contract: mix
`ProducerContract` into a `TestCase` and give `produce(scenario, results, say)`, which drives the
producer on stand-ins. `tests/core/test_lane_record.py` runs it against a synthetic one, and
`tests/apple/test_run_results.py` and `tests/android/test_emulator_tests.py` against the mobile runners.

**Node's test runner.** `node_test_reporter.mjs`, in the package, is a producer written in JavaScript: Node loads
it as a reporter, so it writes the JSON itself and not through `lane_record.write`. Change it with the
schema. `parallel.results_environment` names it to each lane, as `QUEUEKEEPER_NODE_REPORTER`. The core
neither runs Node nor needs it. Each process is a part of its own, and `wholeLane` is set, since Node's spec
reporter prints whatever a test prints. `tests/core/test_node_reporter.py` runs it where the Mac has Node
22.10 or newer, the first to send `test:summary`, and elsewhere checks only that it is shipped and named
(vocaro/queuekeeper#668).

### What tests print

A test prints what it likes into the log, a sample of a runner's line among it, and a log reader
cannot tell that from the runner's own. `qk unittest` therefore takes each process's result from a
report its runner writes from unittest's result object (`parallel.REPORTING`), and prints the
process's output between a pair of lines (`lane_results.marked`):

```text
queuekeeper: printed by tests: begin MARK
...
queuekeeper: printed by tests: end MARK {"ran":3,"skipped":1,"failed":0,"failures":[],"unmeasured":[...]}
```

`MARK` is new for each pair and no test process is given it. Every reader of counts, failed tests and
unmeasured tests (`lane_results`, `lane_report`) takes the JSON of the end line in place of what lies
between. It does the same with what discovery prints and with the reasons quoted after the summary,
which state nothing. The rest of the log is read as usual, so another runner in the same lane still
counts. A log with no whole pair, from an older toolkit or cut off, is read whole, and so is the output
of a process that was stopped or crashed before writing its report.

This is not a [lane-result record](#the-lane-result-record): a Queuekeeper from before this change would
add a record's counts to the same tests read from the log, and a queue worker can run `qk run` from
such a version on a batch whose `qk unittest` is newer. It ignores these lines and reads the log as it
did.

## The merge queue

How the worker in `merge_queue.py` runs a round, settles a failure, pushes and recovers. The user
guide's [Land changes](user_guide.md#land-changes) covers what a project and a session see; read it
first.

### A round

When changing how the worker handles an entry, add a test for each route in the
[merge queue integration tests](../tests/integration), the `test_merge_queue_*.py` modules, whose shared helpers are in
[`queue_parts.py`](../tests/test_support/queue_parts.py) and fixture in [`queue.py`](../tests/test_support/queue.py). Cover a regular batch,
a stacked gate, each half of a bisect, an entry tested alone, and an entry put first with `--front`.

The worker fetches, takes everything waiting, oldest first, cherry-picks each entry onto
`origin/main` in its checkout, and runs, through `qk run`:

1. the preflight lanes, `queue.preflight`;
2. a separate `provision` step, if defined, when the round adds docs checks, changes the
   project's lane configuration, or needs it for gate reuse or explicit queue policy;
3. the docs lanes, when the batch changes documentation beside code;
4. `gate`, or the lanes `queue.lanes` names.

When the round adds `provision` for checkout setup, a failure in that step gives the round no
verdict. The failure report names the exit status and the provision log. If the project selects
`provision` as a check, its result counts like any other selected check.

Settings are read from `origin/main` in the worker's own checkout, never from a working tree; the
lanes' own definitions come from the batch. The submission trial and the worker use
`queue.addOnlyJson` from main to settle independent key additions to a selected JSON object.
Changelog settlement looks at the entry's change across its commits. JSON settlement compares
the three versions for each cherry-pick, preserving existing values and the rest of the
document. The worker checks for conflicting additions even after Git reports a clean cherry-pick.

A project without `queue.preflight` has no preflight
lanes, and no lane runs first because of its name. Where the
checkout has no `scripts/qk`, the worker uses Queuekeeper's own `bin/qk`.
A lane command's bare first word `qk` becomes the selected checkout's `bin/qk` with `--project`
only as the command starts (`config.launched`): in `qk run`, `qk preflight`, and the worker's quick
lanes, preflight runs, carry-over checks and single-test reruns. Receipts and everything that reads
a lane, such as `merge_queue.rerun_command`, keep the configured words. A lane sent to another Mac
therefore names that Mac's checkout. `config.queuekeeper_at` reads Queuekeeper's subcommand in either form.

- **Local gate receipts.** In a regular round, opted-in lanes can use a pass discovered by
  `qk land` in the existing commit receipt store. `gate_reuse` checks that the same receipt is
  still there, compares the landing tree and declared execution inputs, and rechecks the count
  rules. The selected lanes run as usual whenever the worker cannot establish a match. A pass
  reused at a new commit supplies a test-count baseline there, in a separate file beside actual
  runs. The passed verdict and publication marker preserve the source through push recovery.
  [Reusing a passing local gate](user_guide.md#reusing-a-passing-local-gate) describes opt-in.
- **The lanes of the round before** (vocaro/queuekeeper#671). An ordinary round of a project with
  `queue.reuseGate` makes a `gate_reuse.account`: its base, a digest of its commits without their IDs
  and committer times, its entries, and a digest of the Mac, toolchain and lane environment
  (`gate_reuse.conditions`). `Worker.gate` adds each opted-in lane that ran whole here and passed
  (`gate_reuse.lane_pass`), naming its receipt in the commit store by digest. `Worker.no_verdict` writes
  both to `round-passes.json` (`leave_passes`) once it knows that the round had no failure, so a round that
  ends any other way, or a worker that dies, leaves nothing. The next round removes the file as it
  reads it (`Queue.take_round_passes`): after any other round, the ignored files that a later lane reads
  could be another batch's. `gate_reuse.carried` compares the accounts, and `from_round` verifies
  each lane just before its turn, by the same `verified` as a local pass. A reused lane keeps its
  original source when that round gives no verdict either. It is left out of `gateExecution`, and like
  a local pass it supplies a test-count baseline at the landing commit, in the same separate file, which
  names the source and which neither kind of reuse reads as a pass. `prune` keeps the logs these sources name.
  Queuekeeper's own queue cannot match, since its toolkit revision is the commit under test.
- **Short checks skip admission.** The preflight lanes, `qk docs check` and quick checks run in
  the worker's checkout without admission, so seconds of checking never wait behind a whole-host
  gate. One that passes `DOCS_CHECK_LIMIT` (60 s) runs again admitted. `config.quick_check` says
  whether a lane is a quick check (light, one command, a `timeout` within `QUICK_LIMIT`), and
  `Worker.quick_command` applies it to the batch's own lane, so a branch that makes the lane heavy
  is admitted. `qk run` provisions the checkout that
  runs each admitted lane. An ordinary code round needs no separate provision pass in the
  worker checkout, which may be on a different Mac from the gate.
  In a docs-only round, quick checks run directly on the checked-out files. If a documentation
  check needs provisioned inputs, give it its own lane outside `queue.preflight` and name that
  lane for the relevant paths in `queue.unread.paths`. `qk run` provisions its checkout after
  admission.
- **Pushing.** On a pass the worker pushes exactly the commits it tested, each with its own message
  and author, after the pre-push hook (below). A project with `app` then starts
  `qk apple app keep --after-landing` in the background.
- **Timing.** Each landed entry records the gate's wall time (`seconds`), its own work from
  admission to end (`workSeconds`), its wait for admission (`waitSeconds`), and the CPU busy share of
  the Mac it ran on (`cpuBusy`, read every minute after admission, with that Mac's `busyLimit`).
  The gate's budget judges `workSeconds`, leaving out runs whose busy share reached the limit,
  except whole-host gates.
- **Documentation.** A batch whose every path is unread by `queue.unread` runs the docs lanes and
  no gate. The worker keeps docs-only entries out of code batches: queued beside code, they land
  first in a round of their own; while a code batch gates, a docs-only entry can land beside it
  in the `-docs` checkout, polled every `STACK_POLL`, when every changed path carries over.
  A path that names extra checks waits for the gate to settle. A docs-only entry goes ahead of
  an older entry only when they share no path. One that fails its docs lanes ahead of
  older entries may need one of them, so it records them as `waitsFor` and goes back in line
  behind them.
- **Gate lanes by path.** `lanes_of` runs only the gate lanes `config.affected_lanes` selects, by the
  lanes' `inputs` (`config.lane_inputs`, #289): the lanes whose globs match a changed path and the
  lanes that give none. A path no lane's `inputs` name, once every gate lane gives them, is unread
  (`config.unselected`, which `config.unread` includes), so a batch of such paths takes the
  docs-only route in every kind of round, and `main` moving by one carries a pass over, with no
  second mechanism. `skips_by_inputs` tells such a path from a declared document, which alone
  runs the docs lanes beside code (`docs_also`), less those whose tests the gate runs in its own admission
  (`gate_held`, #694), which `Worker.narrow` adds to a narrowed gate. `as_batch` drops `inputs` from a batch's own
  settings. A gate lane group whose lanes give `inputs` has them all as its own
  (`config.lane_inputs`), and `group_members` picks the lanes a batch's paths select
  (`config.selected_members`). `Worker.gate` passes them as the group's arguments,
  `qk run GROUP -- MEMBER...`, which reach another Mac as any lane's arguments do, and
  `parallel.lanes` writes a `not selected` receipt and log for each lane left out, in place of an
  earlier run's, so that `Worker.read_group` and `remote.group_files` find one for every lane.
  Only the batch's own gate passes them: a caller of `Worker.gate` that does not, such as a
  bisect's halves or a stacked gate, runs the whole group. The push records what the batch's
  paths selected as the landing's `partialGate` (`partial_gate`), worked out from the paths so
  that a push that is reconciled or follows a kept verdict records the same, and
  `carried_by_rules` reads a group's chosen lanes, so a move of `main` by a path of a lane left
  out carries the pass over. `Worker.full_run`, which `run` calls between `drain` and `catch_up`,
  is the backstop: for the landings `owed_full_run` finds, those with a `partialGate` that neither
  a full run nor a later landing gated whole on a base holding them has covered, it gates
  `origin/main` with `lanes_of(config)`, no paths, and so every lane. `Queue.note_landed` records
  `fullRun` or `fullRunFailed`, the main it ran on, on those landed entries; a main that failed is
  not run again until it moves. On a failure it first reruns the failed lane, and the lanes after it, on the
  same commit (`rerun_failed_lane`): a pass records `fullRun` and `fullRunIntermittent` (the lane, its
  failing check, both logs) on the entries, emits `fullrun.intermittent` and returns without a search or a hold
  (vocaro/queuekeeper#462). Otherwise it runs the failed lane before the oldest of them and
  at each `landedTip` in turn, says in the hold when every one passes that the failure looks intermittent, and raises a session's `Hold` naming the first that fails. The push recomputes this to
  decide whether `queue.hookCoveredBy`'s lanes ran, and records it as the lanes a carry-over by path
  must avoid.
- **Changelog conflicts.** A conflict made only of whole lines both sides added directly below one
  Markdown heading (or list item) of a `CHANGELOG.md` is settled by keeping both, the new lines
  first. A blank line both sides add around their lines is kept once. One that only a side adds, or
  that parts its own entries, is kept with that side, when every side's lines are list entries
  (vocaro/queuekeeper#633). The commit is listed under `kept` in the entry's record.

**Entries built on one another** (vocaro/queuekeeper#644). `built_on` gives a new entry `heldFrom`:
for each waiting entry it holds a brought commit of, and has commits beyond, the commits they share.
A commit is identified by its ID, or for a replayed entry also by the one `linear` replayed it from
(`sources`), never by its patch or message. `Worker.integrate`, which every round, stacked gate,
bisect probe and submission trial goes through, first asks `lost`: an entry goes on only when each
entry of its `heldFrom` is applied ahead of it, or landed in what it is put on, or an option of
`qk land` put it ahead of a waiting one. `pick` then leaves out the commits held by the entries
applied ahead and by those of `heldFrom` that have landed. A checkout that settles nothing
(`Beside`) makes a lost entry wait instead of sending it back. A refusal carries the entries the
branch was built on (`Refused.built_on`), and `qk land --wait` gives them to `add` again, so that
one that leaves the queue while it waits still counts. During that wait the commit is in no queue, so
`Unqueued` puts "is not queued" in each line `wait_for` and `Follow` print, and ends the wait with a
line that says so again and gives the command to run. `stops_raised` lets it do that for a stop signal
too, and looks first whether the signal came after `add` saved the entry (vocaro/queuekeeper#673).

**The checks before queuing** use the worker's own integration code (`Worker.pick`), so a commit
that conflicts there conflicts in a round. The trial is made after every entry ahead, in the order
rounds land them; a `--front` entry is checked against `origin/main` alone. When both `origin/main`
and an entry ahead changed the files in conflict, a second trial on `origin/main` alone decides which
the refusal names, since `qk land --wait` waits only for entries ahead. The closing-claim check
reads `landing_proofs.CLAIM`: a keyword negated by `not`, `cannot`, `n't`, `never`, `no longer` or
`without` within three words before it in the same clause. The unittest check runs `qk unittest`'s
pre-run checks on the entry's tree with each `qk unittest` queue lane's `-s` and `-p`. Preflight
runs on the replayed entry, on this Mac, unadmitted, and queues the entry anyway when it cannot
make the check: a lane that is not one plain command, a run past 300 s, an exit other than 0 or 1,
or a finding `origin/main` gives too.

**A branch on a rewritten `main`.** Before any other check, and before a merge refresh is replayed,
`add` calls `rewritten_before_queued` (vocaro/queuekeeper#287). `old_copies` reads the tip's
non-merge commits in `origin/main..TIP` and `origin/main`'s in `TIP..origin/main`. A copy is a tip commit
that matches a commit of `main` on author date, committer date and whole message under another ID.
A history rewrite such as `git filter-repo` keeps all three. A rebase, a cherry-pick or the
queue's own replay gives a new committer date, so a branch that still holds commits it landed
earlier is not counted. Patch identity can't tell those cases apart. `REWRITTEN_COPIES` (3) or more
copies raise `Refused` with a `recovery` of `reasonCode` `rewritten-main`, `action` `rebase`, retryable,
and `git rebase --onto origin/main NEWEST [REF]`. NEWEST is the newest copy in topological order,
so the rebase moves only the commits after it. Non-copies before it, which `main` has in no form,
are listed, up to `REWRITTEN_LISTED`. The two `log` reads are metadata only, with no diffs, and the
second is short for any branch cut from a recent `main`.

**Commits that already landed.** `add` calls `already_landed` (vocaro/queuekeeper#352) for the
tip's non-merge commits that `origin/main` lacks by ID but holds as an equal patch, the ones
`git rev-list --cherry-pick --right-only origin/main...TIP` leaves out, as `git rebase` does. A
branch kept after its landing holds them under their old IDs, since the queue's replay gave them
new ones, and replaying one can conflict with a later landed commit that changed the same lines.
When there are any, `add` replays the rest with `linear`, as for a merge refresh, queues that
replay and records the branch's tip as `replays`. `linear` leaves out the same commits for a merge
refresh too. A replay that conflicts raises `Refused` with `reasonCode` `already-landed`,
`action` `rebase`, retryable, and `git rebase --onto origin/main NEWEST [REF]` when the landed
commits are the branch's oldest, else `git rebase origin/main [REF]`. A commit the queue landed by
settling a conflict has another patch, so it is not left out.

`add` first looks for an unfinished entry whose `tip` or `replays` is the submitted commit, and
follows it with no replay (vocaro/queuekeeper#688). A replay onto a newer `main` is another commit, which
would replace the entry, or it can conflict where the round settles the conflict, as in a changelog.

**A project's first landing** reads the entry's `queuekeeper.json`, and the batch's in a round,
only while `origin/main` has none that names lanes. The settings that loosen checking
(`hookCoveredBy`, `unread`, `preflight`, `fullRun`, `addOnlyJson`, and each lane's `inputs`) count only
from `main` even then.

**A `main` whose configuration does not parse.** `add` reads `origin/main`'s file through
`main_config`. When `parse` refuses it, `behind_main_config` first checks whether the tip is behind:
`origin/main` is not its ancestor, `queuekeeper.json` differs between the fork point and
`origin/main`, and the fork point's copy parses. If so, it raises `Refused` with a `recovery` of
`reasonCode` `behind-main`, `action` `rebase`, `retryable` true and `git rebase origin/main`.
`qk land --json` reports that recovery in place of the generic one (vocaro/queuekeeper#279).
Otherwise, when the tip's own file parses, it gates the landing through `as_batch`, as for a first
landing. When it doesn't, the error names `origin/main`'s file as the fault. In a round,
`Worker.settings` does the same: when `judged` holds on `main`'s file, it reads the batch's through
`as_batch`, or raises the original hold when the batch's doesn't read either
(vocaro/queuekeeper#295).

**A repository with no `main`.** `fetch_main` lets the fetch fail with git's "couldn't find remote
ref" (`NO_MAIN`), deletes any stale `origin/main`, and returns False. `add` then reads the tip's
own configuration (`first_config`), records `base` as `None` with every commit to the tip, skips
the trial integration and the preflight lanes, and refuses `--no-gate` and any second entry
(`Refused.waits_for` names the first). The worker's round hands the oldest entry to
`Worker.first_landing`, which makes its checkout at the tip, gates it alone on its lanes for every
path in its tree, and on a pass runs the pre-push hook with the all-zero old value and pushes with
`--force-with-lease=refs/heads/main:`. A lease refused because `main` now exists queues the entry
again, and the next round integrates it as any entry.

### A lane stopped in a worker's checkout

`reset` keeps ignored files between rounds, so a lane stopped part way (`Worker.gate`: withdrawn, canceled,
timed out, ended by a signal, or recorded as running when the next gate starts, which means the worker ended)
can leave one half written. `stopped_lane` keeps `.build/queuekeeper/stopped-lanes.json` per checkout: the
running lane, and the stops (lane, start, stop, how) until a gate that ran every stopped lane passes. A verdict
failure from a lane run here, with stops recorded, goes to `Worker.set_aside_for`, which moves the ignored files
with a modification time inside a stop's window (from the end of the provision step's log, when it ran inside
the window) to `.build/queuekeeper/set-aside/STAMP/`, never under `.build/queuekeeper` or through a symlink, keeps
the newest `KEPT` folders, and puts the lane back at the front of the gate once. `Worker.stopped_note` carries
the sentence a rejection adds (`rejection_facts`) when the rerun fails too; `reran_after_stop` says a pass in the
log and in the entries' `stoppedLane` field (vocaro/queuekeeper#438).

### The Queuekeeper a worker runs

Each project's queue has one folder beside the main checkouts, outside every repository:

```
~/Development/queuekeeper-workers/NAME/NAME          the worker's checkout of the project
~/Development/queuekeeper-workers/NAME/NAME-beside   a bisect's newer half, or a stacked gate
~/Development/queuekeeper-workers/NAME/NAME-docs     docs-only entries beside a code gate
~/Development/queuekeeper-workers/NAME/TOOLKIT       its own copy of Queuekeeper
```

`TOOLKIT` is named as Queuekeeper's own checkout is, so a project file that names Queuekeeper by a
relative path finds the copy unchanged. The checkouts are locked against sweeps and keep ignored
inputs a provisioning lane made. Older `../NAME-queue` checkouts move here by themselves.

- **Each round, the copy moves to Queuekeeper's `origin/main`**, and the lanes, the pre-push hook
  and the carry-over checks run with `QUEUEKEEPER_ROOT` naming it. A landed Queuekeeper commit so
  reaches every project's next round; a lagging shared checkout reaches none. A `QUEUEKEEPER_ROOT`
  set where the worker started is left alone.
- **A worker's lanes meet a supported `python3` whatever shell started it.** The worker takes its
  `PATH` from the process that started it, and a lane's bare `python3` finds the first one there:
  a Codex shell's login `PATH` found Xcode's 3.9.6, so entries came back before a test ran
  (vocaro/queuekeeper#441). `merge_queue.environment` leaves a `PATH` whose `python3` is 3.14 or
  newer, or in an activated virtual environment, as it is, so a person's own choice stands. Otherwise it puts first a folder
  (`queuekeeper-python-UID` in the temporary folder) whose `python3` links to the first later
  `python3` on the `PATH` that is supported, else to the interpreter running the worker, which
  may be a `python3.14` with no `python3` beside it. Gates, preflights, hooks and the worker's
  own moves use it. If none can be had, the round holds for a session, naming the `python3`, before
  it touches an entry. Commands that name a Python by path, and the copy the installed `qk`
  starts with a fixed Python, are unchanged. A lane offloaded to another Mac runs under that Mac's
  `PATH`, which `qk remote check` tests for a supported `python3`.
  The host program there starts under whichever `python3` that login shell found, so
  `offload_host.supported_python` picks the interpreter for its device setup and its `qk`: the
  process's own when 3.14 or newer, else the first later `python3` on the `PATH` or in Homebrew's folders;
  with none, the device setup is refused naming the interpreter and that a retry cannot help
  (vocaro/queuekeeper#534). Which `PATH` the login shell had in a refused dispatch was not recorded; the
  intermittence is inferred to be a `PATH` that differs between shells.
- **A lane `qk run` starts from a session's shell** takes its `PATH` from that shell, not the
  interpreter `qk` runs under: from a Codex Desktop shell a direct gate met `/usr/bin/python3`, 3.9.6,
  and exited 2 on a failed import (vocaro/queuekeeper#604). `cli.lane_path` puts the folder
  `merge_queue.lane_python` gives a worker first on the `PATH` of a lane this Mac runs, only when the
  `python3` found first is Apple's (`cli.APPLE_PYTHON`) and older than 3.14. It is narrower than the
  worker's rule, which replaces any old `python3` outside an activated virtual environment: a direct
  run leaves every other one, which someone installed or selected. It applies on whichever Mac runs
  the lane, to the `PATH` the lane would get, its `toolchains` paths included, and not to `qk admit`.
- **The copy the installed `qk` chose is no such setting.** `copies.explicit` tells it by
  `QUEUEKEEPER_COPY`, which names the same folder, and a worker started from one follows
  `origin/main` ([The copy `qk` runs](#the-copy-qk-runs)).
- **A Queuekeeper installed from a release stays on it.** When Queuekeeper's main checkout is
  detached at a release tag such as `v1.1.0` (`git_state.release`), a project's worker moves its
  copy to that tag's commit instead, without fetching, and follows the owner to the next tag they
  check out. The toolkit's own queue always follows `origin/main`. Another Mac's own checkout at a
  release tag is left there, as state `release`, which `qk doctor` does not report
  ([#351](https://github.com/vocaro/queuekeeper/issues/351)). A release that Homebrew installed is
  followed in the same way ([a release from a package manager](#a-release-from-a-package-manager)).
- **A fresh worker avoids an unlanded shared checkout.** A session's `qk land`, `qk queue wait` or
  `qk queue resume` starts the worker from the Queuekeeper that session loaded, unless that is a
  main checkout with uncommitted changes or off `main`. Then it starts from the queue's `TOOLKIT`
  copy, when that copy is clean and its commit imports the worker, and `worker.log` says
  `starting the worker from its copy of the toolkit`. With no usable copy, as before a queue's
  first round, the log says why and the loaded Queuekeeper is used. A `QUEUEKEEPER_ROOT` set where
  the session runs stands.
- **The signed launcher starts from the copy by default.** The LaunchAgent that
  `qk queue launcher-plist` makes without `--toolkit-root` runs `LAUNCHER_SCRIPT`
  (`Queue.launcher_command`), which imports nothing of Queuekeeper's. At each start it uses the
  `TOOLKIT` copy when the copy is a clean checkout of the shared checkout's repository and imports
  the worker, and otherwise the shared checkout, as before a queue's first round. It writes the
  choice to `launcher-toolkit` in the queue's folder and says it in `worker.log` only when it
  changes, since the agent runs every two minutes. It then replaces itself with the worker's own
  command, so the worker's arguments name only the toolkit it runs from and a worker on the copy
  never holds back the shared checkout. Given `--which` last, the script prints its choice as JSON
  instead: `Queue.launcher_loads` asks the installed plist's own command so, and
  `qk queue launcher-plist` and `qk queue doctor` say what it found. A plist pinned by
  `--toolkit-root` keeps its path, and one made before this default keeps naming the shared
  checkout until it is made again (vocaro/queuekeeper#179). A hand-run `scripts/qk` is unchanged.
- **The worker follows its copy.** A worker whose code came from another commit restarts from the
  copy, with the same arguments and bisect, before touching any entry, so an old worker never
  refuses a setting the new code accepts. Queuekeeper's own worker puts the move off for one round
  when it keeps a stacked gate: the landing that made the stack adoptable is the commit it would move
  to, and the new process would throw the stack away. No lane of Queuekeeper's own reads the copy, and
  the stack ran on that landing's tip, so the old worker settles the stack, stacks nothing on it, and
  moves in the next round. A project's lanes do read its copy, so its stack is thrown away first.
- **It never moves to a commit that could leave the queue without a worker.** It first imports the
  worker's code from that commit in a separate process, and records the commit as `moved` until a
  worker started there finishes a round. A commit that does not import, or on which a moved worker
  died or held first, is not moved to, and the log says `staying on the toolkit at COMMIT`. A
  broken commit pushed by hand is then fixed through Queuekeeper's own queue like any other.
- **A worker whose session ended exits.** macOS denies such a worker the local network. While
  another Mac is configured, the worker checks before each round, and a lane's `qk run` exiting 69
  finds it too; either way the worker exits holding nothing, and the next `qk land`,
  `qk queue wait` or `qk queue resume` starts another.

#### The copy `qk` runs

Many sessions' commands once kept the shared checkout behind for hours, since it moves only while
nothing runs from it ([#179](https://github.com/vocaro/queuekeeper/issues/179)). So while the
installed checkout is on `main`, the `qk` that `tools/install-checkout.py` writes runs from a copy
of a landed commit, a pinned checkout (`offload_host.pinned_checkout`) that nothing moves:

- **Choosing.** The command starts in the copy that the link `queuekeeper-pins/queuekeeper/current`
  names, and sets `QUEUEKEEPER_INSTALLED`. That copy's `bin/qk` reads the checkout's
  `origin/main`, makes a copy of a commit that has none (`copies.newest`), moves the link once the
  copy imports, and hands over to it. While another process makes the copy, or when the commit does
  not import (`COMMIT.failed`), the copy before is used.
- **What it starts.** `QUEUEKEEPER_ROOT` names the copy, as a project's hooks require, and
  `QUEUEKEEPER_COPY` names it again to say that no person chose it. A `bin/qk`, or Queuekeeper's own
  `scripts/qk`, run by its path in another checkout drops both and runs its own checkout.
- **Staying up.** A process that restarts itself, such as the dashboard's server, watches the link
  (`restartable.head`) and chooses again when it restarts.
- **Project launchers.** A refreshed `scripts/qk` without `QUEUEKEEPER_ROOT` enters the same landed copy's
  `bin/qk` before importing the shared checkout, when the copy exists and the shared checkout is on `main`.
  An older copied launcher needs refreshing or replacing with the installed command.
- **Python imports.** `tools/install-checkout.py` registers a small user-site import finder when it
  installs the main checkout. A Python process that needs the registration selects a validated
  landed copy on its first package or plugin import, using the existing copy selector if `origin/main`
  moved. The finder resolves every component from that copy's manifest and holds a shared lock on
  the copy's ready file until the interpreter exits. Pin reclamation checks the lock, including when
  a process has no command-line or working-directory reference to the copy. Existing import paths
  take precedence, so a worker's explicit checkout still stands. Run `tools/install-checkout.py` once
  more for each interpreter with the old `.pth`; running it from a copy installs the checkout the copy is of.
- **Signed launchers.** A plist from before the queue-copy selector still starts from the shared
  checkout until remade.

#### A release from a package manager

Homebrew installs a release as a folder of files with no Git history, and the rest of Queuekeeper
expects a checkout ([#679](https://github.com/vocaro/queuekeeper/issues/679)). Running from that
folder breaks in three ways. Homebrew's prefix is itself a Git repository, so Git commands run in the
folder answer with Homebrew's commits: a queue's toolkit copy became a checkout of Homebrew, and every
entry was sent back. A dispatch to another Mac has no commit to send. And an upgrade deletes the folder
under a worker or lane that is running from it.

So `queuekeeper.packaged` turns each installed release into the checkout everything else expects:

- **The marker.** The formula writes `queuekeeper-install.json` beside the files, with the path that
  always names the installed version (Homebrew's `opt` folder) and the command that updates it. A
  `bin/qk` with that file beside it is the installed command. It never runs its own folder: it hands
  over to a copy, or exits 70 when it can make none.
- **The store.** The command commits the files into
  `~/Library/Application Support/queuekeeper/installed/queuekeeper`, a repository of the account's own
  with no files checked out. Its HEAD is detached at the release's tag, which is what
  `git_state.release` reads, and its `origin` is Queuekeeper's public repository, which dispatch sends
  to other Macs. The author and date are fixed and no Git configuration is read, so two Macs with the
  same release name the same commit. The commit is not the release's own commit on `main`, whose
  history the archive lacks.
- **The copy.** `copies.newest` makes the usual pinned copy of that commit and moves the link
  `queuekeeper-pins/queuekeeper/installed` to it. The link is separate from a checkout's `current`, so
  both kinds of install can be on one Mac.
- **An upgrade.** A command compares the folder's path, inode and change time with the store's record,
  and commits the new release when they differ. A worker does the same before each round
  (`packaged.refresh`), so it follows an upgrade that no command has seen yet and then moves as it does
  for a checkout's next tag. If the folder is being replaced, or is gone, the worker keeps the release
  it has.
- **What must ship.** The formula leaves out the tests, tools and pictures. It keeps `.gitignore`,
  without which the bytecode in a copy counts as a change and every dispatch sends a snapshot.

To try the formula before there is a release, run
[`tools/release.py try`](#trying-a-release-with-homebrew). To keep the install and work with it, give
`tools/release.py formula` a local archive with `--archive`, and install the result from a tap made with
`brew tap-new` in a Homebrew prefix of its own. Keep that prefix out of `/tmp`: Homebrew's build sandbox can write there, and refuses to build when
it could change `brew` itself.

**The shared checkout follows each Queuekeeper landing.** After each push, Queuekeeper's own worker
fast-forwards `~/Development/queuekeeper` to `origin/main`, without hooks, only when that checkout
is on `main`, clean, behind, holds no commit of its own (a commit made there and since landed is
found by `git cherry` and passed with `git reset --keep`), and no process started from it still
runs. Sessions under `.claude/worktrees/`, Git's own directory, an open directory that holds one of them
(`.claude`, as the `git fsmonitor--daemon` of a session's worktree keeps open with `.claude/worktrees`,
the worktree and the checkout's root; `disk.runners`, vocaro/queuekeeper#538), the signed launcher, and processes
registered in `queuekeeper-restartable/PID.json` (such as `qk dashboard`, which execs the new code when
HEAD moves, and the Apple plugin's `xcodebuild` and `swift` wrappers while their build runs, having
loaded all they run until it ends) do not count, nor does a shell that started such a process and
waits on it, by its arguments, as a session's background `bin/qk dashboard` leaves one (`waiting_shells`).
A checkout left only for running processes is retried every 30 seconds
while nothing waits, and `qk queue status` and `qk queue doctor` name up to five holders. A checkout
left for any other reason is a person's to settle; a session never stashes, resets or edits it to
make it follow. Each time the follow leaves the checkout behind `origin/main`, for any reason,
`Worker.record_left` writes `queuekeeper-queue/shared-checkout.json`: the cause (`changes`,
`branch`, `commits`, `running`, `unknown` or `other`), the reason, up to three changed paths,
how many commits behind, since when and over how many landings. A follow that moves the checkout,
or finds it not behind, removes the record. `Queue.left_behind` reads the record for
`qk queue status` (its `sharedCheckout` field) and `qk queue doctor`, counting the commits and the
changed paths again and dropping a record whose checkout has since reached `origin/main`, as after
a fast-forward by hand. Doctor reports a checkout a person must settle as a finding and one held
only by running processes as a note (vocaro/queuekeeper#357). The clean check (`changed_paths`)
drops untracked session worktrees under `.claude/worktrees/`, which Git lists where that folder is
not ignored. Every queue follows unless its main sets `queue.followLandings` to false (`Worker.follows`, the owner's
decision on vocaro/queuekeeper#159). A queue that does not follow never runs the
follow, so after each landing `Worker.unfollowed` writes the same record with cause `unfollowed`
while its main checkout is on `main` and behind, and removes it otherwise; doctor gives it as a
note (vocaro/queuekeeper#159). Nothing here holds the queue, and
none of it keeps the queue from reading idle: while `Worker.catch_up` retries, the round's account marks `catchingUp`, and `reading` counts a live worker
so marked as idle when no entry waits, since nothing is left to test or push and the holder can be
another project's worker for as long as its gates take (vocaro/queuekeeper#285).

Once a push is confirmed, `Worker.settle_pushed` requests postflight for its exact head before
settling the batch's entries. `postflight.py` writes each wanted revision to `postflight.json`
under `postflight.state.lock` and spawns a detached runner. The runner claims an attempt under
the state lock and creates a fresh detached worktree at that revision under the queue's
`postflight-checkouts` folder. It runs the pinned worktree's launcher as
`qk run --here LANE`, with local admission. It holds `postflight.lock`, inherited by its
admitted child so a new runner cannot overlap a child that survived its parent. A new runner
recovers an interrupted attempt and takes the newest wanted revision. The worker's startup,
including its idle launcher check, restarts pending work. `qk queue postflight-retry LANE`
requests another attempt of a failed latest revision. Each attempt has a distinct log and
worktree. A clean worktree with no generated files is removed without force after the attempt.

`qk queue status` reports the durable requests and attempts via `postflight.snapshot` and
`words`. Postflight is separate from follow and cannot hold or fail the landing.

### Narrowing a gate by a function map

A `qk unittest` lane with `testMap` records a map in each whole passing run and lets a later gate run only the
classes a batch reaches (vocaro/queuekeeper#378). The user guide's [Test classes chosen by a function
map](user_guide.md#test-classes-chosen-by-a-function-map) is what a project sees. The parts:

- **`function_recorder.py` records.** `qk unittest --record-map` (`parallel.recording`) makes a temporary folder
  and puts `QUEUEKEEPER_FUNCTION_MAP` (the folder), `_ROOT` (the checkout) and `QUEUEKEEPER_FUNCTION_RECORDER` (the
  file) in its environment. Each test process runs the file first (`SHARD`), which starts a `sys.monitoring` tool
  on `PY_START`, an audit hook for `open`, `os.listdir` and `os.scandir`, and patches `TestCase.run` and
  the suite's class and module fixtures to say which class runs. The tool disables itself at each place and
  restarts when the class changes, so a function costs one callback per class. The process puts the folder
  first on `PYTHONPATH`, where a `sitecustomize.py` starts the same recorder in every Python process a
  test starts, which records for the class named by `QUEUEKEEPER_FUNCTION_MAP_CLASS`. The file loads by path, never as
  `queuekeeper.function_recorder`, since the tree under test may hold its own copy of the package.
- **What it cannot see marks the class opaque**, and `function_map.choose` always runs such a class: an
  audit event that starts a Python child with `-I`, `-E` or `-S`, or an environment without the variables; a
  fork; a child that died before it wrote its record (its `live-` marker remains); and an interpreter with no
  `sys.monitoring`. A non-Python child (`git`, a shell script) cannot be seen at all.
- **`function_map.aggregate` makes the map** from the records: functions and paths are tables, each class
  holds indexes. Work done before any test (importing modules) is every class of its process's, and
  what a class's children did is its own. `write` and `read` are gzip JSON; `keep` files it as
  `queuekeeper/test-maps/LANE/COMMIT.json.gz` under the repository's Git directory and keeps four.
- **`function_map.choose` selects.** It diffs the map's commit against the batch's head, maps each changed line
  to its function by `ast` on the old side (a deleted or changed line) and the new side (an added line), by the
  qualified name `co_qualname` gives, and takes the classes that entered it. A line outside any function
  body is module-level: it takes the classes whose process loaded the file. Any path it cannot attribute
  raises `Whole`, which `Worker.narrow` turns into a log line, a whole lane and `wholeGate` on each entry's
  record. For changes that reach every class its message names the causes that reached the most
  (`Reach.most`). Its `arguments` add `--require-imports` to the names. Without it a run by name passes over
  other modules that cannot be imported (vocaro/queuekeeper#730), and a change can break a module's import
  without reaching a class of it, as when it removes a function that the module imports and no test enters.
- **`Worker.narrow` and `Worker.gate`.** The round asks `narrow` for each lane of main's settings that sets
  `testMap`, never a bisect's, and passes the names to `gate` as `narrowed`, which runs
  `qk run LANE -- NAME... --require-imports` as a lane group's members do, so `whole` is false for
  that run and nothing a narrowed run does counts as the lane's whole one. It records `self.narrowed`; `pushing` adds it to `partialGate.tests`, which the
  full run on `main` reads as any `partialGate`. A whole pass of the lane keeps the map it wrote, from the
  dispatch's results when another Mac ran it.
- **Why a class, not a test, and how stale.** A map names classes, since `--split class` is a unit that
  runs in a process. The limit on how far behind a map may be bounds how much a diff from it can name, and
  each full run refreshes it.

#### A recorder for another language

The map is not Python's alone (vocaro/queuekeeper#491). A lane whose command is not `qk unittest` records
through a `plugins.Recorder` that its plugin appends to `plugins.TEST_RECORDERS`. The core's own
`function_map.PythonRecorder` comes first; after it, the first recorder whose `records(lane)` says yes is the
lane's. Only a lane that sets `testMap` is asked. A recorder has four methods, all optional but `records`:

- `records(lane)`: whether this recorder records a whole run of `lane`, by its command.
- `arguments(lane, results)`: words `qk run` adds to the end of the lane's command for a whole run, such as
  `-enableCodeCoverage YES`. `results` is the run's results folder, where the run may leave raw output.
- `environment(lane, results)`: variables added to the command's environment.
- `read(lane, results)`: called once the command exits 0, in the same process that ran it (`qk run` on the Mac that
  ran the lane). It returns what the run recorded, per test class, or `None`:

  ```python
  {"MyTests.CacheTests": {
      "functions": [["Sources/Cache.swift", "Cache.evict()", 41, 58]],  # path, name, first and last line, from 1
      "files": ["Tests/Fixtures/a.json"],   # optional: files the class opened, relative to the checkout
      "dirs": ["Tests/Fixtures"],           # optional: folders it listed
      "modules": [],                        # optional: files loaded as modules, which only Python has
      "opaque": False}}                     # true if the class could not be traced: it always runs
  ```

  The lines are those of the function in the file *at the run's commit*, first and last inclusive, as the
  language's own tooling gives them (`llvm-cov export` for Swift). A function a class entered is listed once for
  it, however often it ran. A recorder raises `ValueError` for output it cannot read. A class with no
  entry is not in the map, and a test module the map has no class of runs whole.

The core checks the shape (`function_map.normalize`) and writes `results/test-map.json.gz`
(`function_map.collect`); nothing is written, and the lane's gate stays whole, when `read` raises, returns nothing
or returns anything that is not that shape. A whole passing run then keeps the map by commit as Python's does, and
a map a lane brings back from another Mac is kept the same way.

The map holds `functions` as `[path, name]` pairs and a parallel `ranges` list of `[first, last]` (or `null`).
A map from before ranges has no `ranges`, and older code that reads a map with them ignores them, so the map's
`version` stays 1. How selection reads it is by file:

- **A Python file** is placed by `ast` as before, by name; its ranges are recorded but not read.
- **Any other file** a class entered a function of is placed by range (`Reach.source`). A change whose lines lie
  strictly inside every recorded function they touch (an insertion between two lines of one counts as inside) reaches
  the classes that entered those functions. Anything else, a line outside every range, a function's first or last
  line, a change spanning an end, a deleted file, or a map with no ranges for the file, reaches every class that
  entered anything in that file. A changed file no class entered anything in, and nothing read as data, runs the
  whole lane, as does a file of a path `queue.unread` does not take. There is no parser: a blank line or a comment
  inside a function reaches it.

The Android plugin's recorder (`queuekeeper_android.coverage.Recorder`, vocaro/queuekeeper#492) is one: it records a
lane that runs `qk android emulator-tests`, adds `--record-coverage FOLDER`, and in `read` runs JaCoCo's command line
(`QUEUEKEEPER_JACOCO_CLI`) on each class's execution file. The report names the covered methods but not where they
end, so each method's lines come from its class file's `LineNumberTable` (`parse_class`) and, for inlined Kotlin, its
SMAP (`Smap`). Files are found by package folder and name among `git ls-files`; a file found twice or a class file that
cannot be read makes the class opaque. Resources, the manifest and Gradle files need no code: no class reads them, so
`Reach.data` raises `Whole`.

The same recorder accepts `qk android gradle-tests` for a JVM `Test` task. `gradle_tests` uses an init script to
obtain the whole run's class census and compiled class files, then invokes the task separately for each class with
JaCoCo. A per-class receipt must match the census before its execution data is used. Class directories and local
classpath jars supply line tables. The JaCoCo agent runs with `includeNoLocationClasses`, because Robolectric's
class loader defines the app's classes with no code source. Without it a Robolectric class's coverage held no app
class, or, with a test runner of the project's own, only that runner, which left the class traced by functions it
did not test and so could leave it out of a gate that changed what it tests (vocaro/queuekeeper#634). Coverage whose
class IDs do not match the compiled files makes the unit opaque. The narrowed invocation uses exclusions in Gradle's
test filter.

A lane's gate narrows by `function_map.choose_recorded`, which `Worker.narrow` calls for a `testMap` lane whose
command is not `qk unittest` and that a plugin's recorder records. It places the batch's changes by `Reach` with
`python=False` (a `.py` file is a file like any other) and `runs_whole=recorder.runs_whole`, and it names no tests to
run: it returns the classes to run and the other classes of the map (`skip`), and the words
`recorder.selection(lane, run, skip)` gives the lane go after `qk run LANE --`. The default gives the class names, as
Python's do. A class the map has none of is in neither list, so a recorder's selection must leave out only the
classes it is given: that is how a new class, or one the recorder cannot see, still runs. Two more methods follow:

- `runs_whole(path)`: a path the lane's build reads whole, which no range places (a manifest, a project file).
- `selection(lane, run, skip)`: described above.

**Simulator recording** (`queuekeeper_apple.simulators.recording`) builds with Xcode coverage enabled. On the
first device the runner enumerates tests and invokes each unit separately, keeping the usual test outcomes.
Before removing that invocation's derived data it reads Xcode's coverage report for its product paths and
exports the profile with `llvm-cov`. A missing or unreadable profile makes its unit opaque; an unavailable
listing runs the device whole without recording. The map uses Xcode's `Target/Class` names, which selection
passes as `--skip-class`. The runner forwards these as `-skip-testing` to every device. Shards, repeat series,
VoiceOver and explicitly filtered lanes run whole.

**The Apple plugin's recorder** (`queuekeeper_apple/map_recorder.py`) records a `qk apple xctest` lane. `qk apple xctest
--record-map DIR` (`xctest_shards.profiled`) builds with `-profile-generate -profile-coverage-mapping` in
`.build/queuekeeper/recording`, runs each unit in a process of its own under `env LLVM_PROFILE_FILE=DIR/UNIT.profraw`
and writes `DIR/manifest.json` (unit, profile, test bundle binary, package). A unit is an XCTest class
(`xcrun xctest`), a Swift Testing suite (`swift test --skip-build --disable-xctest --no-parallel --filter ^Module.Suite/`)
or a Swift Testing function outside a suite (by itself, as `swift test list` names it, `Module.function()`); `unit()`
is the one rule for all three. A `swift test` starts other processes that inherit the profile's name, so a
suite's is `UNIT-%p.profraw` and `read` merges every file that matches. The binary is the test bundle's for the
unit's module, which holds the code Swift Testing runs too. `read` runs `llvm-profdata merge` and
`llvm-cov export` for each class, four at a time, and keeps the functions with a nonzero count whose file is in the
checkout and outside `.build`, with the first and last line of their code regions. A class whose process left no
profile is opaque. Its selection is `--skip-class Module.Name` for each unit the batch does not reach; `planned`
leaves a skipped class out of the shards, and a skipped suite or function out of the Swift Testing run by `--skip`
(or the shards, with `--split-swift-testing`), named by the same prefixes `swift_testing_filters` makes. One unit
per process makes an observer inside the tests, which the project would have to carry, unnecessary.

### Gates beside each other

**A bisect's two halves can gate at once.** The older half is offered as any gate is. Once a Mac
admits its final lane, the newer half waits for admission in the `-beside` checkout using the other
Macs. Once the older half ends with a verdict, its Mac becomes eligible within the same admission
wait. The newer lane offers to one Mac at a time. It can try another after a dispatch-specific
confirmation that the earlier offer was declined before the lane started. If the remote launch's
result is unknown, the offer is unmeasured and retained for recovery. A lane that started keeps
running through a change in eligibility. When the older half ends without a verdict, the newer
half stops looking for a Mac between offers. Whichever half passes lands. When both fail, the
older is bisected first.

**When both halves pass,** no entry fails alone: the entries fail together. A half counts as
passed when its failed tests all pass alone on rerun, as a batch with flakes does; the newer half's
failed tests are rerun before either half lands, so a flake in one half does not hide the
interaction. `Worker.together` gates the whole set again in the `-beside` checkout, since `main`
may have moved, then subsets of it, keeping each subset's verdict (`Joint`). `fewest` drops runs of
entries while the rest still fail, halves first (whose verdicts the bisect already has) and single
entries last, so every entry left is needed; each one left is then gated alone, two at a time, one
in the worker's checkout and one in `-beside` on another Mac, as the halves are. One that fails
alone comes back alone. Otherwise each comes back with `conflictWith`, the other entries' IDs,
commits and `state` (`failed`), and the rest gate again. A subset that fails counts only once a
rerun of its failed tests alone fails again (`Probe.confirm`); one whose failed tests all pass alone
counts as no proof, as does one that does not apply to `main` by itself, so their entries stay. A
probe with no verdict ends the search as any such gate ends a round, and the next round gates the
halves again. The search's gates and wall time go in the round's account (`together`) and a
`round.together` event. A half that passed by flakes does not land when the search runs, so its
flakes are recorded only once the round knows whether it does (`Worker.hold_flakes`,
`Worker.release`): their `outcome` then says what the search did, and `test.flaky` has `landed`
false (vocaro/queuekeeper#302).

**When a bisect gates one half at a time,** a passing older half lands at once, so a newer entry
that breaks only with it fails alone on a `main` that holds it. The worker remembers what the bisect
landed and the `main` before it. When it gates an entry alone with such landings under it, it also
gates the entry on that earlier `main`, in the `-beside` checkout on another Mac once a Mac has
admitted the entry's own final lane (`Beforehand`), as a bisect's halves gate. A pass of the entry
cancels that probe, whose lane `Worker.gate` records as `canceled`, as it does a thrown-away
stacked gate's: in the entry's `logs` and the `gate.ended` event, not as unmeasured. A failure
waits for it (`Worker.partners_landed`); if the entry passes on the earlier `main`, `fewest` finds the landed entries it fails with, and it comes back naming them in
`conflictWith` with `state` `landed`, to rebase onto `origin/main`. With another Mac free the check
costs Mac time, not wall time; when no other Mac can start it, or a lane runs only on this Mac, the
probe gates after the entry fails, and several landed entries cost more gates to search. The search
follows mergetrain's `minimize_joint_failure` (MIT; see `THIRD_PARTY_NOTICES.md`). The newer half
goes behind the older if no other Mac admits it within the usual wait, a lane must run on this Mac,
the round is docs-only, ungated or `--front`, or a newer entry applies only on top of an older one.

**Stacked gates.** While a batch gates, the worker looks every `STACK_POLL` (30 s) for entries
behind it, and once the batch's last lane is admitted, gates them stacked on the batch's tip in the
`-beside` checkout, on another Mac, where it waits for admission as any gate does: with the batch
on this Mac, `qk run --offload-wait` sends each lane to another Mac to wait in its queue. The batch's push makes the stack's base `origin/main`, so the
next round adopts it. Anything else throws it away and requeues its entries: the batch fails, gives
no verdict or lands at another commit; the stack gives no verdict; an entry is removed or put
first; `main`'s lanes change; the queue holds; or the worker stops or moves (except the move
Queuekeeper's own worker puts off, above). Before it integrates
a stack, the worker reads the capacity of each Mac the stack may go to, every Mac but the batch's,
and judges it for the stack's final lane by the test placement uses before it offers a lane
(`remote.spare`): a free slot, the CPU under the Mac's heavy busy limit while admitted work runs
there, a settled Mac and normal memory pressure. When none has room, it starts nothing, says so
once, and waits two minutes before looking again: most stacks used to integrate, mark their entries
testing, and wait only to be declined. A check of the CPU alone still let stacks through to a Mac
already running other work, which admission then declined. A reading can still be a minute old when
the final lane asks. With one try at another Mac and no wait (`--offload-only`), a stack kept off
this Mac was declined then, so it waits there instead.
When no Mac admits a stack's next lane, the worker waits two minutes before trying another. A stack settles nothing: an
entry that conflicts with the batch below waits for its own round.

When a project declares inputs for every gate lane (#4), the worker can divide entries already waiting into an
older prefix and a newer suffix. Their changed paths and selected gate lanes, including members of a parallel lane
group, must be disjoint. Both must fit on this Mac and on another Mac when the worker checks capacity. The suffix
uses the same stacked gate on the prefix's tip as entries arriving during a gate, and runs only the group's
selected members. The worker only adopts the result after the prefix lands, using the ordinary rules for a changed
base or a failed prefix. Projects with a provision lane keep their ordinary batches.

While a bisect runs one gate with no companion probe, or a joint-failure search runs one probe,
a stack can offer the entries behind all its suspects to an available Mac other than the one
running that gate. It uses `origin/main` without the suspects' commits and does not wait for
admission. The worker cancels unfinished stacks before starting any further failure checks. A
finished stack keeps its tested tree in the `-isolation-stack` checkout while the failure checks
reuse the other checkouts. It can become the next round once all older entries have settled and
`origin/main` is still at its tested base. When the base moves, the entries run again on the new
base. Paired halves and paired probes use both Macs on a two-Mac farm and run without a stack.

**Removal.** The worker looks every `REMOVAL_POLL` (5 s) for an entry that has left a running gate,
stops that gate's lanes on whichever Mac, freeing admission, and gates the rest with no verdict
counted. The same poll lets `--front --no-gate` overtake a gate still waiting for admission, an
unlocked screen or a Mac.

**A gate waiting for an unlocked screen** holds back no entry that needs none
(vocaro/queuekeeper#383). While the ordinary batch's lane waits with a `screen` wait record,
`Worker.first_ungated` also asks `screenless_first` for the oldest queued entry behind it with no
option of `qk land`, no unsettled `waitsFor`, no path in common with the batch or an older entry that
stays in line (except paths whose filename is `changelog.md`, case-insensitively), and lanes
(`lanes_of`) that are not docs-only and none of which says `unlockedScreen`. It marks that entry `screenAhead` with the batch's IDs and stops the gate as a
withdrawal, so the batch goes back to `queued` with no verdict counted. `choose` then takes the
marked entry alone, ahead of everything but a batch that passed, a `--front` entry and a
`--front --no-gate` one (`queue_order.turn`); the round clears the mark at once and
records the batch as what the entry `jumped`, so one that fails waits for it (`back_in_line`, as a
docs entry does). The batch gates again after it lands, and waits again if the screen still reads
locked. It stops for an entry only while it waits for a screen: a wait for admission or a Mac is not
overtaken, a bisect's halves and a stacked gate never are, and the stack, `docs_beside` and a stack's
`stale` all treat a marked entry as put first. The changelog exception uses the same filename
rule as `keep_conflicts`; replay still requires `keep_both` to settle the actual edits. Configured
add-only JSON paths remain order-sensitive here because their merge depends on the keys changed.

**A lane that changes its tree.** After each lane that passes, `Worker.unaltered` compares the
checkout with the commit the gate tests (`altered`: `git diff --name-only` against it, and `HEAD`).
For a lane run on another Mac, `offload_host.altered` makes the same comparison there, and the
dispatch receipt carries the result back as `result.altered`. Any tracked change fails the lane
with `ALTERED`. `weigh_failure` skips reruns, and `rejection_facts` names the changed files. The
push sends the commit the worker built, so without this check a lane that rewrote sources would
land a tree it never tested. Before `older` reruns or blames, `Worker.main_alters` resets the
checkout to the base, gates that one lane there, and restores the failed gate's fields and head.
When the lane changes the base's tree too, the change is `main`'s, so the batch is queued again
and the queue holds for a session instead of bisecting every entry back (vocaro/queuekeeper#264).

### Flakes, blame and bisecting

These apply to a failing `qk unittest` lane, or a group whose only failure is one, and to a lane
with `failedTests`. A plugin can stand in for a lane's `results` and `rerun`: a reader in
`plugins.RERUNS` gives a `plugins.Reruns` for a lane whose command it knows, with the argv that
reruns one test and a function that names the failed tests from the lane's results folder.
`merge_queue.declared_failures` takes it when the lane's `failedTests` has no `results`, and
`config.failed_tests_setting` then takes `paths` alone. The Unity plugin gives one for a
`qk unity test` lane (vocaro/queuekeeper#109), and the Apple plugin one for a `qk apple simulator-tests`
lane (`queuekeeper_apple.flakes`, vocaro/queuekeeper#2). A `Reruns` whose `no_verdict` is true exits
as qk's runners do, so that an unmeasured or unstarted rerun gives no verdict, as a `qk unittest`
rerun's does, and is not taken for a real failure.

Each look at a failed gate returns a `failure_evidence.Evidence`: its `outcome` (land by the
flakes, bisect, gate again, withdrawn, no verdict, or what there is to blame) and only what that
outcome needs. `Worker.rerun` (with `rerun_declared`) collects the facts and returns it;
`Worker.older`, `Beside.weigh` and `Probe.confirm` act on it; `Worker.blame` reads it and consumes
nothing. The decisions that need only those facts are functions of `failure_evidence`, which runs
nothing and keeps no state, so no finding of one attempt can reach the next: keep a new one in the
`Evidence`, not in an attribute of the worker (`tests/architecture/test_failure_evidence.py`). Git,
reruns, retries, queue records, progress, logging and settlement stay in the worker. What outlives
an attempt is the worker's own: the commits already gated again (`regated`, shared with a bisect's
newer half), the refusals of the gates just before (`refusals`), the bisect's `limit`, `suspects`
and `bisect_failures`, and the flakes a bisect's halves withhold (`withheld`). What `Worker.gate`
saw, such as `failed_lane`, `group_failed` and `altered_files`, is that gate's, set afresh by the next.

- **Rerun alone.** The worker reads the failed test IDs from unittest's `FAIL:` and `ERROR:` lines,
  waits for the Mac to settle, and reruns each alone with the lane's `-s`, `-p`, `-t`, `--split`,
  `--batch-size`, `--timeout` and `--python`, without `--fail-fast`, up to `RERUNS` (3) times. Which options a
  rerun keeps comes from `qk unittest`'s own parser, `parallel.unittest_parser`, by each option's
  role in `parallel.UNITTEST_ROLES`, which `qk doctor`'s lane coverage reads too; a new option needs
  a role there, and `core.test_parallel.Options` fails until it has one. A first rerun that fails
  confirms the failure. An unmeasured rerun or one that could not start leaves it unresolved.
  While reruns wait and run, the worker writes
  `.build/queuekeeper/.waits/rerun.json` in its checkout, which `qk queue status` reads for each
  rerun's test, count, log and admission wait; the record goes once the verdict is in.
  Each attempt's log path also stays in its entries' `logs` as a `rerun-log` reference, recorded
  before it starts, so `queue result` and `queue logs` can reach every attempt after settlement.
- **The Python of each run.** The lane's bare `qk` starts under the Python of the process that starts it,
  and a rerun that admission sends to another Mac under that Mac's `python3`, so the reruns can run
  under another version than the gate (vocaro/queuekeeper#700). `qk unittest` names its own on the line
  before its summary, and `interpreters.differing` compares the logs. A test that passed under no version
  it failed under has both in its record's `pythons`, and no text calls it flaky for those runs alone.
  Reruns are not held to the gate's interpreter: another Mac need not have it at that path or version.
  A lane that names one with `--python` keeps it, as every rerun has the option. Where a Mac lacks it, the
  rerun exits 127, which is no verdict.
- **A project's own Python.** Discovery imports the test modules, so with `--python` it runs in that
  interpreter too (`parallel.discover_on`, vocaro/queuekeeper#721). `unittest_discovery.py` and
  `function_recorder.py` load there by path, without the package, so both use only the standard library and
  what `interpreters.OLDEST` can run. The parent gets the tests and their processes as JSON.
- **A gate cut short.** A `--fail-fast` gate whose failed tests all pass alone does not land, since
  the rest of its suite never ran: it gates again, once for that commit, and bisects if it stops
  that way again. So does a `failFast` group that its first failed member ended: `parallel.lanes`
  cancels the other members' runs and gives each a receipt whose outcome is `parallel.CUT_SHORT`,
  which `Worker.read_group` puts in `group_cut` rather than among the failed members, so that the
  failed member's tests are still rerun and blamed.
- **A test that passes alone and then fails alone** is flaky, not a confirmed failure
  (vocaro/queuekeeper#692). Its record in `flakes` has `failedRerun`, the log of the run that failed.
  An entry may have made it flaky, so it lands nothing: the batch gates again
  (`Worker.gate_flaky_again`), whatever its commits change. That happens once for a test and an entry:
  if the entry's record already has such a flake of that test, the batch bisects. The record counts it
  rather than `regated`, since each gate picks the batch into new commits. A test that the batch adds
  or one entry changes sends that entry back instead, as below.
- **The lanes after a flake still run.** A gate stops at its first failed lane, so failed tests that
  all pass alone say nothing of the lanes after it (`unrun`). `Worker.weigh_gate`, which every caller that
  may land a batch uses in place of `Worker.rerun`, then has `finish_gate` run those lanes, and only
  those, on the same commit, and looks again at one that fails. The batch lands only once each lane
  passed or failed by flakes alone. Otherwise the later lane's status and log replace the gate's, and
  the batch is judged by them as by any gate's. The flakes are recorded once that is known.
  When a lane was reused or is isolated, a flake cannot land the batch at all, so it gates again
  without running the rest first (`whole_again`). A probe of the search for entries that fail together
  finishes its lanes in the same way, so one with an isolated lane is no proof after a flake.
- **A flake lands only if untouched.** When every rerun passes, the batch lands only if no commit
  changes the test's module or a project file it imports, followed through the module's own import
  statements at any depth. The flake is recorded in the entry's `flakes`, the worker log, a
  `Flaky-test:` trailer, and the tracker (a comment on the open issue naming the test, or a new
  issue), quoting at most `FAILURE_EXCERPT_LIMIT` (4,000) characters of the failure. A tracker
  `gh` cannot reach stops nothing.
- **A test the batch adds or one entry changes** is never a flake. A test the batch adds has its
  class and method defined in the batch and absent on `origin/main`. A test one entry changes is
  on `origin/main`, and exactly one entry's commits change its method's own definition, compared
  as a syntax tree from before the entry's first commit to its tip (`Worker.changer`), so a
  comment is no change. Changing only the test's module elsewhere is not enough; a test that no
  entry or several change is judged as any flake. When such tests alone explain the failure, the
  one entry that adds or changes them is sent back and the rest gate again at once; any doubt
  bisects (vocaro/queuekeeper#129).
- **A toolkit revision change.** Before bisecting, unless a trace (below) found the entry or saw
  every failed test pass on main, a batch whose failed tests all name files no entry
  changes, a recorded passing queue gate of the same lane and exact main at a different Queuekeeper
  revision triggers a run of the failed lane on main. When the same tests fail there with the new
  revision, the queue holds, giving both revisions and the logs, so a session can fix main or the
  toolkit and resume it. Otherwise the batch is judged by its own gate.
- **One culprit.** A failed test points at an entry when that entry changes a path the rerun's
  output names, the test's module, or a file it imports. When every failed test whose rerun failed
  points at one entry, the worker picks the other entries onto the base without it and reruns each
  such test once; only if each passes is that entry sent back. The confirmation exists because a
  test can read a file neither its imports nor its output name. Failed tests that passed alone
  beside the real failures do not stop the blame: once it stands, they are filed as flakes, and the
  rest of the batch gates again at once (vocaro/queuekeeper#88). One that another entry adds or
  changes stops it. The next gate also runs the tests whose reruns gave no verdict
  (vocaro/queuekeeper#294).
- **Tracing.** When that names no one entry, `Worker.trace` finds it by running only the confirmed
  tests (vocaro/queuekeeper#692). It commits each prefix of the batch, and each entry alone, on the
  base. Then `failure_trace`, under one `qk admit --here`, runs each test on the base, halves the
  prefixes to the entry where the test begins to fail, and runs that entry alone twice. An entry
  that fails alone, with the base passing, is sent back and the rest gate again at once. An entry
  that does not apply alone, such as a stacked one, is judged by the prefixes just before it and
  with it. When several entries each break a test, one goes back at a time. The batch bisects by
  whole gates if no rerun confirms a failure, entries fail only together, a run gives no clear
  answer, an entry changes the sibling revisions the tree loads, another entry adds or changes a
  failed test that passed alone, or the trace gets no admission within `TRACE_LIMIT` (30 min) or
  runs longer than that.
  A send-back's diagnostics also list changed repository-relative paths named in failed
  `qk unittest` output. Tests that scan source files can include those paths in their assertion
  messages. If the tests' modules, direct imports and failure output identify no changed path,
  the worker says it cannot tell whether the tests read other changed files.
- **A test that main fails too.** A test that fails on the base runs there again, up to
  `failure_trace.MAIN_RUNS` (3) times in all, since one run cannot tell broken from flaky. If every run
  fails and the trace blames no entry, no batch can pass until main is fixed: `Worker.failed_on_main`
  gives the reason, and the queue holds for a session and sends nothing back (vocaro/queuekeeper#692).
  The hold's event has the `cause` `main-broken`, by which `notify` tells the owner. If a run on main
  passes, the test is flaky: its record in `flakes` has `onMain`, and the batch gates again once
  (`gate_flaky_again`), then holds. A lone entry, also one at the end of a bisect, is tried on main the
  same way before it is sent back, except for a test that it adds.
- **A refused gate.** A `qk unittest` lane whose log has no summary and a refusal ending
  `nothing ran` is not rerun. The worker sends back the one entry whose tree alone gives the
  refusal or that changes a module it names; with none or several, it bisects. The same refusal in
  the next gate, or in both halves, with nobody to blame, holds the queue for a session.
- **Bisect at once** when the lane is not `qk unittest` and has no `failedTests`, its log names no
  test to rerun, more than `RERUN_MOST` (5) tests failed, or the Mac does not settle within
  `SETTLE_LIMIT`. A `qk unittest` lane with an option a rerun cannot carry bisects too, and the
  worker's log names the option.

A send-back's reason ends with the Mac's load, split into readings while the lane ran and while it
waited, and for each failed test whether the entry's commits change its file, saying when a test's
file could not be placed. When no failed test is named and the log says that a lane ran too few tests,
the reason quotes that line with its remedy instead (`short_counts`, vocaro/queuekeeper#718). For a preflight or docs lane, the worker reruns it on `origin/main` alone
and says whether `main` fails it too.

### Runs with no verdict

Exits 3 (unmeasured), 69 (a worker without Local Network access), 75 (no admission) and 78 (a
misconfigured Mac) blame no commit. The worker retries the batch until `queue.noVerdictRuns`
(3) runs in a row have given no verdict or the settle wait expires. It then sends back the
batch with its reason and the read-only `qk doctor --check-only` and `qk queue doctor` logs, emits the usual send-back
events, and goes on to later entries. Newly arrived entries have their own retry budget.

- **Tests that all passed.** A failed `qk unittest` gate whose last summary says `OK` names no
  test to rerun or bisect for (`Worker.weigh_passed`). When it ran too few tests (the count
  history's `fewer than`, or `minimumTests`), the one entry whose commits remove more `def test`
  definitions from the suite than they add goes back with the count, and the rest gate again at
  once; with none or several, the queue holds at once for a session. Bisecting cannot find such an
  entry, since each half may run on a Mac with no count to compare with. Any other failure after
  passing tests, such as a step after them, is no verdict and counts toward `queue.noVerdictRuns`
  (vocaro/queuekeeper#290). A fall that the log says a trailer, `main` or an inner lane explains refused
  nothing, so it is not read as the reason (`COUNT_REFUSED`, vocaro/queuekeeper#727).
- **Settling.** Each retry first waits, polling every `SETTLE_POLL` (15 s) for up to `SETTLE_LIMIT`
  (an hour), for the Mac it could run on to read a CPU busy share under its `busyLimit` and
  normal memory pressure (`resources.pressure`). With another Mac configured it reads the Macs the
  retry could use (`remote.retry_macs`); another Mac is asked over SSH.
- **Confirmed remote build-cache faults.** When the exact remote attempt completes unmeasured and
  its lane receipt attributes that result to the receiving Mac's build cache, the next attempt
  runs with `--here` if this Mac's settings allow it and the lane does not need the foreground.
  It does not count toward `queue.noVerdictRuns`, as the owner decided on 2026-11-27
  ([#68](https://github.com/vocaro/queuekeeper/issues/68)), matching the locked screen's rule;
  `Worker.host_fault` counts it in `host_faults` instead, and `HOST_FAULT_RUNS` (5, the locked
  screen's number) such runs of one batch send it back with `failureKind` `host`, so a Mac that
  faults every run cannot retry it without end. The worker log names the run as not counted. An
  older receipt with only `hostFault`, an interrupted dispatch, or an unmatched receiver leaves
  placement unchanged and counts.
- **A tool missing from the Mac.** A receipt whose `hostFaultKind` is `HOST_MISSING_TOOL` counts toward
  `queue.noVerdictRuns` and leaves placement unchanged, so another Mac may take the retry. If the last run the limit
  allows ends so, `Worker.no_verdict` holds the queue for a session instead of sending the batch back
  (vocaro/queuekeeper#682).
- **Locked screens.** An exit 3, or a lane at its limit, whose last screen reading (receipt's
  `screenAfter`, else the log's last `screen:` line) shows a lock does not count; the lane runs next
  as `qk run --unlocked-screen LANE`. `LOCKED_SCREEN_RUNS` (5) runs in a row that started unlocked
  and ended locked send the batch back.
- **Could not start.** A lane's receipt with `outcome` `not-started` (exit 127) holds at once; the
  worker reads the receipt, since a lane's own command may exit 127. Exit 70 with no receipt of the
  lane means Queuekeeper could not start: the worker starts its own checkout with `--version`, with
  and without the batch, within `START_LIMIT` (60 s). If only the batch breaks it, the batch is
  bisected; otherwise the queue holds for a session.
- **Lanes that need a declared toolchain.** `config.toolchains_apart` moves each label that names one into the lane's
  internal `toolchains`. `remote.Eligibility` then decides, for a lane or command, whether a Mac may take it: the owner's
  exclusions in that Mac's settings, then a fresh check of the tools. The queue's settle wait and its stacked gates read
  the last check instead (`known`). A gate that no Mac may take exits 78, which counts toward `queue.noVerdictRuns`. A
  rerun of a failed test, and the trace on `main`, carry the lane (`remote.JUDGED_LANE`) and run only where the lane may;
  a rerun that no admission places runs here only when this Mac may take the lane (`Worker.unjudged_here`). Otherwise the
  failure is bisected.
- **A system process's crash.** `cli.system_crashed` asks `plugins.SYSTEM_CRASHES` whether a failed
  lane failed only because a device's system process crashed. A reader names the device as `device`,
  its identifier, and `deviceKind`, such as `simulator`. `plugins.with_device` reads those, or the
  `simulator` alone that receipts, queue entries and journals held before, and keeps `simulator`
  beside them for a simulator, which is all a queue worker from before reads. Such a worker treats a
  crash on another kind of device as any fault of the Mac's. The Apple plugin
  (`queuekeeper_apple.system_crash`) answers when every failure the kept results, failure records and
  log name is XCTest's `Critical process SpringBoard|backboardd crashed` and a crash report of that
  process names the simulator's UDID and was captured inside the run; or one names another simulator and the
  simulator's own `xcrun simctl spawn UDID launchctl print user/UID/SERVICE` reads `runs = 1`
  (`system_crash.launchd`, replaceable in tests; any other or unread count keeps the lane failed). The lane ends unmeasured with
  `hostFault` and `systemCrash` in its receipt, which `gate_system_crash` reads, here or from another
  Mac's dispatch. `Worker.system_crash` keeps each occurrence in the batch's entries' `systemCrashes`
  and emits `gate.system-crash`. The first for a lane and tested commit, told apart by its tree since each round picks the batch
  again, settles and gates again
  outside `queue.noVerdictRuns`; a second holds for a session, naming both (vocaro/queuekeeper#12).
- **Disk space.** A lane that ends with `queuekeeper: out of disk space:` holds at once.
- **Sleep.** A lane that fails while its Mac sleeps over 5 s during its command, as a lid closed on
  battery does, ends unmeasured (exit 3), and its receipt's error and `sleptSeconds` say how long:
  a test's time limit runs on through the sleep while nothing runs. A pass through a sleep keeps its
  pass, and a failed `compileFirst` build stays failed (`cli.slept_since`).
  In a bisect, a half of several entries whose sleep-voided gate failed only by tests its summary names, each of
  which a measured gate of that bisect failed by, is split as a failed half is (`Worker.slept_split`); it sends
  no entry back, so a lone entry gives no verdict and gates again (vocaro/queuekeeper#531).
- **What the result says.** How many runs, on which Mac, and why: the lane at its limit, the first
  unmeasured test and last screen reading, the receipt's error, no admission, or the Mac's
  configuration, else the project's last `Unmeasured:` line (cut at `UNMEASURED_SHOWN`, 300
  characters).

A lane may take `LANE_LIMIT` (6 hours: the default 2-hour lane limit and two more for its wait).

### Reaching the remote and pushing

**An unreachable remote** (a name that did not resolve, a connection refused, timed out, reset or
dropped) is retried after `BACKOFF` (10, 30, 90, 270 s); after the fifth failure the round runs
again after `CLEARING_WAITS` (1, 5, 15 minutes), keeping every entry and any pass, and holds for a
session only when the last of those fails too, about an hour in. Repository access errors such
as an invalid key, an HTTP 4xx status or a missing repository hold for the owner. Git's explicit
rejection of the proposed update follows the send-back rule below.

**A fetch that lost a race for its ref**, as when two queues fetch one sibling checkout at once
(`cannot lock ref …: is at X but expected Y`), is retried after `RACE_WAITS` (1, 2, 5 s) and then holds
for a session. Any other failure to lock a ref, such as a leftover lock file, holds at once.

**A push refused for its credentials** while the fetch just before it succeeded from the same URL is
retried through `BACKOFF`. On GitHub the worker then reads githubstatus.com and, while Git Operations
is not operational, retries every minute for up to `SETTLE_LIMIT`. Otherwise it holds, giving
GitHub's status.

**The pre-push hook runs ahead of the push.** `git push` connects before it runs the hook, so a long
hook held an SSH connection until GitHub dropped it. The worker instead runs the hook with
`git hook run`, logging to `queuekeeper-queue/logs`, then pushes with `--no-verify`. A push that
races or drops is retried without rerunning the hook; a carried-over commit is new and runs it
again. `queue.hookCoveredBy` skips the hook, and a docs-only batch always does.

A definitive hook refusal or exhaustion of its retry sends back the tested batch. An explicit
rejection of the `main` update sends it back too when every attempt is accounted for. The
worker refetches `main` before settling a rejection and keeps any unanswered earlier push in
reconciliation. Send-backs record read-only setup and queue doctor reports. A send-back settles only the entries
the push would have published. Repository-wide access refusals keep the batch's tested result in a
hold, and unanswered pushes keep the publication record for reconciliation.

**Main moving under a passed batch.** If `main` moved only by unread paths the batch does not touch,
the worker checks that the batch's patch is unchanged on the new `main`, runs `qk docs check` when a
document moved and then `queue.carryOverChecks` (supervised, with `LANE_LIMIT`), and pushes. Any
other move, or a failing check, gates again with no blame. A moved path that the lanes' `inputs` cover
and whose lanes are none the batch's own paths selected (`carried_by_rules`) carries over too, after
`qk preflight` passes on the rebased tree; a batch that ran a `provision` lane, a docs-only batch
and an ungated landing carry over this way never.

**Replaced commits keep a ref** (vocaro/queuekeeper#368). `settle_pushed` calls `keep_replaced`
after every landing, including one that `reconcile` settles. `matched` pairs each of the batch's
branch commits with its commit in `base..head`, by author, author date and subject, the same way
`landed` does. For an entry queued as a replay (`replays`), the branch commits are those that
`branch_commits` reads from the branch tip, less the push's base. For each pair whose hashes differ,
it makes `LANDED_REF` (`refs/queuekeeper/landed/OLD`), and `push_kept` pushes the refs to `origin` with
`--no-verify` in a push of their own after `main`'s. That keeps a failure away from `main`'s
publication handling. The entry records `replaced` and `replacedRefs`. A failure is said and
recorded but never raised. Nothing in Queuekeeper lists or prunes `LANDED_REF`. `landed_cleanup`
deletes only `refs/heads/`, and `worktree_ownership.unlanded` treats the kept refs as refs, as it
treats any other.

### State and recovery

State lives under `queuekeeper-queue` in the repository's common Git directory:

| File | What it holds |
|---|---|
| the entries and the lock | Every entry, its ref and its state |
| `round.json` | The worker's account of its round: bisect suspects, each gate's lane, Mac, age, what it waits for and since when, any stack |
| `round-passes.json` | The lanes that passed in a round that gave no verdict, for the next round alone (`gate_reuse`) |
| `closed.json` | A closure: why, who, when, `until` (its deadline) and the closer's `worktree` |
| `worker.log` | The worker's log |
| `logs/ROUND-LANE.log` | Each gate's log, which `qk queue status` names |
| `scratch/ID.json` | The record of each scratch worktree `qk land` has made and not yet removed |

What a gate waits for comes from `.build/queuekeeper/.waits/LANE.json`, which `qk run` keeps on
any Mac (another Mac sends it back as it changes). It says only what a lane waits for, never how it
ended; a stale one is ignored. A gate held up for `STUCK_SECONDS` (15 minutes) by a dead admission
entry shows as `stuck:`, pointing at `qk admissions recover`. A gate on another Mac keeps its full
output in the checkout's `.build/queuekeeper/remote/.dispatches/LANE/*/run.log`, copied into the
gate's log when the lane ends.

- A worker starts with `qk land`, `qk queue wait` or `qk queue resume`, and exits when nothing
  waits. A repository with its [signed launcher](user_guide.md#the-signed-queue-launcher)
  installed also starts a worker at login and on the launcher's interval when work waits and the
  queue is free and unheld. When entries wait with no worker and no launcher plist, `qk queue doctor`
  points the owner to that setup. Doctor also checks installed launchers while a worker runs or the
  queue is idle: the plist's queue and startup settings, the executable, interpreter, signature and
  launchd registration. A missing optional installation is a note; a broken installed one is a
  finding. It never starts or repairs an agent. After taking the lock, the worker requests a stop for each run
  whose dispatcher is proven gone.
- After that, it removes each scratch worktree whose maker its record proves gone
  (`worktree_ownership.reclaim`, as `qk queue reclaim` runs it). A scratch worktree's lock names its
  record and the record its path, so neither a path nor a lock's words alone is authority to delete.
  A maker counts as gone only when its PID is gone or runs another start; one that cannot be read
  counts as running. The record is written before `git worktree add` and removed only once the
  worktree is no longer registered, so a kill at any point leaves a record for anything it left.
- A worker's own checkout and its copy of the toolkit outlive every process that makes them, so
  no maker record proves them. Before placing either, `Worker.place` forgets each registration of
  that repository locked with the same reason whose folder has gone (`worktree_ownership.forget_gone`),
  once its HEAD is landed and, unless it is the path being placed, its administrative folder has
  stood unchanged for `SETTLED` seconds: `git worktree move` renames a folder before it rewrites
  the registration. `qk queue reclaim` runs the same for both reasons in its own repository.
  A registration whose folder moved with its repository in one rename is kept, since forgetting it
  would leave nothing to repair.
- First of all, `Worker.place` links its checkout again when a renamed folder broke its link
  (`worktree_links.relink`, vocaro/queuekeeper#675). The missing folder its `.git` file names must carry
  the name of a registration locked with exactly the queue's reason, and that registration must name
  the checkout's path, or one rename must account for both changes. It writes the two link files itself:
  `git worktree repair PATH` also rewrites the link of every other worktree the repository lists.
- `qk land --wait` and `qk queue reclaim` delete a landed entry's local branch only by
  `landed_cleanup`'s rule: the queue's newest entry from it landed and `origin/main` holds that
  landing, its tip is the one queued or every commit of it has an equal patch on `origin/main`,
  and no worktree holds it. They report worktrees that hold only landed work and never remove one.
  A worker runs the branch half at its start too (`reclaim_branches`, after `reclaim_scratch`),
  saying only what it deleted. The worktree report needs an `lsof` census, so it stays in
  `qk queue reclaim`. `qk land --wait --detach-landed` passes `detach_in`, the top of the worktree
  `qk land` ran in: a branch kept only because that worktree has it checked out goes through
  `landed_cleanup.detach`. It runs the same rule as though no worktree held the branch, requires
  that worktree's HEAD to name the branch at its tip with no tracked change and no operation under
  way, compares the trees of the branch tip and the landed commit, and detaches at the landed
  commit if they match and at the tip otherwise. It uses `git switch --detach` with hooks off and
  ignored files protected, then runs `git update-ref -d`. If the
  deletion is refused, it writes HEAD back to the branch. No other worktree is ever changed
  (vocaro/queuekeeper#311).
- What a dead worker was testing was never pushed, so the next worker tests it again.
- A batch whose lanes passed is recorded `passed`, with its commit and base, before its push. After
  a hold and `qk queue resume`, the next worker pushes it without gating again while the batch is
  unchanged.
- Before each `git push`, `Worker.push` records the attempt on every entry of the batch, in a
  `publishing` field that lists each pushed head with the base it went on. A push whose answer
  never comes leaves that field behind: a timeout (`GIT_TIMEOUT`, as a hold that clears by
  itself), a connection dropped past `BACKOFF`, or the worker's death. Such an entry is
  `publication-unverified`. The field goes away when the entry settles, when the remote answers
  with a refusal, or when a carry gives up.
- `Worker.reconcile` runs at the start of every round, before anything is pushed or gated. It
  fetches `origin/main` and asks `git merge-base --is-ancestor` whether main holds any recorded
  head. If it does, the entries land as that push would have landed them (`Worker.settle_pushed`, with
  `batch.pushed` marked `reconciled`), with no push, pre-push hook or gate. This works even when
  main has moved on since. Otherwise the push moves to `pushedBefore` and the round goes on as before. The
  fetch at the top of each try in `Worker.push` asks the same question, so a push whose connection
  dropped after it landed is recognised there, even once main has moved past it.
- Each attempt in `publishing` also records the PID of its `git push` and that process's start, as
  the kernel gives it. A worker killed alone, such as by SIGKILL to its Python process, leaves its
  push running, and a push that landed after `reconcile`'s fetch said it had not would be pushed or
  gated again over commits main then holds (vocaro/queuekeeper#265). So before its fetch,
  `reconcile` waits for any recorded push still running as the same process (`Worker.outlive`).
  A push still running `GIT_TIMEOUT` after it started, as long as its own worker would have given
  it, is ended, and the fetch waits `PUSH_SETTLE` more for a remote that had its whole pack.
  A PID that now runs another process is no push, and is neither waited for nor signalled.
- An ended push can still land once the remote applies what it had taken, after the fetch said
  it had not. So a push the fetch does not find is kept on its entries, in `pushedBefore`, until
  they settle. Each round's `reconcile` and the fetch at the top of each push try ask about it
  again (`Worker.settle_kept`). A kept push found there lands its entries as that push would
  have, and the rest of the batch is gated again.
- Without this, a landed push was recognised only while `origin/main` was still its commit. Once
  main moved on, the batch was carried over or gated again, cherry-picking commits main already
  held, or sent back as a conflict with itself. A worker that died while settling a batch left
  entries that `push_passed` no longer took for the batch that passed. `push_passed` also resets
  the checkout to the commit that passed: a worker that died mid-carry left part of the batch
  there.
- The push stays a plain fast-forward push, without `--atomic` or `--force-with-lease`. It updates
  one ref, so `--atomic` adds nothing. A fast-forward-only push already refuses any `main` that is
  not an ancestor of the pushed commit. A lease would add only a refusal of a `main` that moved
  forward to an ancestor of it, which the push lands correctly anyway. Its "stale info" refusal
  would also arrive as a hold rather than the carry a rejection gets.
- The closure is read by `qk land` and `qk queue add` twice, before the conflict check and under the
  lock that saves an entry, which `qk queue close` takes too, so an entry is either saved before
  the close returns or refused. The worker does not read it.
- A closure lapses at its `until`, which `close` sets an hour ahead, or `--for` ahead, at most
  24 hours (`CLOSE_SECONDS`, `CLOSE_LIMIT_SECONDS`; vocaro/queuekeeper#286). `Queue.closed()`
  reads a closure past its deadline as open, with no side effects, so nothing depends on a lapse
  being tidied. `Queue.lapse()` removes such a file under the entries' lock and journals
  `queue.lapsed` once. `qk land`, `qk queue add`, the snapshot and `qk queue closed` call it.
  A record without `until`, written before deadlines existed, lapses an hour after its `at`. A
  record that cannot be read lapses an hour after its file's modification time. Either way it
  still closes the queue until then. `close --extend` (`Queue.extend`) rewrites `until` under the
  same lock. It renews only a closure that has not lapsed.
- The closer that matters is the agent session that ran `close`, not the command itself, which
  exits at once. No process can be checked for whether that session is alive, so the deadline is
  the backstop. `qk queue doctor` adds a hint by checking whether the closer's recorded worktree
  still exists.
- A project with `"integration": "pull-request"`, or with no gate lane, is refused.

**`qk queue doctor`** reads the entries, the hold, whether a worker runs, and the logs of up to the
twelve newest `qk unittest` gates back to the last verdict. It reports refused gates (and the one
entry whose tree gives the refusal), waiting entries `qk unittest` would refuse, two or more gates
in a row with no verdict, an entry that came back holding the same patch as an earlier failure,
entries with no worker, a hold, and a gate waiting `IDLE_WAIT_SECONDS` (15 minutes) for admission on
a Mac under its busy limit, naming every holder there with its command, PID, age, CPU and session.
What cannot be read is `unknown`, never guessed light. It exits 0 when healthy and 1 otherwise, and
changes nothing; restarting a dead worker is not its job yet.

#### Qualifying recovery after login

Use `tools/probes/queue-login-recovery.py` on the Mac whose login should start the worker. The second
Mac can host this check without rebooting the workstation. Its account needs a GUI login after
reboot; SSH alone does not create the GUI launchd domain. Arrange the restart and any required
login with the owner, after the Mac's admitted work has ended. Installing temporary LaunchAgents
and restarting a Mac are system steps requiring the owner's approval.
Place the approved restart request through exclusive admission on that Mac, retaining admission
until shutdown begins, so another run cannot start between an idle reading and the restart. Bound
the request and release admission if macOS refuses it or needs an unanswered system prompt.

Run `prepare` through admission, with a new absolute evidence directory, a Queuekeeper checkout,
and an existing Apple-signed Queuekeeper app:

```sh
python3 scripts/qk admit --here -- python3 tools/probes/queue-login-recovery.py prepare /ABSOLUTE/EVIDENCE \
  --toolkit /ABSOLUTE/QUEUEKEEPER --app /ABSOLUTE/Queuekeeper.app
```

The helper installs nothing. It freezes the checkout's committed revision in a test-only toolkit,
creates two repositories with local bare origins, and seeds each queue with one `testing` and one
`queued` entry. The `held` queue also has a hold. On the preparation boot, the observer agent keeps
the `mixed` fixture's worker lock until reboot, so installing its agent cannot drain it early. This
models saved states; it does not induce or qualify a hard crash during a gate. Gates use the Mac's real admission and
assert the recovered tree before writing a receipt in the evidence directory. The host-local lane
records why its evidence must stay on the Mac under test.

Keep the evidence directory outside temporary folders that a reboot or cleanup may remove. Once
the owner approves, review the three installation command pairs the helper prints. Install its
observer first, wait for `guard-ready.json`, then install each fixture's signed agent. Use the printed
account's GUI domain. Confirm that all three agents loaded, the mixed entries still wait and the held queue is
unchanged. Retain `manifest.json`, the staged plists, guard identity and pre-reboot service output.

After restarting and logging into that account, allow the observer five minutes. It reads the
service registrations, queue files and process names every five seconds; it issues no queue
command and starts no worker. Do not run `queue wait`, `queue resume`, `land` or `launchctl
kickstart` against the fixtures before collecting the observation. Run the retained helper:

```sh
python3 /ABSOLUTE/EVIDENCE/observe.py verify /ABSOLUTE/EVIDENCE
```

The verifier requires observations from a different boot, both mixed entries landed, the held
entries and hold unchanged, registered services and the mixed gate's assertion receipt. Review
the raw observations to correlate the worker's round with its signed launcher's PID and to bound
startup from the first login observation. The launcher must run within three minutes, but the gate
may wait longer for normal admission. The verifier reads the eventual mixed entry records, so rerun
it once they settle if the five-minute observer finished while the gate waited. It starts no worker.
Keep `verification.json`, receipts and complete worker
logs together; a failed or missing observation is unmeasured evidence, never a pass.

After the observer ends and both fixtures have no worker, boot out only these three test labels
and remove only their installed plists, retaining their copies under `agents/`. If abandoning a
test before reboot, stop only the guard whose PID and boot `guard-ready.json` records after
checking its identity; then remove the test agents when idle. Keep the repositories, toolkit,
queue records and captures as evidence. Do not remove them with `git worktree remove`.

### What a receipt records

The user guide's [Receipts and outcomes](user_guide.md#receipts-and-outcomes) and
[Test counts](user_guide.md#test-counts) cover what a project sees. Underneath:

- **Where.** A run that starts while another run of the same lane from the same checkout runs on
  this Mac writes its log and receipt to a folder of its own, which its summary names. The receipt
  records the project's and Queuekeeper's commits with a SHA-256 of their working changes, the
  policy commit for a heavy or exclusive lane, and the argv with its `arguments` apart.
- **Counting.** An XCTest log counts each bundle's top-level `All tests` (or `Selected tests`)
  total, since `swift test` and `xcodebuild` run each bundle under its own top suite. A wrapper's
  own `Executed N tests` line counts only when the log holds no XCTest totals it would repeat.
  What a `qk unittest` process printed is read only as that run states it
  ([what tests print](#what-tests-print)). Where a log holds no such statement, only unittest's own total
  counts inside a `qk unittest` process's output. Swift Testing's per-test skip lines are subtracted. It prints a reason
  as written, over several lines if it has them, with nothing to mark its end and other tests' output possibly
  between them, so `SWIFT_TESTING_SKIP` and `UNMEASURED_TEST` read only the line the reason begins on and never
  look for its end. A later line of a reason that looks like a result is read as one, as any printed
  line is (vocaro/queuekeeper#674). Swift Testing prints a canceled case of a
  parameterized test as passed, so `qk apple xctest` adds a skip line for each test with one, from the
  process's event stream (`xctest_shards.canceled_cases`, vocaro/queuekeeper#312).
  It also puts back from that stream the result lines `swift test` dropped (`xctest_shards.lost_lines`). A bare
  `swift test` lane's log is not checked for lost lines: fewer finished tests than the run's total can also mean
  `--quiet`, a wrapper that prints only some lines, or a test that redirects standard error, and refusing such
  runs as baselines would leave those lanes without a floor (vocaro/queuekeeper#643).
  A run short of its floor because a test was left unmeasured is unmeasured, not failed.
- **Lane groups.** A group writes no `LANE/source.json` for its lanes, and its own receipt has no
  `tests`. Each lane's `executedTests` and `skippedTests` (`null` when its log reports none) are
  under `lanes.NAME` in the group's `source.json` and in `lanes/NAME.json` beside `lanes/NAME.log`.
  A group run on another Mac brings its `lanes/` back under `.build/queuekeeper/remote/GROUP/`.
- **History.** `count_history.py` searches up to 200 first-parent commits of `main` (`origin/main`,
  or local `main` without an origin) below the run's commit for the newest passing whole run on the
  same Mac that recorded a count. A Mac with none is held to the newest such run on any Mac that
  recorded its executed and skipped counts: the tests that run selected (executed plus skipped),
  less those this run skipped, so a test that skips on one Mac and not the other is no fall, and
  the message names that Mac and commit. Only runs on `main` set the count, so a branch cannot
  lower it. Members use the counts under their own name in the group's kept receipt. An offloaded
  group is judged by the dispatching Mac. Whole standalone lanes and groups send their receipts
  back in an enclosing dispatch's results so the sender can check their counts and keep eligible
  passes. A serial reference is checked but does not set the baseline. A `Tests-Removed:`
  trailer names the member and counts only in a commit after the run compared with.
  A fall that a trailer declares is told to the check of the run the lane ran within (`dropped`'s
  `falls` and `declared`), which accepts a fall of its own total no larger than those together
  (`explaining`), and fails a larger one saying what they leave unexplained. A dispatched lane's
  sender collects them as it judges the receipts that came back, deepest folder first
  (`remote.dispatched_lanes`). A lane run here writes them to `declared-count-falls/LANE.json` in
  the results folder of the run around it, which `QUEUEKEEPER_RESULTS_DIR` names
  (`declare_up`, `declared_in`). Only a fall measured from the outer baseline's commit or a later
  commit of `main` counts, and a part's fall explains only the same part.
  A receipt's `tests.parts` (a group member's `testsByPart`) holds the counts of the parts whose records say
  `countedApart`. `dropped` holds the total first, and then each of the baseline's parts, by the same rules
  and against the same baseline run (vocaro/queuekeeper#663).
  A run short of its Mac's own baseline is excused when `later_pass` finds a passing whole run on
  another Mac, at a commit of `main` after the baseline and at or below the run's base, with both
  counts, from a Mac that `selects_alike` (its newest pass at or below the baseline has the baseline's
  executed plus skipped, and both skipped counts are recorded), and the run reaches that run's
  selected tests less its own skips (vocaro/queuekeeper#446). Without one, the message names the
  commits of `main` since the baseline (`MAIN_MOVED`). For a lane that is not `qk unittest`,
  `Worker.moved_count` then reads the baseline's id from the line (`COUNT_BASELINE`) and holds the queue
  with no entry blamed only when no applied entry's commits remove more test definitions than they add
  (`ANY_TEST_DEFINITION`, a small cross-language match) and the diff from the baseline to the gate's
  base does; otherwise, or on any Git error, the failure is blamed or bisected as before. A `qk unittest`
  lane goes through `weigh_passed`.
  `exactTests` lanes are held to their own count instead.
  `qk test-count retire` writes `count-retirements/KEY.json` beside the kept runs, KEY the SHA-256 of the
  group (or nothing), the lane and the kept receipt's bytes. `read_run` passes over a run with a matching
  record for its Mac, so it is neither a baseline nor `later_pass`'s evidence; a receipt rewritten at the
  commit no longer matches.
- **Outcome details.** A failure before any test (exit 4, `lane_report.before_tests`) quotes the
  log's last error under `beforeTests`. A run that failed or was unmeasured without counting or
  naming a test quotes its last five non-blank lines of its own (`lane_report.own_output`). A
  timeout whose cleanup cannot confirm every process ended keeps its admission for recovery but
  still exits 3.
- **Load.** `load` keeps the Mac's one-minute load, CPU busy share and busy limit every 60 seconds
  and at the end (`lane_report.RunLoad`), read where the lane ran. Both figures include the lane's
  own work. `cli.record` starts it once the lane is admitted, so the wait for admission is no part
  of it. `lane_report.load_said` words it for `qk run`'s summary and for the closing `remote:` line
  of `qk remote run` (`remote.execute`'s `says_load`), which has no summary of its own.
- **Scroll bars.** Each Mac run records the host's scroll-bar kind, read and never set: the global
  `AppleShowScrollBars` (or `unset`) and any external pointing device, under `scrollBars`, with one
  `queuekeeper: scroll bars:` log line per Mac. An unreadable value appears as `unknown`.
  The next line records the online displays' pixel and apparent resolutions, their scale, and
  which display is main. The lane receipt keeps this reading under `displays`.
- **Stall observation.** With the default policy or an explicit `stall`, the supervisor samples the lane's log metadata and its owned
  processes' cumulative CPU once a second, checking each PID's start identity and leaving out nested
  admission owners. A runner whose tests run outside its lane's log, on something that uses CPU whether
  or not they run, registers them while they do (`processes.reporting`, as `qk android emulator-tests` does):
  writing the file it names is then progress, and the CPU of the processes it names by PID and start,
  and of their descendants, is not (`processes.registered_tests`, vocaro/queuekeeper#655). The registration
  names the runner by PID and start too, so it counts only while the runner runs.
  A changed process set or log counts as progress; an unreadable sample or a gap
  over three sampling intervals (such as sleep) resets the quiet interval. Each default monitor writes
  `run.progress.json` beside the lane log (a group's `lanes/NAME.progress.json`), and the receipt
  keeps it under `stall` for copy-back. An explicit `stall` still writes `results/progress.json`.
  These records include `observedSeconds` and `maximumObservationGapSeconds`, to review
  coverage before choosing a bound. Each monitor publishes a live copy in its wait record's namespace for
  `qk queue status` and `qk admissions now`; a copy expires 15 seconds after its last observation.
  The retained receipt's `samplingGapSamples` counts samples invalidated by either clock moving
  backward or advancing by more than three sampling intervals, even if the sample was also unreadable.
  The receipt also counts unavailable CPU readings by cause under `cpuUnavailableSamples` and
  keeps the latest failure under `lastCpuUnavailable`, with the requested identities, elapsed time
  and bounded process-list evidence. A requested identity that exited or whose PID was reused before the
  query is omitted, not a failure while another identity is readable: `cpuGoneIdentities` counts those
  samples, identities and reused PIDs, with the latest bounded PID list, and the changed reading set counts
  as progress. Only a sample with no readable identity is `missing-identity` or `changed-identity`.
  On macOS in a C or US English time locale each process is asked of the kernel by itself
  (`progress.native_readings`): `proc_pid_rusage` for its time, to the nearest hundredth of a second, between two `KERN_PROC_PID` readings of its start. A zombie has no time, as in
  `ps`. `ps` counts with `task_info`, which only root may call for most processes, and can print one
  hundredth more for the same process; a reading is only ever compared with another from the same
  source, and a change of source counts as progress. Only for a process the kernel refuses, such as one running as another user, is `ps -p` run,
  for that PID alone. No table of every process is read, so a sample waits only for a process of its
  own that is starting another program. A kernel call cannot be given a time limit, so it runs on a
  thread of its own that the supervisor waits one interval for (`process-read-timeout`); a reading
  that has not returned is not started again for that PID. Elsewhere, or where the kernel cannot be
  asked, one `ps -p` lists them all, which reads every process when it names more than one.
  `cpuQueryTiming` keeps the count, total elapsed seconds,
  and longest elapsed time for CPU queries that returned every requested identity. This measures
  the query and identity checks within a sample separately from the interval between samples.
  `censusTiming` times the census that names the tree's processes (`processes.timed_snapshot` around
  `snapshot`), apart from the CPU query and the interval between samples: the count, failed and slow
  (over one interval) samples, total and maximum wall seconds, the thread's CPU seconds, the same by
  `paths` (`kernel`, the sysctl table read, or `ps`, the fallback), and the `slowest` five. Each of those
  has `wallSeconds` around the census, `threadCpuSeconds` the supervisor's own CPU in it, `callSeconds`
  the sysctl or `ps` call alone, and for `ps` the `fallback` reason (`locale` or `kernel-unreadable`),
  `kernelSeconds` spent trying the kernel first and `childCpuSeconds`. Wall time far above the thread's CPU
  with a short call means the supervisor was not running (scheduler delay); wall time inside `callSeconds`
  means the kernel or `ps` blocked, or the thread was descheduled inside it. Native readings also split the
  sysctl time into `sizeCallSeconds` and `readCallSeconds`, with counts `sizeCalls` and `readCalls`. A warm
  census uses its last successful buffer capacity for one fresh table read, querying its size again only
  when that capacity proves insufficient. No PID is kept in the receipt. On the host,
  `slow-census.jsonl` beside the admission log records censuses over five seconds and pending supervision
  censuses that have reached five seconds, with the supervisor PID, thread ID, load and completed timings
  (including memory pressure where available). It keeps one previous generation and starts no process listing.
  `logUnavailableSamples` distinguishes a missing log from other errors reading its metadata.
  A successful receipt write after an error records the count
  of failed writes under `publicationFailures`. `lastLogUnavailable` and `lastPublicationFailure`
  keep bounded details of the latest errors. These diagnostics stay in the retained receipt,
  whose write counts cover only its own publication.
  The next retained write includes `liveMirrorFailures`, the number of failed delivery attempts
  across destinations for running observations, and `lastLiveMirrorFailure` with bounded details
  of the latest one.
  Other destinations can still receive the observation, and the failure does not reset its quiet interval.
  Stopping rechecks output and CPU, uses the supervisor's TERM and KILL, and reports `Stalled` as
  unmeasured only after the owned tree has ended. That recheck follows the monitor's own inspection
  of the observation that reached the bound, for blockers and with a census, so it does not count the
  time between them as a sampling gap: the stop stands if the processes, their starts and CPU, the
  log and the report files all read the same, and is called off if anything differs or cannot be
  read, the host slept or a clock went backwards. A supervisor's polling share then covers at most
  `SUPERVISOR_WINDOW` seconds, so a long inspection cannot hide work of its own. Blockers are
  inspected once for each state: a lane unchanged since the last inspection keeps what it found.
- **Paused quiet, recorded only.** Beside its own reading each monitor keeps a second one
  (`stall_shadow.Paused`, vocaro/queuekeeper#596) that is never acted on, so that real runs can
  show whether it could replace the reset after a gap. It pauses where the monitor resets: time
  nobody observed counts for nothing, and the next readable sample is compared with the last. The
  quiet time stands if both show the same processes and starts, CPU, log and report files, and
  starts again on any difference. A supervisor's polling share covers at most `SUPERVISOR_WINDOW`
  seconds of a gap. It also starts again after a host sleep, a clock set back, a failed receipt write,
  a stop called off or a gap over `LONGEST_GAP` seconds. It reaches the bound only once the quiet
  time does and the last `UNBROKEN` seconds (the bound, if shorter) had no gap. The retained receipt
  keeps it under `pausedQuiet`: `quietSeconds`, `maximumQuietSeconds`, `resumedGaps`, `reached`
  (how many times it reached the bound), `firstReachedAt`, `firstReachedAfterSeconds`,
  `todayQuietSecondsAtFirstReach` and `progressedAfterReachAt`, with `rules` naming the version of
  these rules. A fault in it leaves only `error` there and changes nothing else. The live copy
  does not carry it. `python3 tools/probes/stall-shadow-summary.py FOLDER...` counts, over the records and
  lane receipts under those folders, where it and the monitor differ; a lane it would have stopped
  that then made progress is the case that rules it out.
  What neither reading can see is work that happens wholly inside a gap and leaves nothing at either
  end: no write, no process there at both ends using 0.01 s, and none born that still runs.
- **Holder activity.** A holder with no lane monitor, such as a bare admitted command, publishes no observation. Its guard
  entry names where it runs instead (`resources.work_place`): `directory`, the working directory
  at admission, and `progressRun`, the progress folder of a runner admitted for a bare command
  (`run_progress.VARIABLE`). `offload_host.holder_activity` stats that folder's files, the newest
  progress folders under `directory`, and its lane logs, counting only changes since admission.
  It reports `quietSeconds` and the `source` that changed last. It has its own copy of
  `run_progress`'s paths because it can't import the toolkit, and a test keeps them equal. It
  reads file times only: it never stops anything. Queue doctor notes a holder whose files haven't
  moved for longer than `merge_queue.unmoved_bound` allows, and makes no finding of it.
- **A holder's quiet bound.** `offload_host.admissions_now` gives each holder whose files it
  reads a `quietBound`, from that Mac's own admission log (`past_holds`, `quiet_bound`): the
  latest `QUIET_HOLDS` (20) holds of the same label that ended `released`, and, once
  `QUIET_HOLDS_NEEDED` (5) are logged, `QUIET_MARGIN` (1.5) times the longest. A quiet interval
  lies inside one hold, so no healthy run of the lane was quiet longer than its longest hold;
  the maximum, not a percentile, is the reading that fact supports, and with at most 20 readings
  a high percentile would be the maximum anyway. The margin allows a run somewhat slower than any
  logged. Five readings is the number `MEASURED_RUNS` uses for a lane's measured time and the
  number the owner asked for before any bound is trusted. The log records no verdict for most
  lanes, so `released` (ended without a timeout, stop or uncertain end) stands for a healthy
  hold. A long hold that ended `released` after a stall raises the bound until 20 newer holds
  age it out. `merge_queue.unmoved_bound` uses the measure when it is at least `UNMOVED_NOTE`
  (`health.SILENT`) and the default otherwise, so a short lane's measure never makes the note
  fire sooner than before, and a Mac running an older version, which sends no `quietBound`,
  gets the default. The note's words say which bound applied and from how many holds. This is
  a display rule. Separately, `progress.policy` selects the same measured bound for an admitted
  leaf lane's default stop, without the display's fifteen-minute floor. With fewer than five
  released holds or unreadable history it reports only. A project's explicit `stall` setting
  wins, including `action: report`. Direct runs and pre-push hooks use the single-lane path;
  groups select each member's policy independently, falling back to the group's holds when the
  member has too few of its own: every member's quiet interval fits inside the whole group hold.
  This happens on the Mac running the work. A self lane's
  wrapper has no default monitor. The monitor counts consecutive readable CPU and log samples,
  resetting after gaps or sleep, and refreshes the process census and rechecks progress before requesting the existing unmeasured
  TERM/KILL cleanup. At the bound, `progress_wait.waiting_on` reads the current parent tree,
  process groups and a bounded `lsof` pipe listing. It names identity-checked possible blockers
  outside that tree in the report, stop and live progress record. Pipe evidence alone never
  authorizes signaling; ownership and settlement remain the supervisor's decisions.
- **A lane's declared quiet bound.** For the doctor's file-activity note, a lane's `unmovedMinutes` (`config.unmoved_minutes`) comes
  ahead of the measure and the default, shorter than the default or longer, as the project knows
  the lane and the admission log can't tell a long healthy hold from a stalled one. `qk run` puts
  it in the lane's environment in whole seconds (`resources.UNMOVED_VARIABLE`), and the lane's own
  admission, or one its command takes, records it in the guard entry as `unmovedSeconds`
  (`resources.unmoved_bound`). It's an environment variable rather than an argument because the
  admission that holds the slots may be taken by what the lane starts, such as `qk unittest` or
  `qk admit`. `qk run` sets it, or unsets it, for every lane, so a lane that declares none
  doesn't pass on an outer lane's, and `host_isolation` drops it so a test's admission doesn't
  record the gate's. `offload_host.admissions_now` gives it as the holder's `unmovedSeconds`, and
  `merge_queue.unmoved_bound` uses it first.

`qk doctor --check-only` skips repairs and invokes only plugin callbacks that opt in through
`plugins.DOCTOR_WITHOUT_REPAIRS`. A read-only callback maps to itself. A normal callback that
repairs state maps to an alternate callback with the same inputs and no repairs.

## The build farm inside

How work reaches another Mac and comes back. The [user guide](user_guide.md#the-build-farm)
covers placement and setup as a user sees them; this is the mechanism, in `remote.py`,
`offload_host.py` and `farm.py`. `qk run`, `qk admit`, `qk remote run` and `qk remote admit` all
send work the same way.

### Checking a Mac before registration

`mac_setup.onboard` uses the SSH destination directly. It asks `offload_host.join` for the hardware
identity without moving any old checkouts. For the platform checks it loads only components of this
toolkit selected by landed configurations. Project plugin paths stay out of the operator process.
`remote.setup` inventories and installs missing formulae under the receiving Mac's setup lock.
The toolchain installer carries the committed core in its bounded request when adding a Mac.
During later installs a receiver without a launcher asks for that core before fetching or installing
anything. Only that reply makes the sender send the same plan once more with the core. The receiver
uses the temporary launcher for exclusive admission and removes it when setup ends.

The same lane trials and exclusions serve both new and registered Macs. A final admitted command
from a landed checkout exercises dispatch even when there were no lanes to try. The receiver checks
its identity again before adopting any old directory. `farm.add` checks for duplicates under the farm
lock and publishes the Mac only at the end.

### Environment registrations

The [farm commands](user_guide.md#registering-environments) run before project plugins load.
Check for inherited lane, admission, dispatch and queue markers before sending a change
and again at the receiver. This keeps commands submitted through Queuekeeper out of the
operator interface. It does not protect an operator's files from arbitrary programs
running under the same login.

`farm.environment_inventory` reads the local Mac and the other parents, including paused
ones. `remote.environments` checks the hardware UUID in both directions. The receiver's
`offload_host.EnvironmentRegistry` uses a separate file in the same directory as Mac
settings. Each change reads it under an exclusive lock and atomically replaces it. The
file revision advances on every write. The registration revision changes only when its
definition, verification or pause changes. Removing and adding a profile cannot revive
an old revision.

Only the physical host knows the baseline identity and live reservation tokens.
`capacity` and `toolchain` can include a versioned public summary. Reading it starts
no provider. A missing field is compatible with an older host. A bad registry leaves
native capacity intact. Compare the portable contract across hosts, allowing each
parent its own capacity, ownership and source.

The receiver takes a trusted adapter for tests. Its `inspect` identifies the source,
and its `disposable` context owns a temporary copy through cleanup. Only that copy
offers `verify`. No request supplies an adapter or verification result. A reservation
must go through the sender's parent pause check (`farm.reserve_environment`) and the
receiver's locked revision, contract, source and capacity checks. A lost confirmation
leaves the reservation held. These checks grant no permission to execute a lane.
Use `core.test_farm_environments` for synthetic examples.

### Tart tool setup

The Mac desktop plugin's `farm_vm.py` adds `qk farm vm setup` and `license`, and dispatches an explicit setup request to
the selected parent. Like other operator commands it executes before project plugins load, from the toolkit's own file
(`providers.vm_setup`); where Queuekeeper has no such plugin, the two commands are not there. It takes the
Mac desktop provider's own `tart_host.py` from [`providers`](#trusted-providers) and uses
`remote.ask` to send that standalone program into the receiving Mac's login shell.
The local command runs the same program. Both ends check operator markers and the
receiver checks the physical hardware UUID before reading its settings. No request
accepts a project-provided executable or release. Ordinary registration and capacity
surveys do not invoke the program.

`Tart.plan` is read-only discovery. It reports the operator policy, platform,
installation identity and observed CLI capabilities, or the fixed approved release.
`planId` hashes the canonical JSON of those facts, including the profile, host and
explicit installation request. `Tart.apply` recomputes it under a per-host setup lock
before downloading and again before activation. A second setup that observed an older
state can request a fresh plan. Both the archive digest and the signing requirement
are pinned in `tart_host.RELEASE` with their upstream sources. Update both when adding
a release; tests use only synthetic archives, never the real download. The archive
is unpacked without links or special files, and the app's metadata, signature,
Gatekeeper assessment and CLI are checked before the new generation is selected with
an atomic pointer replacement. The prior generation remains on disk. Neither the
installer nor discovery owns or modifies guest storage. An execution provider must
still verify its actual environment, network and other capabilities before a run.
Use `mac_desktop.test_tart_host` for synthetic discovery, installation and dispatch.

### Baseline journal operations

`offload_host.BaselineJournal(registry)` is the only writer of `baselineSetups`,
`baselineQuarantines`, `baselineRecoveries`, `baselineRecoveryBindings` and `doctorReplacement`.
A provider observes and operates the resources, then reports what it saw through one of these.
Each operation takes the registry's writer lock once, checks the journal it is about to change
under that lock, and replaces the file atomically. A refusal raises `ValueError` and leaves the
file as it was, except as noted for `publish_verified`. The operations grant no authority: the
caller checks the operator markers and takes admission first.

| Operation | Inputs | Durable effect | Refuses, keeping what was there |
|---|---|---|---|
| `reserve` | resource name, profile, reviewed registration revision, cost, admitted slots and model, storage, network, image, recipe ID, `existing`, `staging`, `staged_from` | one setup record charging the Mac, owned by this process, and the `baseline-setups` marker | an unsettled setup, a changed or leased registration, a pending replacement, an existing resource that is a ready baseline, or a budget that no longer fits or has changed |
| `bind_resource`, `bind_staging` | name, observed `[device, inode]` | the identity in that setup | no setup of that name |
| `release` | name | removes the setup and its charge | no setup of that name |
| `publish_pending` | name, profile, revision, capacity, contract | registers the managed candidate as pending and releases the charge; a registration that changed, or is verified or leased, is left alone | no setup of that name |
| `publish_verified` | name, profile, revision, source, identity, ownership, capacity, contract, measured facts | activates the baseline and releases the charge | no setup of that name. After a changed, leased or repairing registration it releases the charge, activates nothing and then raises |
| `recover` | name, and the reviewed recovery: `journalId`, `boot`, `disposition`, `profile`, `preserved` for a quarantine, `binding` for a proven device-number change | a recovery receipt, a quarantine record for `quarantine-candidate`, any binding, and releases the charge | a changed setup record; before a quarantine, any lease, ready registration of the resource or live attempt |
| `reserve_replacement` | registration key, revision, recipe digest, cost, supervisor | a `doctorReplacement` fence with its charge, reusing an interrupted fence's nonce | a changed or leased registration, another recipe or cost, a supervisor not proved gone, or no room |
| `activate_replacement` | key, revision, fence, source, identity | activates the replacement and removes the fence and probe verdict; the old baseline stays | a changed or leased registration, another fence, or an identity the adapter does not confirm |
| `release_replacement` | key, fence | clears the fence's owner, keeping its nonce and charge | does nothing if the fence differs |

`journal_id(setup)` is the digest a reviewed recovery plan binds. A failed or interrupted write
leaves the last good file. `reserve` writes its marker before that file, so a reservation
interrupted on a Mac whose journal has never held a setup makes later reads fail closed.
A provider that dies or cannot confirm a stop calls nothing, so the charge and the evidence stay.
A runner stage reserves with `staged_from`, the fingerprint it starts from. When that is where the
candidate's history ends, recovery adds a `stage-interrupted` event for the boot that never reported.
It approves nothing: a later `staged` event with all its observations is still needed. Any change made
to the disk between the interruption and the recovery is accepted with it, which the event's name records.
An interrupted first boot gets no event, since it may have left a half-installed guest.
`architecture.test_registry_ownership` fails when a plugin uses a journal writer of
`EnvironmentRegistry`, or core code outside the host program uses its private context manager.
The plan and reattach programs sent over SSH leave this class out.

### Tart baseline setup

An explicitly approved `firstBoot: provisioned` fresh CLI recipe uses a fixed
native macOS 27 helper with the Virtualization entitlement. It locks the exact
standalone Tart configuration using Tart's storage and POSIX configuration locks,
then calls Apple's guest provisioning API only for the initial administrator.
The native process generates the credential and presents it to the console
operator without transmitting it through process arguments, logs or a file.
The plan pins the helper source and generated guest installer along with the
reviewed read-only bootstrap artifacts. `tart_provisioning` binds that first
boot to the untouched restored generation and refuses additional first boots.
The guest installer requires the dedicated virtual guest administrator, verifies
its materials, and uses an interactive no-echo password prompt for the standard
account. `provisioned-desktop` generates that account's password on the parent Mac
(`tart_bootstrap.desktop_password`), hands it over in the private bootstrap share and
keeps it beside the candidate's record; the plan does not hold it. `qk farm vm license`
records the owner's acceptance by Xcode archive digest in `xcode-licenses.json`, and the
generated installer, whose digest the plan pins, applies the license. A native plan is
refused without that record, so the guest never asks. Only a typed `agree` at a terminal records it. Applying an attended step to
another Mac runs the ordinary `--host here` command in Terminal there
(`farm_vm.on_desktop`), so every console check still applies and a lost SSH connection
does not stop the guest. The host supervises the first
boot and records an attended transition only after the native guest's explicit
stop marker and confirmed command exit. Every wait for a person in the native window is a
`PersonWait.Need` in `main.swift`, ended by the one limit there. The installer starts such a wait by
writing its fixed name in the status folder and ends it with `working`; when a wait ends the boot,
the helper prints its name in a fixed line, and `tart_first_boot.NEEDS` words the error. A new
question in the guest needs all three. Changing these sources changes only later plans: a VM's
recorded first boot keeps the digests of its own time. The manual boot has only
`tart_baseline.ATTENDED_LIMIT`. Cancellation before boot or after a
confirmed shutdown does not qualify the candidate; a lost marker retains its
admission and setup journal. The manual boot is also supervised so its process
record can support recovery. The installed tools and standard identity still undergo ordinary CLI
runner staging and baseline qualification.

The guest setup branch of `farm_vm` uses the receiving toolkit's own Mac desktop
provider, `tart_baseline.py`, and verifies the requested parent UUID there. The
receiving Mac's operator recipe supplies the private image, tool and permission
contract. Plans pin the registration revision, physical resources, recipe digest,
provider identity and stopped template fingerprint or Apple restore image identity.
The restore-image reader compiles fixed Swift source in private temporary staging
and ad-hoc signs only that executable with the Virtualization entitlement required
by Apple. It checks the signature before reading metadata and discards the helper.
The provider recognizes the first-boot option through actual Tart and OS capability
checks, then leaves credentials and tool preparation to the operator within the guest.
The native first-boot window keeps the temporary administrator setup password in its
private host-side controls. Its one-row toolbar reveals it in an anchored popover
on demand, masks it on timeout and window or application deactivation, and clears
it on termination. New native CLI first boot uses the disposable setup password; the reviewed
installer changes it through local OpenDirectory to a random, discarded credential
and verifies both the new password and rejection of the setup password. A root-owned
read-only receipt binds the reviewed installer, restored generation and local admin record, and is
required during staging, qualification and each fresh attempt. Interrupted rotation
requires a new candidate. Earlier native first-boot proof remains valid. The operator may also explicitly type the credential, the
reviewed installer command, or one bounded printable ASCII clipboard snippet
through the owning `VZVirtualMachineView` only.

The helper also opens the reviewed launcher by itself (`openInstaller`). The framework
reports nothing about the guest's screen, so `LaunchStep` types Finder's Go to Folder and,
on every other attempt, Spotlight and Terminal, until the launcher answers. The answer comes
through a second share, `status`: an empty folder private to the boot and the guest's only
writable one. `SetupSignals` looks only at whether fixed names there are regular files and
when they were written, never at their contents, and they decide nothing but the typing, the
status line and what `/usr/bin/say` says. These steps type no credential. The launcher
gives `sudo` the public, disposable setup password (`tart_bootstrap.SETUP_PASSWORD`).

The helper constructs the full
ANSI key sequence before delivery, checks the supported host layout, live guest
identity and focus before each paced key edge, and cancels when focus or activation
is lost. Left Shift includes its device-specific flag; cancellation releases only
pressed synthetic keys in the original still-running guest view. No host events are posted, guest fields are selected by the operator, and
the helper cannot confirm the guest's keyboard layout or received text. After applying the reviewed plan, the helper starts without another prompt. The
window-local default-on shortcut toggle lets the same focused guest view consume exact Command-V and request
clipboard typing only on observed Command release within three seconds; a missing
letter key-up cannot delay the action, and its autorepeat is suppressed. Focus loss
or an incompatible modifier cancels the request. Both paste actions check the live
context before reading plain text. Password delivery uses slower edge pacing and
suppresses physical Return or keypad Enter until delivery completes; the operator
submits separately. The offline Xcode extractor reports elapsed time and exit status
and waits for its child on interruption. Routine tests exercise credential visibility,
offscreen toolbar sizing, keyboard encoding and shortcut release/cancellation
without booting a guest or reading the clipboard.

New provisioned CLI bootstrap plans also pin a generated executable Finder
launcher on the read-only share. The launcher embeds the reviewed installer
digest, verifies the guest administrator and installer before invoking guest
`sudo`, and runs only the same reviewed script as the manual command. Existing
attended evidence without a launcher remains valid. A changed launcher or
incorrect executable mode is refused during staging before first boot. The CLI installer keeps a root-owned guest checkpoint bound to the
virtual hardware identity, administrator GeneratedUID and exact reviewed installer
bytes. A repeated Finder launch validates the checkpoint and presents a simple explicit
continue/cancel choice. Resume starts only after the completed toolchain checkpoint.
Initial absence of the local account is checked before the checkpoint is created;
the installer then records `account-started`, and only an account with that record may have
its password set again after an interruption. Any other
manual account recovery requires local standard-account checks and authentication
from the non-root administrator. The RPC phase binds the authenticated account GUID
and UID, refuses conflicting artifacts, and never reinstalls completed toolchain steps.
Older stopped first-boot evidence remains valid without a new checkpoint.

The explicit `firstBoot: provisioned-desktop` variant is confined to new
fresh-provisioning GUI recipes with a protected desktop service approval and
disconnected networking. Native first boot uses the same reviewed helper and
administrator rotation, with a separate fixed `qk-desktop-first-boot-v1`
material marker and service/installer digests bound into the generated
bootstrap script. The script securely prompts for a guest-only standard user
password for later attended login, checks the actual standard UID and approved
root-owned Python executable, and installs the broker before administrator
rotation and shutdown. For the canonical Python.org versioned framework path,
the installer opens the complete directory chain without following links and
validates root ownership, the regular single-link interpreter and its pinned
digest before removing group/other write bits from only `Versions`, its selected
version, `bin` and the pinned executable. The installer subsequently checks the complete path again;
the protected service installer independently applies its own deployment checks.
The administrator rotation helper is compiled against the reviewed Xcode's explicit
macOS SDK in private staging before protected service installation and before
the rotation checkpoint. A missing SDK or failed compile can be retried from the
authenticated account checkpoint. Once rotation starts, interruption still requires
a fresh candidate.
No system privacy grants, account sign-in or automatic
login are introduced. Historic CLI evidence and its recipe remain distinct.
The explicit desktop preparation plan allows a bounded attended runner-staging
window, while qualification/probing and workload dispatch retain their ordinary
independent guard requirements. Sanitized protected status remains evidence of
scoped observations even if fresh provisioning refuses.

The optional `tart_guest_copy.py` builder compiles the reviewed GUI-user-only
companion and shared bounded wire protocol. An explicit `copy-companion` manifest
entry pins the reviewed source and binary; the native bootstrap plan stages them
with a digest-checking Finder launcher and provenance record. Older evidence
and profiles without a companion remain valid. The host connects to the original
VM's existing virtio socket only after an explicit Copy click, uses a fresh
challenge and a bounded acknowledgement/reply, and prompts the operator to press
Command-C in the guest. The companion examines the guest pasteboard only during
that one request, requires a changed `changeCount` and one plain-text item, and
never writes a guest clipboard or installs a persistent service. The arm request carries a fresh salted exclusion digest, so the guest can refuse
the setup credential before returning text without receiving its plaintext.
The host accepts only the matching reply while focus and identity still hold, checks
the exclusion again and never reads its pasteboard in this path. Tests exercise the wire
format, stale or mismatched replies, limits, cancellation predicates, compiled
companion refusal and offscreen layout without accessing a real clipboard.

`Baselines.inspect` fingerprints the three private files of a standalone baseline
and requires a stopped VM. The fingerprint names their volume by its APFS UUID, never by
the current device number, which a restart can change. A managed candidate's record keeps
that UUID in `volume`. An older record has none, and its history was fingerprinted with
the device number in `directory`: `write_origin` or a reviewed `--confirm-identity` adds
`volume` and keeps that number in `device`, so `Baselines.identify` still reproduces the
history. An inode match alone is never accepted as proof for such a record. The disposable qualification obtains exclusive physical
host admission and checks the environment budget again. A pending baseline cannot
take an ordinary environment lease, so setup records its own generated resource
and physical charge with `BaselineJournal.reserve` before
creating a resource. `environment_reservations` and `environment_placement` account
for this charge. A missing journal after its indicator was written is fail-closed.
The setup record is removed only after a stopped managed candidate is confirmed,
or after a qualification clone is confirmed absent. The original is never started.
The explicit recovery plan compares the saved boot and directory incarnation; a
subsequent boot fences the earlier process. Recovery holds the existing setup charge
and refuses an unconfirmed incarnation. It cannot publish a qualification result.

The guest runner's pinned digest and explicit protocol provide the probe's interface.
It uses Tart's guest transport with no host filesystem sharing and an isolated network
configuration. Output is compared with the approved typed facts and is not copied from
the runner into the registry. After teardown and a further baseline identity check, the
registry's normal atomic write records the measured contract and generation. A later
execution provider must compare that baseline ID before cloning. The old registration
and source persist until a replacement has verified; a profile with live leases must
drain before changing its source. Use `mac_desktop.test_tart_baseline` for synthetic
plans, interrupted qualification, idempotence and replacement. Real guest qualification
and permission measurements belong to the operator pilot.

#### Packaged CLI runner and candidate staging

The Mac plugin packages `guest_runner/main.swift` and the explicit
`tart_runner.py` builder. The artifact is a single arm64 Mach-O executable built
with a macOS 13 deployment target and macOS system libraries. The builder and
both receiving host validators require absolute system-library load paths for
this version and verify its code signature and pinned digest. Manual runner
versions continue to use their existing recipe contract.

The packaged `qk-cli-8` runner reports scoped native observations separately
through `baseline-diagnostics`. Its `baseline-probe` still implements the original
typed qualification protocol and refuses when any fact is unavailable. It verifies
the executing standard identity against the local directory record and effective
groups, queries the visible file keychains through Security without exporting
keys, and checks the primary console, filesystem mounts and interface addresses.
It does not read the private Accounts or TCC databases. The independent parent
checks the OS, Xcode, Python, artifact and disconnected socket. No account, key or
database records are transported. The earlier `qk-cli-1` and `qk-cli-2` runners are retired.

`--prepare-template` uses the existing setup journal to copy a stopped original
into a generated managed candidate. Its private origin record pins the source
fingerprint, recipe and directory incarnation. `--prepare-bootstrap` accepts an
owned stopped candidate or refuses. It pins the operator's private artifact
manifest, copies only reviewed local bytes into an owned staging directory and
attaches that directory read-only during one explicitly attended, disconnected
Tart boot. The operator applies the plan at the receiving Mac's console. There is
no RPC prerequisite for this boot. Agent, Python and Xcode installers remain
operator-reviewed, and the guest's local accounts, licensing and launch daemon
approval are attended operations. The generated daemon runs only RPC under the
standard test account. The reviewed bytes and daemon digest are recorded as
offered materials after the stopped candidate is confirmed; this is not an
installation or qualification receipt.

The stage journal binds the temporary directory and candidate to their concrete
incarnations. Stopped recovery fences an interrupted supervisor using the
existing boot identity and removes only the confirmed staging directory. An
unconfirmed stop retains the charge. `--prepare-runner` validates the standard
RPC login, installed agent and daemon digests when attending bootstrap was used,
OS and Xcode builds, Xcode first-launch status, and Python before sending bounded
runner bytes through the private guest-agent socket. The guest installer publishes
the approved runner exclusively in the standard guest login's home. The host
checks its installed digest, dependencies and signature before reading scoped
diagnostics. For the staged RPC daemon it confirms the native runner's direct
parent executable path as well. A differently installed runner, a symlink or
unsafe ownership is refused. Neither preparation action activates a baseline;
the disposable qualification remains the sole activation path.

##### Native CLI observation limits

The existing protocol requires a standard login and affirmative evidence for
guest-wide personal accounts, reusable signing keys, pre-consent or signed-out
state, GUI grants and absence of a console. These properties cannot be established
together by a standard, disconnected macOS process using the documented interfaces
available to this implementation:

- Apple documents the initial local user as an administrator and a standard
  account as one created by an administrator. Even managed Setup Assistant
  configuration of a standard account requires a managed administrator. A second
  local login is therefore normal; its existence neither proves nor disproves
  personal accounts. Apple documents Apple Account and Internet Accounts state
  in each login's System Settings, rather than an aggregate standard-process
  inventory. The [local account guide](https://support.apple.com/en-ie/guide/mac-help/mchl3e281fc9/27/mac/27),
  [managed account configuration](https://support.apple.com/en-bw/guide/deployment/depca092ad96/web),
  [Apple Account sign-in](https://support.apple.com/guide/mac-help/sign-in-to-your-apple-account-mchla99dc8da/mac)
  and [Internet Accounts](https://support.apple.com/en-gb/guide/mac-help/mh35565/27/mac/27)
  scope the supported observations.
- The data-protection keychain separates keys and credentials by app access
  groups. Security queries can enumerate the groups authorized for the calling
  code, not arbitrary other app groups. Apple also documents that the
  data-protection keychain is only available in a user login context, unlike a
  daemon. An empty file-keychain query cannot prove the absence of keys in these
  other domains. See [TN3137 on macOS keychains](https://developer.apple.com/documentation/technotes/tn3137-on-mac-keychains?changes=_9_5&language=objc)
  and [keychain access-group scope](https://developer.apple.com/documentation/security/ksecattraccessgroup).
- Accessibility authorization is an observation of the calling process,
  screen-capture authorization has a process-scoped preflight, and automation
  is subject to the user's privacy controls. These cannot establish guest-wide
  authorization history. Apple requires explicit authorization for access to
  protected data and automation. See [Accessibility trust](https://developer.apple.com/documentation/applicationservices/1459186-axisprocesstrustedwithoptions?changes=_6),
  [Screen Capture preflight](https://developer.apple.com/documentation/coregraphics/cgpreflightscreencaptureaccess%28%29),
  and [macOS app data access protections](https://support.apple.com/en-mide/guide/security-pdf/secddd1d86a6/1/web/1).
- The documented console-user API may report no value on either an error or
  absence of a user, and it only covers the primary console. It cannot establish
  absence of other or fast-switched sessions. See
  [SCDynamicStoreCopyConsoleUser](https://developer.apple.com/documentation/systemconfiguration/scdynamicstorecopyconsoleuser%28_%3A_%3A_%3A%29).

Tart 2.43.0 selects a default shared network while restoring the approved local IPSW
([upstream report](https://github.com/openai/tart/issues/1499)). Restore traffic
has not been measured.
The disconnected link is installed on subsequent first boot, staging, qualification
and workload boots. An independently pinned Apple restore image, disconnected host link, reviewed
offline artifacts, recorded candidate generation and dedicated local setup are
useful provenance. They establish which bytes were offered and who the observed
RPC process runs as. They cannot establish that no process has generated or
retained a private key, that no other app access group contains an identity, or
that there has never been a privacy authorization. The packaged observer reports
those facts as unknown and the existing protocol refuses them. Granting Full
Disk Access or accessing private store formats would change privacy state or
depend on unsupported implementation details and would still fail to provide the
documented access-group inventory.

The owner approved the separate fresh-provisioning mode in #584. The current
runner's explicit `baseline-probe fresh-provisioning` operation requires the
standard test identity, observed RPC parent executable, local mounts and disconnected
addresses. It preserves unknown observations and rejects known visible signing
keys or a primary console user. The host also checks the actual installed agent
and launch daemon, OS, toolchain and first-launch status, Python, runner digest,
signature and dependencies. Host evidence binds the approved local IPSW, recipe
policy, Tart identity, actual restore and supervised offline material delivery
to a chain of stopped fingerprints. The final staged event binds the supported
observations and exact generation. A separate disposable qualification clone
must succeed and leave the source unchanged before the registration publishes
the provenance ID. Every attempt rechecks this evidence before cloning and the
native observations before delivering a workload. The origin record is private
host state, not submitted by a project; approved attended guest actions remain
operator-supervised. The strict protocol still refuses unknown guest-wide facts.

The separate CLI-only `systemKeychain: allow-system-records` opt-in must
match the lane requirement and private recipe contract at placement and
receiving admission. Restore policy identity excludes this observation-only
field so an intact, previously unqualified candidate can use newly reviewed
staging. The staging history records the classifier digest and validated
categories, and a new policy requires a new staged event. The matching
provisioning ID, contract and private recipe are checked before each clone.
The existing pinned runner supplies all other scoped diagnostics. The
classifier checks each search-list entry and the known test-login locations,
without retrieving key contents or attempting authentication. Unavailable
or ambiguous categories refuse the new policy. A missing search-list entry
is explicitly unobserved and never asserts guest-wide key absence. Strict
observations retain their original checks. A desktop profile accepts a visible
private key, since macOS creates some itself, and instead refuses a signing
identity that the helper finds from inside the signed-in session.

Provider staging and the inner guest command use the canonical private
guest directory. macOS temporary path aliases must resolve to the same
selected project before the inner CLI checks its lane. The physical receiver
watches the sender's raw input descriptor; the sender holds it open until
the receiver exits, and a disconnect still cancels the owned attempt. A
guest startup failure can retain its bounded authenticated stream when the
inner lane never produced an artifact. A missing source receipt prevents a
test verdict.

Project VM placement is an additional restriction on the existing farm survey
and the receiver verifies the origin-relative choice. Project concurrency uses
the common Git repository's durable isolation dispatch journal under an exclusive
lock shared across its lanes, worktrees and queue workers. Unconfirmed releases
remain charged independently of the receiving physical Mac. The optional cap
supplements each physical Mac's own admission and environment journal. A project
that initiates runs from independent Git repositories needs separate coordination;
use one originating repository for its farm. Finer test or batch boundaries are
explicit independently runnable top-level lanes; selecting these lanes together
does not combine their disposable instances.

Actual RPC-only daemon behavior across supported macOS releases, complete
operator-supervised preparation, and the scope of the native observations need
an approved disposable pilot; the user guide lists the
[setups tested so far](user_guide.md#tested-isolation-setups). Measure baseline full-disk fingerprint
reads before and after local Tart clone creation separately from clone operation,
boot, workload and disposal. Compare logical image size, physical disk growth
and admission reservations. No live result is implied by synthetic fixtures.

For [#586](https://github.com/vocaro/queuekeeper/issues/586), extend the same
`guest_runner/main.swift` command dispatcher with the `desktop-v1` and
`desktop-work-v1` operations described below. Keep the CLI probe independent
of the console service. Any additional executable dependencies or service
artifacts need explicit pinning and receiving-host verification. Increment the
runner version when changing its binary or protocol, package all required source,
and keep the operator's review of the private recipe and delivery separate from
ordinary project work. The CLI probe cannot advertise desktop capability.

Use `mac_desktop.test_tart_runner` for the compiled synthetic protocol, scoped
observation fixture, artifact build and exclusive staging tests, and
`mac_desktop.test_tart_baseline` for the owned candidate lifecycle. These tests never
run the native observation functions against the real host or start a VM.

### Tart disposable command attempts

`queuekeeper_mac_desktop.tart_attempt` implements the lifecycle of a clean VM command
attempt. Discovery uses `Tart.plan` without requesting installation. The provider
compares the private registration and recipe revision, fingerprints the stopped base
using `Baselines.inspect`, and checks the separately writable config, disk and NVRAM
incarnations of the clone before starting it. A private host-side record binds the
lease marker, source fingerprint, concrete directory and file identities, Tart executable
and boot supervisor. The record's outstanding creation and launch intents deliberately
quarantine a crash whose mutation cannot be fenced. An interrupted delete does not
certify absence. The provider never operates on a clone found solely by its name.

The command-line path only supports the approved disconnected Ethernet link (`--net-fd`)
and disables the audio, clipboard and USB integrations without adding host shares or VNC.
Tart's `exec` uses its clone-local Unix control socket and the guest agent over virtio-vsock.
The provider checks the socket's owner and the clone directory's privacy, challenges
that channel, and independently validates the standard UID and groups, OS build, Xcode,
pinned baseline runner and starting-state probe before shipping project bytes. The trusted
`tart_guest` bootstrap stages the selected toolkit and workload and invokes `guest_main`
in a new guest process. Keep the operator's inventory protected against concurrent manual
VM changes. Network-none is enforced by the parent because it never attaches the other
socket endpoint to a network. The contract's `network` field
stays so that a registry another version wrote still reads, but nothing runs a value other than `none`.

`isolated_wire` serializes trees and bounded byte transfers as data. `isolated_transport`
uses a trusted receiving toolkit and a host-key-verified SSH connection to the physical
parent. The original attempt and dispatch IDs identify the response. A sender keeps the
connection's input open after the request so a disconnect cancels the receiving supervisor.
The same `receive` path owns admission and allocation for local and remote work. The
sender never invokes a guest's control socket itself. Output frames are bound to the
attempt and retained as partial logs if the connection or job stops before the final
receipt. Before returning a command status, the provider retains the returned evidence on the
physical parent. The common executor checks the lane receipt, and the attempt releases only
after stop and exact removal.
Use `mac_desktop.test_tart_attempt` for synthetic guests and `core.test_isolated_execution`
for local and remote workloads. No test boots a real guest.

`tart_probe` owns what a strict guest's `baseline-probe` must answer. Qualification and each attempt run their own
probe, supply their own network expectation (the reviewed plan's, or the recorded recipe's contract) and word their
own refusal, then compare the whole answer. Add an expected field there; `architecture.test_tart_probe_contract`
fails when a phase states one itself, and `mac_desktop.test_tart_probe` holds both phases to the same cases.
Fresh-provisioning observations have their own schema in `tart_runner`.

### Guest desktop runner

The optional `desktop` recipe is private to the receiving Mac and covered by its recipe
digest. See [operator qualification](user_guide.md#qualifying-a-guest-desktop).
`tart_baseline` runs the same guarded scenario as an attempt before publishing a
`desktopProtocol` label. A GUI declaration alone does not qualify. The sender filters
offers before packaging. The receiver checks the committed lane, registration revision,
private recipe and measured protocol and takes a guest GUI admission. A CLI request
cannot use a qualified desktop profile. No host foreground hooks participate.

Fresh-provisioning profiles retain the approved image and stopped-generation
checks. The scoped `baseline-probe fresh-provisioning desktop` operation permits a
dedicated test user's console, while the ordinary fresh-provisioning probe refuses
an observed user session. The resulting observation alone cannot publish
`desktopProtocol`. Qualification still exercises the scenario, launcher and
restoration in the disposable clone, and the receiver repeats the guarded
scenario for each attempt. Registrations claiming fresh-provisioning GUI support
without a recognized independently measured desktop protocol are refused.

The packaged runner also supports read-only `desktop-diagnostics`. This checks
the standard test identity, the console session and scoped display and permission
preflights. Independent, explicit console and registry readings are required
to establish a scoped unlocked observation. It never requests permission or
claims a capture. Only the attended stage requests permission: once `qk-test` is signed in,
`attended_desktop_status` sends the authenticated `permissions` operation, and the helper has
macOS ask its own questions. The broker refuses it for a picker baseline and after any lease.
A running process does not see a new Screen Recording grant, so the broker restarts its idle
helper when that grant is all that is missing. `tart_desktop_service.missing` words what the
operator still has to do.
The packaged qk-cli-8 operations `desktop-v1` and `desktop-work-v1` relay
bounded requests through a fixed Unix socket to the optional root-owned broker
in the disposable guest. The relay does not hold the key. The root broker
authenticates the actual Tart daemon's child and a fresh challenge using
HMAC-SHA-256 with the operator's private per-baseline service key. The parent
authenticates every reply and each workload frame, so a replaced same-UID
relay cannot forge native evidence. The root journal, launchd job, native
helper, Python bootstrap and secret are inaccessible for writes by project code.
The hardened helper runs under the dedicated standard user in its real GUI
bootstrap domain on an inherited pipe; the root broker launches the approved
isolated Python workload as that standard user without the lease key or
authentication envelope. Disconnection, stale challenge, guard interruption,
unknown process state or an unconfirmed restoration yields no verdict.

`desktop_service.Service` is the durable command coordinator. It journals
original state before native mutation, checks operation order and binding,
consumes each challenge once, fences work and watchdog checks, and records each
completed restoration step for retry. A restarted broker latches interruption.
It refuses to claim quiescence after losing ownership of a live process tree.
The parent still owns clone disposal. `tart_desktop_service` builds and pins the
offline payload and installer, using the same native artifact as the scoped
CLI probe. The attended installation/removal tool is intentionally separate
from routine gated execution. See the [user guide](user_guide.md#prepare-the-protected-desktop-service) for approved
installation and recovery. This service uses no host foreground hook.

The native helper's authorized UI path independently queries the frontmost
process, its visible Quartz window and matching Accessibility focused window,
uses a real no-prompt Apple event and checks the actual ScreenCaptureKit
frame metadata and pixels. One ScreenCaptureKit stream remains active throughout
the lease. The helper checks the age of actual advancing complete frames and
latches a blank or stalled interval even if later frames recover. A static or
unsupported stream that cannot produce advancing frames refuses. It keeps an
asynchronous focus, sleep, session and display interruption latch with an
independent visibility watchdog and rechecks local mounts, network addresses
and permissions. Visible system permission or notification windows on the
display cause refusal even outside the target's bounds.
It creates and verifies a guest-only display assertion. It recognizes a notification or a
question by the program that owns the window (`systemWindow`), because the window list gives the
owner's name in the user's language and as "Notification Center", with a space. It does not ask
for Do Not Disturb: that needed System Settings open on one pane in every clone, and a layout
that differs between macOS releases. The host has the clone's target opened first
(`tart_desktop_service.open_target`), a step at a time. These specific native observations and
their behavior on approved guest builds still require physical qualification.


`queuekeeper_mac_desktop.guest_desktop.Desktop` defines the exchange with the operator's
pinned runner. The runner must own a persistent service in the actual console login,
isolated from project code. Both commands below run through the owned clone's private
`tart exec -i` channel. Service installation is an explicit attended disposable
guest step, separate from qualification and ordinary lanes.

- `RUNNER desktop-v1` reads one bounded authenticated JSON request and returns a
  signed JSON reply (64 KiB limit).
  Echo the protocol, attempt, lease, fresh challenge and operation, then the session,
  runner PID, target and fixture as they become bound. No guest-supplied command or
  path is executed by the parent. Report permission prompts as `prompt` with the grant
  name. Return no private filenames, notification contents or account identifiers.
- `reserve` atomically acquires the login's exclusive lease, saves restoration state,
  checks the dedicated console UID, maintains the virtual display assertion, suppresses
  notifications and binds a single owned process by bundle, UID, PID, start and window.
  Refuse locked or sleeping sessions. Before each operation and throughout the workload,
  fence input and capture against that binding, frontmost process and lease. Latch any
  interruption even if focus returns. On loss stop work and refuse further input.
  `inspect` and later readings require advancing frames and, for authorized profiles,
  a successful automation event, an Accessibility query and a 16 by 16 RGB sample
  from the visible target window captured by that runner. Discard samples after checking.
- `stage` exclusively creates the supplied bytes in private guest scratch space. Verify
  file identity, type, link count and digest again when using it. For Books, `library`
  reads in-app state. `import` must recheck `ifLibrary` immediately before opening
  `only`. `read` uses VoiceOver and fresh published speech tied to that book and window.
  Reject an automation banner or speech synthesized from expected text. The picker
  fixture instead reports its own panel and import observations in process without
  requesting permissions. Only `cancel` may follow `open-documents`. Verify the
  `open-scratch` candidate again before `select`.
- After `before-work`, `RUNNER desktop-work-v1` accepts the ordinary guest request
  with a bound `desktop` work request and trusted `bootstrap` source. Validate the
  live lease before invoking the bootstrap with isolated Python in the guarded login.
  Pass the request on stdin and relay the normal challenged output frames. Keep the
  service and control requests outside project reach. Stop the process tree on guard
  loss or disconnect. `after-work` independently confirms the work challenge, login,
  exit status, uninterrupted guard and quiescence. During qualification the same
  launcher runs a small UID and challenge probe in place of the project bootstrap.
  Report a prompt during work in a challenged frame containing `prompt` and stop.
  Only the guarded project bootstrap consumes the
  desktop lane flags before native hooks could acquire a second foreground lease.
- `restore` stops remaining work, restores VoiceOver first, removes only the journaled
  fixture, checks the library, restores focus and notifications and releases the
  assertion and lease. Journal intent before mutation and make restoration idempotent
  by attempt and lease. A recovering parent may have only those identifiers. Refuse
  changes without ownership. The parent tries restoration even after cancellation and
  still disposes the clone on any error. A command exit alone cannot publish a pass.

The separate instrumented picker fixture is built from `guest_runner/picker.swift`
and the same native observer source. Its build tool `queuekeeper_mac_desktop.tart_picker`
produces an ad-hoc signed, hardened-runtime app with a fixed bundle identifier
and a digest manifest of every regular bundle file. The tool builds locally and
does not install or launch the app. The optional `pickerArtifact` object in a
private picker recipe pins the local app path and complete manifest. The normal
managed `--prepare-runner` plan validates the bundle and stages its exact files
through the same disconnected agent channel. It cannot overwrite an existing
bundle or certify a partial installation. Receiver qualification and each
attempt verify the installed manifest, code signature and system dependencies.
The qk-picker-2 app additionally accepts bounded commands on an inherited pipe
opened by the root broker. Its attempt, lease, fixture and fresh challenges
are bound to one exclusive in-process state machine. The protected desktop
payload includes a second root-owned copy of the reviewed bundle with its
complete manifest. The daemon verifies the bundle's root ownership, exact
file digests and hardened signature; the authenticated status binds that
manifest to the parent's recipe. The broker forwards commands and validates
replies independently of project code. Its scratch helper runs as the
standard user, creates a private lease directory and one exclusive regular
file using parent-relative, no-follow opens, and records the verified
file's device and inode in the root journal. Restoration checks that same
identity and digest before unlinking, and an absent verified file can be
confirmed again. An interrupted staging operation with unknown file identity
requires clone disposal.

The picker opens a Documents panel, invokes cancellation and requires the
actual cancellation completion before opening the scratch panel. The positive
panel permits only its verified candidate. AppKit's selected URLs are
read-only. The driver attempts selection with an app-local event directed to
the owning key panel, requires the exact selected URL, calls OK and verifies
the actual completion and fixture again. It refuses unsupported panel behavior
or timeout. The harness reads no Documents files and requests no privacy
grants. Its one-shot comparison mode is retained. Apple documents that
macOS draws Open panels in a separate process and adds access according to
user selection. Consequently an app-local selection event may not work on
a particular system build, and the panel's observation alone does not
establish the separate responsible process or pre-existing Documents consent.
See [NSOpenPanel](https://developer.apple.com/documentation/appkit/nsopenpanel)
and [accessing files from the macOS App Sandbox](https://developer.apple.com/documentation/security/accessing-files-from-the-macos-app-sandbox).

The native broker refuses picker reservation before launching the app because
there is no supported scoped preflight for the undetermined Documents privacy
consent decision. A direct Documents access could itself change consent or
raise a prompt. The authorized-UI Focus observer also uses Accessibility,
which the separate pre-consent baseline must leave unapproved. Do not use the
private TCC database or grant Accessibility to establish those facts. An
independently approved observer that can establish untouched consent,
notification suppression and responsible remote-panel ownership without
changing permissions is required before the native picker can be enabled.
The production driver and supervisor are exercised together with a synthetic
native observation boundary, which cannot qualify a live profile.

For Books, an authenticated diagnostic reads the recognized Account menu
in the identified system Books app when it is the guarded console target.
A sign-in or sign-out indicator is scoped to that menu. Books uses separate
account and iCloud synchronization settings, and hidden purchases can be
omitted from its library view. A visible empty grid cannot verify the entire
library. The installed Books app exposes no scripting dictionary for library,
account or sync state. See [Books sign-in](https://support.apple.com/en-ca/guide/books/ibkf3a2b450-d05f-419e-8fe0-fa1ae7da6048/9.0/mac/27),
[Books iCloud synchronization](https://support.apple.com/en-euro/guide/icloud/-mm3941ae3362/icloud)
and [hidden purchases](https://support.apple.com/en-ca/guide/books/ibks888f2d84/mac).
The native reservation therefore refuses the Books profile before staging or
import. A supported, independent observer or an explicitly reviewed change
to the library contract is needed to establish all required library facts.

VoiceOver's published scripting interface exposes `last phrase` / `content`
and `vo cursor` / `bounds`. The helper can read those properties with a
noninteracting Apple event to the identified system VoiceOver process, after
checking automation permission without prompting. The publication contains
no independently attributable book ID or timestamp. The freshness decision
requires a changed actual phrase, same VoiceOver PID and start identity,
observed navigation, cursor containment and an uninterrupted target guard.
Raw speech stays in the helper; status only says whether publication could
be read. Until the Books guard can establish the intended book and safe
navigation, that decision cannot publish qualified speech. See Apple's
[VoiceOver last spoken phrase guide](https://support.apple.com/guide/voiceover/repeat-copy-or-save-the-last-spoken-phrase-vo2725/mac).

##### First-use evidence in a fresh offline desktop candidate

The fresh-provisioning history attests to an approved restore image, a
continuous sequence of stopped-generation fingerprints, the material offered
during an attended disconnected boot, and scoped runner observations. It does
not record each action taken during the attended boot. Two separately reviewed
stopped generations can both verify, with different disk digests and identical
scoped facts, although one has already imported a synthetic book or launched
the picker. The digest detects later modification of that specific generation.
It cannot explain what occurred before it was measured. `mac_desktop.test_desktop_first_use`
passes both synthetic histories through the production verifier and exercises
incomplete preparation, a mismatched generation and the protected refusals.

The protected broker now reports `startingConditions` in authenticated status.
`brokerLease` is `no-lease-record`, `restored` or `unresolved`. The first value
means the protected broker has no durable reservation record. It cannot attest
to launches or imports outside the broker. A restored or unresolved record
refuses preparation or another attempt before workload. A fresh challenge and
the existing pinned artifact and HMAC checks prevent reuse of a captured status.

For Books and picker the broker also checkpoints the local `qk-test` directory
record GUID, numeric UID and private home directory identity (inode and creation
time) in root-owned `login.json` on its first observed startup. The status
reports `loginContinuity` as `matched`, `changed` or `unknown`, never publishes
the raw identifiers, and refuses a changed identity before reservation. A missing
or unreadable observation is unknown; a checkpoint is never retroactively
established after a recorded lease. The marker measures continuity since the
checkpoint, including a possible restart, rather than proving account creation or
first login. The supported directory GUID identifies the account record; it does
not describe its contents. Creating a new standard user establishes a distinct
account, but Migration Assistant can also bring over application data, accounts,
and settings. See [Open Directory GUID](https://developer.apple.com/documentation/opendirectory/kodattributetypeguid),
[standard local accounts](https://support.apple.com/guide/mac-help/mchl3e281fc9/mac)
and [Migration Assistant](https://support.apple.com/guide/mac-help/mh27921/mac).

The status intentionally reports `applicationHistory: unknown` and the distinct
app-specific unknown facts even when login continuity matches and no lease exists.
Earlier pinned brokers lack this scoped diagnostic and thus report unknown for
it. The staging result and per-attempt private journal carry the sanitized
`desktopStartingConditions`. These observations do not change profile selection,
strict mode, fresh-provisioning eligibility, or the required guarded probe used
by qualification and doctor.

| Starting condition | Books evidence needed | Picker evidence needed |
| --- | --- | --- |
| No prior use | Controlled creation of the administrator and separate fresh test account, no sign-in, migration or imported data, and independently recorded first launch. A new name, UID, GUID or empty-looking library alone cannot establish import history. | A previously unused approved app identity and a separately created test login, with an independently recorded first broker-controlled launch. The current fixed bundle can be launched during attended setup or from another copy. |
| App state | Independent evidence of both sync settings, signed-out account, and complete library. Offline operation prevents network sync during the test; it does not establish whether sync settings are enabled or existing local data is present. | Independent undetermined per-app Documents consent, grant-free notification suppression, and responsible remote-panel ownership. Prior app launch or copied settings can change the consent state without leaving a broker lease. |
| Observable behavior | An actual verified synthetic import, intended book/window, and new VoiceOver publication tied to observed navigation. This requires an independently established starting condition. | Actual Documents cancellation and exact scratch selection, with the guard and no privacy grant. Panel completion can describe the tested action, while the pre-existing OS consent value remains unknown. |

The native Books reservation still refuses before staging, and native picker
reservation still refuses before launching the fixture. A narrower claim about
an isolated synthetic book or a first broker-controlled panel interaction would
need a separately approved profile and lane assurance, a new valid qualification
and independent runtime observations. Neither profile is enabled by the
checkpoint. The [experiment below](#investigate-the-blocked-application-starting-conditions) is needed to find out which of those
observations the target OS exposes safely.

Use `mac_desktop.test_tart_picker`, `mac_desktop.test_desktop_native`,
`mac_desktop.test_desktop_service` and `mac_desktop.test_desktop_install` for
compiled native code, real private scratch operations, challenged picker
commands, protected payload delivery and controlled broker/parent
interaction. These tests use no GUI or deployed service.

Use `mac_desktop.test_guest_desktop`, `mac_desktop.test_tart_baseline` and
`mac_desktop.test_tart_attempt` for the synthetic protocol and failure cases. Real
session guards, capture and speech require separate live qualification; see the
[setups tested so far](user_guide.md#tested-isolation-setups).

#### Investigate the blocked application starting conditions

This optional experiment needs separate approval from the Mac's owner. Do not run it on
this Mac or on a baseline containing an existing account or user library. It
is an investigation of evidence required by the current contract; it does not
qualify either profile.

Prepare two independent stopped candidates per scenario using the same approved
image, offline materials and dedicated fresh standard login. For the clean arm,
create the login inside the disposable guest with an independently witnessed,
recorded account creation and first-login boundary, with no sign-in, migration,
restored user files or other application use. Do not reuse a template that
already contains that login. Keep a separate administrator, and record the
approved artifact and account incarnation in the private experiment record.
For the comparison arm, use equally synthetic inputs but intentionally perform
a prior local Books import or prior picker launch, respectively, before the
attended boot ends. For a copied-state comparison, prepare an independent
synthetic login and deliberately copy only synthetic prior state using approved
system mechanisms. Do not change privacy grants or probe protected Documents
content.

For each arm, stop and fingerprint the candidate, and run the normal reviewed
`--prepare-runner` procedure. Its structured result includes
`desktopStartingConditions` for the current protected payload. Check
`brokerLease`, `loginContinuity` and the scenario-specific unknown facts. Both
arms can have valid fresh-provisioning evidence and report a matching login and
no broker lease. A changed home or account identity is refused. Replay a status
only in synthetic tests; a new challenge is required for every real observation.
An interrupted preparation or a changed stopped-generation digest cannot qualify.

For Books, first assess whether the OS exposes the complete signed-out, empty
library and separate sync settings independently, without opening unrelated data.
Record the Books Account-menu indicator, System Settings iCloud Books option,
Books General sync settings, and what the visible Library view covers. Apple
[documents separate synchronization settings](https://support.apple.com/guide/icloud/mm3941ae3362/icloud)
and [hidden purchases](https://support.apple.com/guide/books/ibksa4e88313/mac).
The runner cannot certify completeness from these views today. If an independent
supported observer becomes available, compare a new unique synthetic EPUB with
the known prior import, and establish the visible book, actual new VoiceOver
publication and restored state. Without that observer, an offline isolated
synthetic book experiment could describe a specific book interaction only; it
could not certify the original whole-library contract. Do not import under the
current protected Books profile while its starting state remains unknown.

For the picker, independently establish the first launch of a previously unused
pinned app identity in the synthetic login and record whether the responsible
process and panel can be observed without permissions. Apple's
[privacy rules](https://support.apple.com/guide/security/secddd1d86a6/web) and
[Open panel documentation](https://developer.apple.com/documentation/appkit/nsopenpanel)
describe distinct consent and user-selected-file access. The panel can report
its own cancel and selection completions, even when the OS consent value is
unknown. Examine whether a supported observer can establish untouched Documents
consent and notification suppression without granting Accessibility, and confirm
actual panel ownership. Never use TCC database changes or a direct protected
file-access probe. A first broker-controlled panel test alone would say only what
happened during that interaction. It cannot qualify the original pre-consent
scenario. Until all independent facts are available, leave the protected picker
disabled; the existing one-shot synthetic harness can be considered for a distinct
attended comparison only within the separately approved experiment.

Record the measured and unknown facts separately, with sanitized evidence and
confirmed clone disposal after each independent test. Bring the results back to
#586 before proposing any alternate assurance or qualification behavior.

#### Compare a guest desktop with a physical Mac

This comparison is optional. It needs none of the experiment above and does not share its approval: ask the
owner for the test Mac and a time window.

Use disposable test equipment and a dedicated standard login with a synthetic home.
First qualify a disconnected command lane. Then repeat the following checks on a
dedicated physical test Mac and in a fresh disposable clone with the same OS build,
app, runner and display geometry. Keep raw captures on test equipment, and put only sanitized
results on the issue the comparison is for.

1. Prove the console login is active and unlocked. Verify advancing frames at the
   requested dimensions with the parent window hidden. For authorized runs exercise
   Automation and Accessibility against the exact process and compare visible window
   captures from the pinned runner. Check that an intervening notification, focus
   change, sleep or lost lease stops input. Confirm the parent keeps its own focus.
2. In Books check the account and library in the app. Require signed out, sync off
   and zero items before importing the unique synthetic EPUB. Compare the visible page
   and VoiceOver's published phrase “The silver moon rises over the quiet lake” on both
   systems. Interrupt a repeat. Verify VoiceOver, notifications and focus return to
   their original states, only the fixture is removed and the clone disappears.
   Deleting a book cannot undo sync. Refuse an unknown account or library.
3. Use a different, untouched pre-consent baseline for the instrumented picker app.
   Check the responsible app and launch context. Cancel synthetic Documents with zero
   imports and select only the single verified scratch EPUB in the positive case.
   Leave Documents, Accessibility, Automation and screen recording unapproved.
4. Keep hardware timing, physical audio output, display hardware and device checks
   native. Never infer these capabilities from speech text or a virtual display.
   Leave any unsupported combination disabled.

#### Build the instrumented picker app

The optional instrumented picker app can be built for review without installing
or invoking it. From the toolkit checkout, create a private artifact directory and
run:

```sh
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -m 700 "$settings/tart-picker"
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_picker "$settings/tart-picker/qk-picker.app"
```

The build prints the signed bundle's digest manifest. Keep the reviewed artifact
and manifest in the operator's private settings. In the separate private picker
baseline recipe, set `desktop.bundle` to `org.queuekeeper.guest-picker` and add
`pickerArtifact` containing the absolute app `path` and the complete printed
`manifest` object. The existing `--prepare-runner` plan checks this signed artifact
and requires explicit apply for delivery into the managed, disconnected candidate
at `/Users/qk-test/.qk-picker/qk-picker.app`. The receiver rechecks the installed
manifest, code signature and dependencies during qualification and every attempt.
An interrupted incomplete bundle refuses a repeat; prepare a new owned candidate.
For the protected service, the payload also delivers a root-owned, reviewed
copy of the qk-picker-2 app. The broker's pipe binds each interactive command
to the attempt, lease, fixture and challenge. The app observes its actual
panel completion and rechecks the synthetic file. A remote panel that refuses
app-local selection gives a bounded refusal. The previous one-shot harness
remains available for attended comparison. The native guard must independently
establish untouched Documents consent and notification suppression before the
broker starts the picker. These observations are currently unavailable without
the forbidden privacy changes or grants, so the packaged native picker refuses
reservation. Record the unsupported result in the physical comparison rather
than installing a permissive helper.

### Qualifying isolated gates on dedicated Macs

The following pilot is optional. Existing native-only projects need no migration or tools.
Select the boundary according to what the test must establish.

| Environment | Starting state | Suitable for | Limits |
| --- | --- | --- | --- |
| Native | Operator's existing login and OS | Reviewed builds, physical hardware checks | Existing user and system state |
| Dedicated reusable login | Separate, persistent login on the Mac | Routine reviewed work with separate preferences | Prior runs can leave state, OS and system keychain are shared |
| `clean-vm` | Independent writable clone of an approved stopped baseline | OS and user state, disconnected guest command work | Virtual hardware, pinned guest components, disk and memory costs |

Queuekeeper protects the declared top-level lane from setup through disposal. Commands
issued independently, unrelated native lanes and host preflight run outside that boundary.
Never put personal accounts, signing keys, production credentials or real Documents in a
pilot. Guests have
[no network](user_guide.md#isolated-lanes-have-no-network).

**Before starting:** obtain explicit owner approval for each disposable installation, the
permitted changes, time window and resource budget. A reachable farm Mac is not permission.
Record macOS and CPU architecture, virtualization support, installed memory, free disk,
applicable guest licensing limits and the limit on concurrent native work. Start with one
secondary Mac and a single VM reservation. Set the [parent budget](user_guide.md#resource-budgets-for-isolated-lanes)
with a measured disk margin and memory allowance. A profile consumes existing admission slots.

Use a small committed synthetic project. The following is a mixed gate configuration for
when the profile has been qualified. Initially select only `gate` and keep
experimental lanes outside the queue until their pilot succeeds.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "isolation-pilot",
  "plugins": [],
  "lanes": {
    "gate": {"command": ["scripts/unit"], "timeout": 120},
    "guest": {"command": ["scripts/check-vm"], "timeout": 120,
              "isolation": {"kind": "clean-vm", "profile": "cli-vm-v1"}}
  },
  "queue": {"lanes": ["gate", "guest"]}
}
```

The profile name is an identifier. The `cli-vm-v1` contract has no GUI grants. Use a
distinct name for a later desktop contract.

For `scripts/check-vm`, use this executable
Python script on the approved synthetic project. Substitute a unique comparison ID for
`pilot-001` before committing. Use `scripts/unit` for a separate native-only unittest
that does not create any state. Do not run the marker script directly on a personal Mac.

```python
#!/usr/bin/env python3
from pathlib import Path
import unittest

class StartingState(unittest.TestCase):
    def test_fresh_home(self):
        marker = Path.home() / ".qk-isolation-pilot-001"
        self.assertFalse(marker.exists(), "state from an earlier attempt")
        with marker.open("x") as stream:
            stream.write("synthetic fixture\n")
        self.assertFalse(Path("fail-pilot").exists(), "deliberate pilot failure")

if __name__ == "__main__":
    unittest.main()
```

Commit the script and set its executable bit. Commit an empty `fail-pilot` file to
exercise the first attempt's failure after writing the marker. Remove that file in the
next commit and rerun. Both attempts should report one test, the first failing and the
next passing. The latter would fail if the home marker were reused. For the system-scoped
VM fixture, arrange a separate approved guest-only write and check of a unique synthetic
file through the pilot harness, with no escalation by Queuekeeper. Record whether the
system fixture check was supported; the home marker alone verifies user state.

1. On the secondary Mac, follow [Tart discovery](user_guide.md#setting-up-tart-on-a-vm-host). Record
   the version of a manually installed Tart. Separately, if approved on equipment without
   Tart, exercise the direct archive plan and apply; record download, verification and
   activation times. Retain the external copy unchanged. Follow [baseline setup](user_guide.md#preparing-and-qualifying-a-tart-baseline)
   using `cli-vm-v1` and a prepared stopped command-line base with `network: none`.
   Try an earlier compatible macOS; try assisted restore setup on macOS 27 only if the
   discovered host, guest and Tart support it. Record the actual combinations and whether
   first-boot support was detected. Password entry remains attended.
2. Inspect the profile, probe, and run the committed lane from the trusted launcher.

   ```sh
   qk farm list --environments --json
   qk doctor --check-only --json
   qk doctor --isolation --host worker --provider tart --profile cli-vm-v1 --probe --json
   qk remote run --host worker guest
   ```

   Repeat a failed and then successful attempt. In the first, create a unique marker in
   the guest home and a harmless system-scoped fixture in the disposable guest only,
   where separately authorized. The next clone must see neither. Record the exact test
   counts, distinct attempt identifiers, starting-state observations, and parent-confirmed
   absence of each clone. Check that the original stopped template has the same fingerprint.
   Compare the per-attempt `vmPerformance` phases, sampled disk observations,
   and admission and delivery durations described in
   [Running a command-line lane](user_guide.md#running-a-command-line-lane-in-a-disposable-vm). Record baseline, sampled
   clone and post-disposal disk usage, distinguishing shared allocation from available space. Compare admission with a concurrent native lane.
3. On an approved disposable sender, register the same VM contract with `--host here`
   using its own stopped template, recipe and budget. Repeat qualification and use
   `qk run --here guest`, then `qk run --offload-only guest` and `qk run guest`. Compare the
   planner and doctor, selected parent, receipt contract and slot totals. With both profiles
   paused the guest must exit 78 before the script starts. Restore only approved profiles.
4. Run the native-only gate with both registrations disabled. Then enable the qualified
   profiles and submit a mixed gate through the merge queue. During a separate disposable
   attempt interrupt the sender, reconnect, inspect the original parent and repeat the
   explicit doctor probe and repair of provably abandoned work. Use `qk queue doctor` and
   `qk queue result ID --json` for the queue entry. A failed assertion with confirmed
   cleanup is a judged failure; exit 3 is unmeasured, exit 75 is busy, and exit 78 is an
   unavailable executor. Do not retry while a prior dispatch is unresolved. A retry or
   bisect must allocate a new identity and preserve its own receipt. A zero workload
   exit alone cannot establish a pass.
5. During that VM gate compare `qk queue placement`, `qk view macs`, Farm, Now,
   `qk dashboard now`, the Codex and Claude panes and the terminal watch view. Check
   parent, profile, attempt, progress and charged slots. Follow the matching Farm link.
   After confirmed disposal the live clone should disappear, the reusable registration
   should remain, and Activity and Logs should still identify the attempt and retry.
   Compare the disabled view with the native-only display. Record unavailable surfaces.
6. Separately follow [guest desktop qualification](user_guide.md#qualifying-a-guest-desktop) with the
   pinned console runner, dedicated physical reference Mac, synthetic book and distinct
   pre-consent picker profile. Keep unsupported or untested capabilities unavailable.
7. Pause and drain each profile, then inspect the original parent. Repair only proven
   abandoned resources using the [doctor procedure](user_guide.md#diagnosing-environments). Repeat
   inspection before removal. For the VM example:

   ```sh
   qk farm vm pause cli-vm-v1 --host worker
   qk doctor --isolation --host worker --provider tart --profile cli-vm-v1 --check-only
   qk farm vm remove cli-vm-v1 --host worker
   ```

   Repeat for the local registration. Unregistering preserves externally managed tools
   and templates. Remove only explicitly approved QK-owned tool generations using the Tart
   removal procedure. Verify the disposable installation's original state outside the
   approved changes. Keep journals and evidence until reconciliation is complete.

Put sanitized results on the issue the pilot is for, never in this repository. When a pilot changes which setups are
known to work, update the user guide's [list](user_guide.md#tested-isolation-setups).
A synthetic test pass establishes the Queuekeeper protocol, not the real platform's
starting state, timings, privacy grants or disposal. Keep live qualification results separate.

### Checking reads on a farm with several Macs

When the owner has configured two or more other Macs, compare these snapshots from the sending
Mac. The commands only read the farm list and admission state.

```sh
qk farm list
qk admissions now --here --json
qk admissions now --json
```

1. With the Macs reachable, check that `hosts` starts with this Mac, followed by every other Mac
   that takes work in farm order. Check that two Macs of the same model have distinct farm names
   and IDs, and that both report `observed` when their readings succeed.
2. If a configured Mac is naturally out of reach, repeat the all-host reading. Its row should
   be `unknown`, with a reason and `null` for `holders` and `waiters`. Reachable Macs should still
   have their own observations. Time one invocation with `/usr/bin/time -p`. Compare the extra
   wait beyond reading this Mac alone with a single remote read budget (currently 10 seconds),
   allowing for launcher overhead and variation in the local reading.
3. Keep the snapshots private because they include hardware IDs, SSH destinations and worktree
   details. In [#207](https://github.com/vocaro/queuekeeper/issues/207), record only how many Macs
   were observed, elapsed durations, and where the expected behavior differed.

### Reading a Mac's capacity

Every Mac, this one included, is judged by one test: what its own admission would admit now. The
reading is `offload_host.py`'s `capacity` answer, run in the Mac's login shell: guaranteed slots
and their maximum, busy slots, `cpuBusy` (sampled over up to two seconds), `busyLimit`, the
whole-host and exclusive work running, its screen, and its `takes`, `labels`, `settingsFile` and
`settingsIgnored`.
A Mac has spare capacity when:

- a guaranteed slot is free (every one for a whole-host lane, every one up to `HEAVY_SLOTS_MAX`
  for exclusive work), or, for ordinary work, admission would open another: the Mac has settled
  for `HEAVY_SETTLE_SECONDS` and memory pressure is normal;
- its CPU is under its `HEAVY_BUSY_LIMIT`, or nothing admitted runs there;
- no whole-host or exclusive work runs there, no whole-host request queued within
  `HEAVY_PLACE_SECONDS` keeps the guaranteed slots, and no queued exclusive request holds later
  work back.

Queued requests count as admission counts them: one whose process has ended, or whose owner
can't be confirmed running, keeps nothing. A lane's own place in this Mac's queue is not counted
against it. A reading from an older toolkit lacks some fields and withholds nothing by them.
`qk queue placement`, `qk admissions usage` and the merge queue's wait before a retry apply the
same test.

A reading spans about 15 seconds and a gate's load dips between phases, so several placements can
pick the same quiet Mac. That, and work leaving a warm checkout for a little more headroom, are
accepted costs of placing by headroom.

### What decides and what reaches the Macs

`placement.py` decides; `remote.py` collects and acts. `placement` is given each Mac's reading (the
`offload_host.capacity` dict above, or why it could not be taken), the farm's records and what the
work needs. It answers whether each Mac takes the work (`unfit`), has room now (`spare`) and how the
Macs with room rank (`most_headroom`). `remote` keeps the surveys, reachability probes, toolchain
checks, registry reads, offers, retries, reservations, transfer and dispatch, and `Offer` surveys
afresh for each offer, so a decision is never a reservation: the chosen Mac's admission decides.

| | Ordinary: `Ranking`, `retry_choice`, `waiting_choice` | Isolated: `isolated` |
|---|---|---|
| Judged by | `spare` | the registered environment (`remote.environment_candidate`, passed in), then `spare` |
| A Mac with no room | still offered the work when none has room | only waited for |
| A Mac that cannot be read | a failure the offer reports, never ranked | waited for |
| Across Macs | each judged alone | conflicting verified contracts refuse every Mac |

Both rank the Macs with room by one rule, in the farm's order between equals, with this Mac after
the farm's. `remote.spare`, `remote.unfit` and the other names that moved stay in `remote`; change the
rules in `placement`. To review a ranking change, give its functions saved readings, as
`tests/core/test_placement.py` does. `tests/architecture/test_placement.py` lists all that
`placement` may import, so that it cannot reach SSH, a transfer, a slot or a probe.

### Offers and waits

1. **Another Mac** runs the lane when its reading shows room, no Mac with room has more headroom,
   and it can start the lane now: `qk run --if-free` there admits it within five seconds and one
   of the project's four checkouts is free.
2. **This Mac** takes the lane at once, offering nothing, when it has the most headroom. A Mac
   whose reading showed room may still decline once offered (every checkout in use, the model
   held); this Mac's admission then gets the same five seconds.
3. **No Mac with room**: the lane waits in this Mac's queue, 15 s at first, doubling to 120 s, and
   between waits the Macs are read and offered again. A repeated offer sends no commits again.
   After 5,400 s unadmitted the lane exits 75.

A request keeps its arrival across retries and its place in this Mac's queue across waits. A Mac
missing one offer, the first included, is asked again within 30 s while the lane waits in this
Mac's queue; only a second miss in a row counts it unreachable,
since one slow `ssh true` would otherwise keep a reachable Mac out of rotation for minutes. A request
that began while a Mac could not be reached is therefore not placed for good: it waits in this Mac's queue,
keeps its arrival, and runs on the Mac once a probe reaches it and it has room (a whole-host lane takes
its place in that Mac's queue then too, `Places.hold`). A gate already running is never moved. Work that
cannot run elsewhere (`/private/tmp` or other paths of this Mac's alone, `--here`, `here` lanes) has no
offer to repeat. `qk run --offload-wait` over several Macs, which never runs here, ends as BUSY when none
can be reached at its first offer; the merge queue tries it again. One Mac of
several missed while the others were busy is asked again within 30 s once, and after that with the
others; `qk queue status` names it. Exclusive
work parks for up to `EXCLUSIVE_PARK_SECONDS` (900), offered with `--if-free` on the same
backoff, before it queues on a Mac at its first arrival.

### The commit sent

- **The project.** HEAD when the working tree matches it; otherwise a snapshot commit built
  through a copy of the index (`GIT_INDEX_FILE`), `git write-tree` and `git commit-tree`, HEAD its
  parent. The session's index, HEAD and branch are untouched and no ref holds the snapshot. The
  index copy keeps the original's modification time, or Git trusts stale stats for a file
  rewritten at the same size in the same second.
- **The toolkit** goes the same way, as a snapshot when it has changes. A toolkit checkout that is
  clean, on `main` and only behind its fetched `origin/main` sends `origin/main`'s commit instead,
  since the shared checkout lags while processes run from it. A queue's gate uses a clean copy of
  the toolkit.
- **Snapshots** keep their receipts in `.build/queuekeeper/remote/LANE/` but are never filed by
  commit, so `qk remote passed` ignores them.

### Checkouts and pushes

Commits are pushed over SSH into bare repositories under `~/Development/queuekeeper-farm` on the
other Mac, never through GitHub. `offload_host.py` then takes one of four persistent checkouts,
checks the commit out detached with the toolkit beside it, and runs `qk run` or the command there.

- **Warm by nearness.** Of the free checkouts, a run takes the one whose last tree differs from
  its commit in the fewest files, and the log says which. Index order alone once doubled a gate's
  first step on a cold checkout.
- **Changed checkouts** are passed over and kept; a wait or decline names their changed files.
- **A named slot** (`--checkout-slot N`) waits under that slot's lock with no place in line.
  A checkout slot is neither a heavy-work slot nor the foreground reservation, so waiting for one
  holds neither. A withdrawal or a pause of the Mac ends the wait. A later claim may be refused when that checkout is kept for an earlier whole-host
  place in the same project's pool.
- **Provision first.** For a named lane or an explicit `qk remote admit`, the project's `provision`
  lane runs as `qk run --here provision`, admitted, with `--if-free` when the work was offered to
  start now. An automatic offer from `qk admit` sends the requested command alone.
- **Bytecode apart.** The work's Python keeps its bytecode in `~/Library/Caches/queuekeeper/bytecode` on the
  Mac that runs it (`PYTHONPYCACHEPREFIX`), never in a `__pycache__` in the checkout, and a
  `PYTHONDONTWRITEBYTECODE` in the environment is cleared so that the cache is used. A cache the environment
  already names stands. A sandboxed lane's command has one of its own beside it, `bytecode-sandboxed`, since it
  cannot write to the one that later runs load. Without a cache each `qk` the work starts compiled every module again, about 0.5 s each.
  Deleting it loses nothing. The checkout slots' fixed paths bound what the checkouts themselves add. Work that runs
  Python from temporary folders adds each folder's bytecode for good, so `qk unittest` gives its tests a cache of
  the run's own (`parallel.own_bytecode`), deleted when the run ends or a signal stops its tests. A folder
  left all the same, as by a killed run, is deleted by the next run with the same temporary directory
  (`parallel.sweep_bytecode`), once the process its name gives, by PID and start, has ended and no test process
  holds the folder's lock.
- **`QUEUEKEEPER_DISPATCHED_FROM`** is set to the sender's name. Code tests only that it is set.

**Warm pushes.** A push learns what the receiver has only from advertised refs, so each repository
there names every commit its checkouts hold as `refs/queuekeeper/checkouts/COMMIT`, renamed before
each push. Without them a one-line change sent the whole history. No Git setting is used:
`push.negotiate` needs protocol v2, which a stock macOS sshd does not pass.

**The origin.** `git init --bare` gives a repository no origin, so each plan carries the sending
checkout's (`remote.project_origin`, `remote.origin` for the toolkit), and `offload_host.set_origin` writes
it into the repository, which every checkout of that folder name shares. `refs/queuekeeper/origin-project`
holds the first commit of the project it was written for; a repository from before that ref is judged by
its checkouts. A new origin replaces the old one only for work that shares history with it, and the log says so.
Unrelated work is refused as another project's, also when it has no origin, which `remote.execute`
raises as `Unavailable` and not `Misconfigured`, so that an automatic offer runs on the sending Mac.
The refusal names the other project's checkouts, since a leftover copy refuses a new project as a live one does.
A policy reader whose code is in the project's checkout (`plugins.policy_reader_in`) fetches there before
anything runs, so without an origin another Mac can reach the work is not sent.

**Leftover copies.** Nothing reclaims the repositories and checkouts of a name no longer used
(vocaro/queuekeeper#677). `farm_copies.py` lists them for `qk disk`, always as kept: it fetches nothing, writes
nothing, and asks whether a slot is held with `F_GETLK`, since even a momentary `flock` could make a claim
pass over a warm checkout. The last use is the newest change to a slot's lock file, which each claim writes, or
to the repository's refs, which each push changes; a toolkit's repository has only the latter.
`disk.execute` adds the listing only when nothing is to be removed, so a lane's reclaim never waits for it.
Removing one safely needs what is missing today: a lock that a push takes too, since a dispatch pushes into the
repository before it claims a slot; proof that results in ignored build folders came back or are not wanted; and
a fetch, since origin's branches as last fetched do not prove that a commit still exists elsewhere.

**Races.** Two dispatches pushing one commit race for its ref, and the loser gets
`cannot lock ref ...: reference already exists`. Queuekeeper then checks with `git ls-remote`
whether either name holds the commit and goes on if so; otherwise it pushes again, three attempts
in all. Any other failure is not retried.

**Bounds.** A push not finished in 30 minutes, or stopped, is ended with its ssh, and nothing of it
enters the repository. The receipt's `preparation` records each push's phases, objects, bytes,
warm or cold, and each Mac's `git --version`.

### Installers that outlive the connection

An installer must never be a child of the ssh connection: when the sending Mac sleeps, the connection ends, and the
installer's next write to it fails. `detached.run` sends `detached_host.py` instead, which reads the whole request,
starts the installer in a session of its own with its output in files, and then only follows those files. Later
connections follow from the byte they had reached. `qk remote setup`, its `--toolchain` receiver and the Apple plugin's
runtime downloads all go through it; a new installer on another Mac should too.

- **Nothing starts from part of a request.** The program is told the size first. A follower that finds no such run
  makes its folder, so that a request still on its way finds the folder there and starts nothing.
- **One at a time.** Installers that share a lock name wait for each other. The installer inherits the lock, so killing
  its runner does not let a second one in. `qk farm restart` takes these locks too (`farm_restart.work_locks`).
- **An end is recorded or unknown.** The runner holds a lock on `alive` for its life. A free lock with no
  `status.json` means that it ended without a result, which is `remote.Lost`, never success.
- It runs under `/usr/bin/python3`, since the installer may replace Homebrew's Python.

### The size of the ssh command

`offload_host.py` travels compressed inside the ssh command, since it runs before the other Mac
has the toolkit, and OpenSSH bounds a packet at 256 KiB. A plan, and a reconnection, carry only
the functions they run, with blank lines where the rest stood so tracebacks keep line numbers
(`remote.plan_program`); a question such as capacity or screen carries the whole file. The
program runs a request as a plan only when it has a top-level `root`, and passes any other to `answer()`, so a new
question needs only its branch there and must hold any root it needs inside its own value. Tests hold
a plan's command under two thirds of 128 KiB and a question's under 192 KiB. A part that needs
nothing of the file, such as the holder of a waiting gate's place, is a file of its own
(`place_holder.py`).

The standalone receiver publishes inventory observations without loading plugins. The sending
process applies a project's registered inventory checks before any doctor repairs. The Apple
plugin compares the default and selected Xcode and the simulator runtimes from the existing
inventory fields. The receiver's dispatch compatibility check still protects a run before the
project and its plugins are available.

Use core and plugin packages from the same Queuekeeper revision when building and installing
wheels ([which mixes pip refuses](#cutting-a-release)). The checkout installation already loads both
from one revision. The Apple plugin
registers its comparison when the core provides the inventory hook. An older core performs
the comparison itself. A core with the hook needs a matching Apple plugin for doctor to
report the Xcode and runtime differences. An older core, without `HOST_INVENTORY_READS`, still reports the
default Xcode and the runtimes itself.

`qk admit` asks `plugins.COMMAND_KEPT_HERE` whether a command's words name something of this Mac's
alone before it offers the command to another Mac. The Apple plugin answers for a simulator's
UUID where a simulator goes: a destination's `id=`, a word after `simctl`, or `--device`'s
argument (`queuekeeper_apple/simulators/commands.py`). Without the plugin, a UUID keeps no
command here.

The Apple plugin adds `qk remote setup --runtimes` ([options of a core command](#adding-options-to-a-core-command)),
which runs its plan and its order (`queuekeeper_apple/simulators/runtimes.py`): which
runtime each Mac lacks, and whether it is deleted or downloaded from Apple by its
build. No runtime is copied between the Macs, so that Apple's own tool installs each one. `qk doctor` runs
the same plan when the runtimes differ, but only its deletions: a repair that moves gigabytes is
reported with its command, never started by a diagnosis (vocaro/queuekeeper#661). The Apple plugin runs the
planned Xcode download on the target Mac, and holds the lock and the builds to keep.
Core `detached.py` runs the download there, and `remote.py` provides the transport for the plugin's host program.
Without the plugin, `qk` has no `--runtimes`.

`qk doctor` asks each function in `plugins.HOST_INVENTORY_READS` to add its platform's inventory to the
report's `local` and `remote` records before `HOST_INVENTORY_CHECKS` compare them. The Apple plugin adds the default
Xcode (`defaultDeveloperDir`, `defaultXcode`) and the selected Xcode's `runtimes`, reading another Mac with its
host program's `{"inventory": DEVELOPER_DIR}` request (`queuekeeper_apple/doctor.py`'s `read_inventory`).
`offload_host.toolchain` reports only the Mac's identity and its local diagnostics; the Apple plugin's inventory also
carries the selected Xcode's version (`xcode`).

The core runs none of `xcrun`, `simctl`, `xcodebuild`, `xcode-select`, `devicectl`, `adb` or `emulator`
(`tests/architecture/test_queuekeeper_imports.py`'s `test_core_runs_none_of_the_platform_tools` fails the build when
a core module names one as a program to run). A plugin runs them, through these hooks, and an older core or plugin
without a hook keeps working as before, each side registering or asking only what the other has:

- `plugins.SELECTED_LOCATION` answers where this Mac selects its toolchain (`remote.developer_directory`). The Apple
  plugin answers with `DEVELOPER_DIR` or `xcode-select -p`.
- `plugins.DISPATCH_MATCH` answers what another Mac must match for work sent from here: the environment the work
  is given there, the commands another Mac's host program reads it with and the values this Mac read, and the refusal
  it says when they differ. They go in the plan's `matches`, and `offload_host.match_reads` and `match_refusal` run
  the plugin's commands there, so that program names no platform tool. The Apple plugin matches the Xcode at the
  selected folder and gives the work its `DEVELOPER_DIR`. Without a plugin nothing is matched. The receipt's
  `local` and `host` records carry each read under `reads`, where they carried `xcode`.
- `plugins.LOCAL_ENVIRONMENT` says why a command's environment keeps `qk admit` on this Mac (`remote.local_environment`,
  after its own `TEST_RUNNER_` rule). The Apple plugin keeps a command that sets `DEVELOPER_DIR`.
- `plugins.HOST_EXTENSIONS` adds a plugin's code to the host program sent to another Mac for a request that needs it,
  before the program's last statement (`remote.host_program(extended=True)`, used by `census_command` with
  `reap`). The code uses only the standard library, finds the program's names in `__main__` there and in
  `queuekeeper.offload_host` where a plugin imports it, and registers itself in `offload_host.REAPERS` when sent.
  `offload_host.reap` asks each reaper and never raises. The Apple plugin's `queuekeeper_apple/simulators/reap_host.py`
  shuts down stale pool simulators and releases the reservations of dead or deleted ones, with the same rules and logs
  as before (`simulator-reaps.jsonl`, `simulator-holds.jsonl`).
- `plugins.BOOTED_SIMULATORS` answers how many simulators are booted on this Mac, or None. `host_readings.take`
  sums the answers with the swap in use (`vm.swapusage`), and `qk run` keeps the reading as its command starts and as it
  ends in the lane receipt's `hostReadings` (`start`, `end`: `swapUsedBytes`, `swapTotalBytes`, `bootedSimulators`),
  and says both in one line starting `queuekeeper host:`, which the lane's log and `qk queue result` carry. Swap is
  not sampled during the run, so there are no samples to put the count beside. The Apple plugin counts the devices
  `xcrun simctl list devices -j` lists. Without the plugin, or when it cannot read, the receipt has the swap
  alone, and a Mac without readings has no `hostReadings`. These are readings only
  (vocaro/queuekeeper#514, 2026-12-12): no limit, placement or admission reads them yet. The owner approved placing
  gates by room (booted simulators, swap growth) once readings from representative gates give its limits.
- `load_peak.Watch` looks at the Mac's load every five seconds while a lane's command runs. At 200 or more it counts the
  threads ready to run in the same user's processes, by program and by the process at the top of each tree, and the
  receipt keeps the reading with the most as `hostReadings.peak`, also for a run stopped at its limit. A second `queuekeeper host:` line says it. A
  booting simulator shows as threads under `launchd_sim`. The load is Mach's five-second average: macOS's one-minute
  average (`vm.loadavg`, `os.getloadavg`, `uptime`) is computed in 32 bits and starts again from 0 each time it would
  pass 1,024, so a low reading beside a busy CPU can follow a very high one (vocaro/queuekeeper#724). This too is a
  reading only.

A core with these hooks needs the matching Apple plugin to select and match the Xcode, and to reap simulators: an
older Apple plugin registers none of them, so a dispatch then matches no Xcode and a reap stops nothing, though
neither fails. A newer Apple plugin with an older core registers none of them either, so the core does both itself.

The plugin reads the selected Xcode and available runtimes when it plans a repair and after it runs.
`queuekeeper_apple/simulators/runtime_host.py` also lists the images and deletes one that nothing uses. Like
`offload_host.py`, it imports only the standard library and runs on Python 3.9. This Mac imports
it. For another Mac, `remote.ask` with `program` sends it whole with the request.
`offload_host.py` no longer answers `images`, `deleteRuntime` or
`receive`. The architecture check holds it to no `simctl runtime` command.

What keeps a runtime build comes from two places: the plugins' pins (`disk.PINNED`), which only the projects that
list a plugin load, and `keepRuntimes` in each Mac's `mac-settings.json` (`runtime_host.kept_runtimes`), which holds
for every project. `disk.pinned_builds` joins them on the Mac that runs the command and sends them to another Mac,
whose copy of `runtime_host.py` adds its own settings. Code that deletes a runtime asks one of the two, and deletes
none when it raises `ValueError`, since the settings then cannot say what they keep.

**Mixed versions.** The sending Mac sends each host program with every request, so another Mac's
own toolkit and plugin revisions never decide what runs there. What matters is that the core and
the Apple plugin on the sending Mac come from the same revision:

- An older plugin with a newer core is refused by name. Reading `remote.runtime_images`,
  `send_runtime`, `fetch_runtime` or `download_runtime` raises an `AttributeError` that says where it went (the
  core's `remote.__getattr__`). `offload_host.py` answers a moved request with a refusal in the
  words the older caller reads, and does not run it as a plan (`offload_host.MOVED_REQUESTS`).
  An older plugin's doctor also calls `remote.match_runtimes`, which the core no longer has. A plugin from
  before the core lost `remote.send_file` takes this core for an older one, and its runtime setup stops with an error.
- A newer plugin with an older core works. The plugin uses the older core's own image functions
  when the core still has `remote.runtime_images` (`simulators.runtimes.older_core`).
- A core and a plugin on either side of [the options hook](#adding-options-to-a-core-command) do not load
  together: a plugin that calls `plugins.add_options` stops with exit 70 on a core without it. Upgrade both.

`tests/apple/test_simulator_runtimes.py`'s `MixedVersionTests` cover both directions.

### What comes back

- **Output** streams back as written, into `.build/queuekeeper/remote/LANE/`. Each dispatch also
  has its own copy in `.build/queuekeeper/remote/.dispatches/LANE/TIME-PID/`, kept by its state
  (`remote.superseded`, see [the user guide](user_guide.md#following-a-direct-run-on-another-mac));
  `QUEUEKEEPER_PRESERVE_REMOTE_RESULTS=1` marks a selected private dispatch directory with
  `.preserve-results` under the filing lock, before publishing the latest results. The marker
  excludes it from pruning until the caller archives it and runs `qk remote release-results LANE ID`,
  which removes the marker under that same lock. This applies
  only to returned results on the sender; the receiver needs no protocol change.
  `LANE/` holds whichever ended last, so summaries and plugin results are always read from the
  run's own dispatch.
- **Exit status** is the work's, or 1 for a run stopped before the work began.
- **Passes by commit.** A whole lane's receipt is kept by commit in the repository's Git
  directory, with its `results/` beside it, so `qk remote passed` answers from any worktree. A
  whole lane run here at a clean commit by a clean toolkit is kept too, with `ranOn` `this Mac`.
  The latest run's receipt replaces an earlier one's, but the earlier run's kept results move,
  with its receipt, into a numbered attempt, `LANE.attempts/N/`, which `remote.kept_runs` reads
  for per-test history (`qk apple results history`). `remote.results_past_rule` says which of these
  results may go, and `remote.pruned_runs` counts the runs whose receipt names results that are
  gone, which `qk apple results history` reports as uncounted.
- **The receipt** records `commit` and `head` (different only for a snapshot), the toolkit's
  commits, `ranOn`, `mac`, and for a farm run `host`, `farmMac` and `macId` (the hardware UUID).
  The other Mac's own receipt is nested inside, naming the sender in `dispatchedFrom`. Older
  receipts say `build host` or `second Mac` in `ranOn` and still count.
- **A command's edits** come back as `changes.patch`, applied with `git apply --binary` to the
  working tree when no path in it changed here since (`remote.overlapping`) and HEAD still holds the
  commit it was sent from, with no rebase under way; otherwise kept as
  `.build/queuekeeper/remote/unapplied/DISPATCH.patch` with exit 73. `remote.patch_files` first applies
  it to a temporary index of the commit sent, to learn what it changes: the message names those files,
  and the patch is kept instead when they are not the ones in the result's `changes`, or when two of its
  names are one file on this Mac's volume. Afterwards `remote.not_in_status` names what `git status` misses, such
  as a new file that Git ignores here or one marked as assumed unchanged. `git apply` can fail after it wrote some of
  the files; `apply_changes` then names those. A lane brings back no patch.
- `qk remote run --serial GROUP` runs a group's lanes one at a time there as a serial reference;
  its receipt is no pass of the group.

### Running here after an offer

A lane this Mac takes runs in this checkout only while its tree is still the commit's tree.

- **The project changed meanwhile**: it runs the commit sent in a temporary worktree, with the
  toolkit beside it and `QUEUEKEEPER_ROOT` naming it, `provision` first. The worktree is removed
  when the lane ends; only `QUEUEKEEPER_RESULTS_DIR` is kept. The receipt's `sent` and `sentTree`
  say what ran. If no worktree can be made, the lane exits 2.
- **Only the toolkit changed**: it runs in this checkout with a temporary toolkit worktree,
  recorded as `sentToolkit`.
- **`qk admit`** uses the same temporary checkout when it needs one. It runs the requested command
  alone, and its edits come back as from another Mac.

A lane that runs here for any reason runs `qk run --here provision` first, inside the lane's
admission; a failing provision exits 78, no verdict, and one that got no admission exits 75. A command's own exit 75 is
told from that by the lane's fresh receipt (`offload_host.command_exited`). Nested work, the provision lane itself and
work another Mac sent run none. A second run of a lane from the same checkout keeps its files in
`.build/queuekeeper/.runs/LANE/TIME-PID/`, kept by its state (`cli.superseded`, see
[the user guide](user_guide.md#following-a-direct-run-on-another-mac)). Every `qk run` ends with the summary from
`lane_report.py`; a run on another Mac leaves it to the sender.

### Stops, sleep and lost connections

- **A stop carries over**: the other Mac stops the run and it leaves admission. A connection's end
  is not a stop.
- **Sleep or a dropped connection**: a started run goes on. `qk remote` reconnects and collects
  the log, result and returned files from the journal the other Mac keeps under `dispatches/`; a
  stop asked for meanwhile reaches it on the next connection. The receipt's `connection` says so.
- **A queue gate on a paused Mac** can return `Lost` early. The dispatcher counts consecutive
  reconnects that bring no frames and report a host down, no route to the host or a connection
  timeout. Each must also pass `remote.paused_gate_unreachable`'s independent check of every address.
  A proxy, an unresolved name or a local network permission failure leaves the normal wait in place.
  At `PAUSED_GATE_MISSES` the dispatcher checks the pause and any stop request again. The queue can
  then retry under its usual limit. The receiver keeps its journal and unattended bound. The farm's
  `remote.offline` judgment requires that no dispatcher here still follow the Mac's work, so the
  dispatcher cannot use that judgment to decide when to stop following it.
- **Exceptions**: a run carrying a device reservation, whose record is this Mac's, and one whose
  dispatcher had not yet heard it start. For these the dispatcher writes a heartbeat every 20 s and
  the other Mac stops the run after `HEARTBEAT_SILENCE` (180 s), longer than ssh's two-minute
  bound.
- **A dispatcher that died** looks like sleep from the other side, so this Mac decides: each
  dispatch records itself under `dispatchers/` (`remote.dispatch_records`). Before it says `attached`,
  it also starts a watcher (`remote.watch_dispatcher`), which launchd adopts at once, so that a stop of
  everything below a task's shell misses it. The watcher reads a pipe that only the dispatcher can
  write to. A byte there says that the dispatcher settled the run, and the watcher ends. The pipe's end
  without one proves that the dispatcher died, and the watcher sends `stop` until the other Mac answers,
  the record goes or the run's unattended bound has passed. When the watcher has died too, the next
  dispatch or worker start sends `stop` for any record whose dispatcher is proven gone. A live one is left
  alone. A watcher that outlives the app that started its session may be refused the local network
  (`remote.responsible_for`), and then the next dispatch is what stops the run.
- **A withdrawal** (`qk admissions withdraw DISPATCH-ID`) leaves a question file in the run's journal or
  control directory (`offload_host.withdraw_journal`), which the run's warden thread answers. Whichever of
  the two removes the file has decided it. Until the run's first command, provision included, `offload_host.Start`
  decides under one lock: the run enters each part before it begins it (the wait for a checkout, the claim,
  each push's checkout, the folders beside it, the toolchain check, the first command), and a withdrawal
  publishes the durable receipt. A withdrawal that comes first keeps every later part from starting; a part
  entered first is finished, and nothing follows it. The result then has exit 75, `withdrawn` and
  `withdrawnWhile`. From the first command on, admission decides under its own lock, for the request the
  command waits with, or the run itself where it waits for the screen. Between two commands the question
  waits. A run whose journal lock is free has ended, and the asker looks for that at each turn of its wait.
- **A withdrawal between two dispatches.** The dispatches of one request share an identity, `wait` in their
  records, which is also the identity of its place in this Mac's queue. A dispatch that ends with nothing run
  moves its record to `dispatchers/settled/` (`remote.settle_dispatch`), and its ID then leads to the request
  through `wait` and the dispatcher's process (`remote.withdraw_settled`). The sender's coordination lock orders
  a withdrawal and the next offer. While an offer is prepared, its queue entry says `offerPreparing`, and a
  withdrawal is accepted on this Mac. `resources.Place.bind_offer` checks for one just before the dispatch is sent
  and clears the mark, so afterwards only the other Mac can accept one. `offer_settled` sets the mark again once
  that Mac has declined. An older Queuekeeper ignores the mark, and a newer one treats an entry without it
  as an offer that may already have been sent.
- **Nobody attending**: past the lane's timeouts plus 95 minutes for a checkout and admission, the
  other Mac stops what is left of a detached run. It SIGKILLs a run five minutes after any stop that
  came once its connection had ended. A run that
  returns nothing within that bound of this Mac waking is unmeasured.

ssh's keepalive (`ServerAliveInterval` 30 s, four misses) closes a silent connection after about
two minutes. A failure report compares a clock that runs through sleep with one that stops, to
say how long this Mac slept.

### Keeping the Macs alike

`qk doctor` compares the Macs (`cli.fix_hosts` holds what it fixes): default Xcode, the Xcode at
this Mac's developer directory, simulator runtimes (an error that names `qk remote setup --runtimes`
once it has deleted what nothing uses), refused logins, and per Mac a `connection` record of each
resolved address and its connect time. It shuts down stale pool simulators on each Mac that
answered and lists processes earlier runs left there. An unreachable Mac is `unchecked`.

Another Mac's own toolkit checkout, `~/Development/queuekeeper`, is used by nothing dispatched but
by anything run from it directly, such as a recovery over ssh. Each dispatch's preparing
connection, and `qk doctor`, fast-forward it to `origin/main` without hooks, only when it is on
`main`, clean, holds no commit `origin/main` lacks, is behind, and no process runs from it.
Otherwise it is left as it is and a line says why; that case is the owner's. One 40 s deadline
covers the steps, prompts are off, a lock lets one connection update at a time, and a failure
never fails the dispatch. Plugin folders beside a project, `~/Development/FOLDER` there, are
fast-forwarded the same way.

### Plugin pins

A run pins each plugin folder beside the project and each folder its `siblings` lists. Entries
with a `revision` select that exact commit, fetched when needed. Floating siblings follow
`origin/main` as this Mac's checkout names it: fetched by the queue worker each round and taken
as is by `qk run`. The pin set travels in `QUEUEKEEPER_SIBLINGS` (`pins.py`); a command that finds it
set uses it, and the worker drops an inherited one and makes its own. Each pinned commit is
checked out once per Mac as a read-only detached worktree at
`~/Development/queuekeeper-pins/FOLDER/COMMIT/FOLDER`, ending in the folder's name because SwiftPM
names a local package by its folder. Another Mac is sent only the commits, takes each from its
own `~/Development/FOLDER`, and links the pinned checkout beside the dispatched one. Before a
round adopts a new set, the worker starts Queuekeeper with it at `origin/main`; exit 70 allows
retrying the last working floating revisions. Exact declarations are required. A gate or probe
uses the exact declarations in the tree it evaluates, including a candidate changing a pin. It
fetches a floating sibling the round has not pinned; when that fetch fails, it pins the `origin/main`
this Mac already holds and says so in the worker's log. An exact fetch that fails for a host
reason holds the queue with every entry still waiting. When the remote explicitly rejects the
requested object, the worker can send back the entry that declares it.
Main still defines which gate lanes the queue requires.

A plugin folder inside the project is not pinned: `config.plugins_of` resolves it against
the main checkout, so no command's hooks are an unlanded copy, and `qk unittest` sets it aside while
it discovers the tree under test's own modules. A round therefore judges a change to that folder
by main's copy, as `qk land` judges an entry by main's `queue.preflight` and the worker runs the
pre-push hook an absolute `core.hooksPath` names. None of them loads from the candidate. Instead the
refusal says so and names the two landings (vocaro/queuekeeper#186): `preflight_staged` for a lane
the entry drops or changes, `main_copies` in a rejection's facts, and `hooks_elsewhere` in the
hook's send-back reason. An entry that deletes a lane main's `queue.preflight` lists can never
pass a round, since the round runs that lane by main's list and finds it missing, so `qk land`
refuses it before queueing with the same advice (`preflight_removed`, vocaro/queuekeeper#473). A
lane the entry keeps but drops from the list, or changes so that `qk land` cannot judge it, is
still queued, and its note carries the advice (`preflight_note`).

### Local Network detection

When a connection to another Mac fails, the reach check asks macOS which process is responsible
(`responsibility_get_pid_responsible_for_pid`). When it is a Python, it raises `NoLocalNetwork`
rather than reporting the Mac down or searching for a renamed one. The worker checks before each
round and exits; a gate's lane exits 69. Neither happens for a Mac whose every address is routed
through a router or a point-to-point interface such as a VPN's utun (`remote.off_local_network`),
which TN3179 does not count as the local network; a route that cannot be read counts as local. That
macOS lets a denied process connect over a VPN rests on TN3179 and has not been seen live
(vocaro/queuekeeper#660). The signed launcher fixes it by naming its bundle ID in
`AssociatedBundleIdentifiers` (Apple's TN3179 explains the rule). Tests never ask macOS:
`QUEUEKEEPER_RESPONSIBLE_PROCESS` (`PID PATH`, or other text for no answer) is set for every `qk`
the suite starts, so results don't depend on which process tree runs the suite.

### Tests never reach a real Mac

`tests/host_isolation.py` replaces `cli.fix_hosts`, and a test's farm is its own namespace's,
empty unless the test writes a fake Mac. Stand-ins for `ssh` and `dns-sd` come first on `PATH` for
the suite and everything it starts, so every connection fails as to an unresolvable name and
Bonjour lists no Mac. A test that leaves a remote call unpatched fails the same way on every Mac.
Fixtures map each plugin to its own checkout rather than rewriting every `path` to the
toolkit's.

### Tests have a home of their own

`tests/host_isolation.py` gives each test process an empty home folder, removed when the process ends,
so a test can't leave a file in the account's home, share one with a test beside it or pass because of
what the owner keeps there (vocaro/queuekeeper#722). `HOME` names it for the process and everything it
starts. In the test process `pwd.getpwuid` names it too, for code that ignores `HOME` on purpose, such
as the admission log's. Its `.gitconfig` holds a name to commit by and a
made-up GitHub login, and drops every other credential helper, so no test is given the owner's token.

What this doesn't reach: a Python process that a test starts, and a tool that asks macOS for the
account's home, still find the real one there. Code that a test runs in a process of its own takes such
a path from a setting the suite redirects, as `QUEUEKEEPER_DEVICE_RECORD` does. A test of the real path
calls `host_isolation.GETPWUID` and reads nothing there.

### Tests never reach GitHub

A `gh` stand-in also comes first on `PATH`: it exits 1 and says which test ran it and with what
arguments (`host_isolation` sets `QUEUEKEEPER_CURRENT_TEST` around each test), so a test that
forgets to stub `gh` fails at once instead of reaching GitHub as the owner. `GH_TOKEN`,
`GITHUB_TOKEN` and their enterprise forms are cleared. A test that exercises `gh` puts its own fake
first on `PATH`, as `test_pull_requests` and `test_release` do, or patches the call
(vocaro/queuekeeper#405).

## Farm pause and recovery

`farm.emergency` saves the targets before contacting them. Each account's `farm-pauses.json` records
one reason per initiating hardware ID. The receiver checks its hardware identity before a change and
publishes the markers under the same coordination lock as admission. New queue entries take that lock
shared for the final intake check through publication. A worker waits before selecting another round.
Independent operator pauses compose by union. The initiating account keeps its plan across interrupted
commands and removes it only after all releases succeed. See [Pausing the whole farm](user_guide.md#pausing-the-whole-farm).

## Admission internals

How admission, supervision and recovery work inside. The rules they serve, and why, are under
[Scheduling](#scheduling).

### The slot directory

Each Mac's admission state is in one *slot directory*, in `getconf DARWIN_USER_TEMP_DIR` under the
legacy name `pdfreflow-heavy-slots`, whatever the command's `TMPDIR`, so every process on the Mac
shares one budget. It holds the slot locks, the `model` lock (an `flock`), `exclusive-queue.json`
(the queue's arrivals), `cpu-samples.json` (the shared busy-share readings) and
`coordination.lock`, under which all of them change. An answer from `getconf` that is not an
absolute path is refused, since a relative one would start a second budget.

`HEAVY_SLOT_DIR` overrides the directory for isolated tests only. The durable files are elsewhere,
in `~/Library/Application Support/queuekeeper/`: `admission-limits.json` and the admission log. A
`HEAVY_SLOT_DIR` namespace keeps its own copies of both. `QUEUEKEEPER_TRIAL` moves all of it, and
the farm, the device record and kept builds, into one folder.

The default limits and their environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `HEAVY_SLOTS` | 3 | Guaranteed slots |
| `HEAVY_SLOTS_MAX` | half the CPU count | Most slots in all |
| `HEAVY_BUSY_LIMIT` | 90 | CPU busy share, in percent, at or over which only the first job is admitted |
| `HEAVY_SETTLE_SECONDS` | 30 | Wait after a slot is taken before another beyond the guaranteed ones |
| `HEAVY_QUIET_LIMIT` | 25 | Busy share exclusive work waits to fall under |
| `HEAVY_QUIET_SECONDS` | 300 | Longest exclusive work waits for that; 0 starts at once |
| `HEAVY_PLACE_SECONDS` | 180 | How long a queued place holds others back without renewal |
| `HEAVY_RECOVER_SECONDS` | 60 | How often admission rechecks a stranded entry |

The first four can be set in the limits file; the quiet limits are environment variables only.
A new key in the limits file is a breaking change: an older toolkit copy refuses every request on
that Mac when it reads one, so write a new key only once nothing on that Mac runs an older copy.

The busy share comes from the kernel's tick counters over about 15 seconds. A request's first
five seconds of samples withhold a slot as `settle`; while the share can't be read, a guaranteed
slot opens anyway. Memory pressure is `kern.memorystatus_vm_pressure_level` (1 is normal). The
one-minute load is logged but decides nothing, since it reads high (27 to 66) on a half-idle Mac
running simulators.

### Queue order

An explicit promotion moves the existing record first under the coordination lock. Its `front` flag keeps
older arrivals that retry behind it while `queuedAt` still measures the real wait.
Every request records its arrival in `exclusive-queue.json`. A queued request holds no slot.
Admission drops a record whose process has ended or whose PID runs another process
([how a process is identified](#the-guard-and-the-process-record)), and a stop
removes its own. Order never creates another resource: a free checkout, an unlocked screen or the
model lock is still needed.

- **Arrival order holds across kinds by default.** An older one-slot request runs before a later whole-host
  or exclusive one; one-slot requests share slots with each other.
- **An older exclusive request** holds every later request back while the slots drain, with one
  exception: a later one-slot request may pass it while work admitted before it asked still runs and
  has held its slot for `EXCLUSIVE_PASS_SECONDS`, 10 minutes (`Admission._pass`, rule 8, D10). The
  exclusive request's arrival is its record's `queuedAt`, which never changes while it waits; `asked`
  moves. The guard records admissions in whole seconds, so one in the second of the arrival counts
  as after it. The request that passes is then judged as if no exclusive request were queued, so a
  limit that refuses it is the one its message and `blockers` name. The refusal of a request that may
  not pass names the running work the exclusive request waits for (`Admission._waited_for`), with the
  estimates backfill uses. They are only for the message and change no order.
- **An older whole-host request** keeps every slot from later work, and takes none until all are
  free; later one-slot work may backfill one when it is expected to end first (rule 6). An older wide
  request keeps the guaranteed slots only.
- **A place must be renewed.** A request holds anything back only while its process keeps asking,
  or says its work still waits; after `HEAVY_PLACE_SECONDS` it holds nothing back but keeps its
  arrival for its next attempt.
- Records carry `queuedAt`, `seen` (the last attempt), `asked` while an offer is under way, and
  `ordinary` or `wholeHost` to say their kind. An older toolkit reads an `ordinary` record as
  exclusive, so upgrade every running copy together.

**Preventing sleep.** Each physical admission starts `caffeinate -i -s -w PID` on the Mac that
took the slots, before any wait for the CPU to settle. The idle sleep assertion (`-i`) alone lets
a Mac return to maintenance sleep after accepting work during a brief wake. The system sleep
assertion (`-s`) covers that case on AC power. The PID belongs to the admission owner so
both assertions end even if that process dies. On release the owner stops and reaps its helper
outside the coordination lock. Waiting and inherited requests start no helper. If the helper
cannot start, Queuekeeper warns and runs the work. Both assertions leave the display alone.

**Keeping a gate's display awake.** The outer `qk run` consumes `QUEUEKEEPER_QUEUE_GATE` before
launching any commands. It passes the gate flag to `admitted_here` and, for a gate that needs
the screen, to the receiving Mac's work step alone. Dispatch also passes `--unlocked-screen`
because a retry can require it even when the checked-out lane says nothing about the screen.
While that gate waits for slots with a confirmed unlocked screen, only the first active request
can hold the Mac desktop plugin's display assertion. An earlier one-slot waiter counts here
even though the two requests could share slots. Admission checks the order under the coordination
lock and starts or releases the assertion outside it. A place held by an SSH helper has no assertion.

**Keeping a place across offers.** `qk run` and `qk admit` keep one place across local waits
between offers to other Macs, so a lane doesn't rejoin behind later arrivals. A dispatch carries
the request's age, translated to the receiving Mac's clock. Capacity preflight ignores exclusive
requests that arrived later. During an offer, `qk run` renews its place every third of
`HEAVY_PLACE_SECONDS` while its wait record shows no other Mac has started the lane
(`resources.Place.kept`, `lane_wait.unplaced`). Within seconds of another Mac starting the lane, the
place holds nothing back here. If the placement can't be told, it lapses as above. Independently
admitted child work, such as each part of a `self` lane, starts with a fresh age.

### A whole-host lane's places on other Macs

A lane is a whole-host lane on a Mac when it says `wholeHost`, and when its `width` reaches every
slot of that Mac (`slotsMax`, as the Mac's capacity reading gives it; `Offer.whole_on`). It takes
these places on those Macs. A lane that is only wide on a Mac (`width`, rule 5) takes none there:
placement reads each Mac's capacity for its width (`remote.spare`) and offers it where that many
slots are free. A lane that is whole-host by its width takes its place on a Mac at the keeper's turn
after that Mac's capacity is first read, and gives it up if the Mac's `slotsMax` later outgrows the
width. Once it holds a place on some Mac, a full Mac is sent nothing, also one where the lane is
only wide: that Mac is read every 30 seconds at most and offered the lane when the reading shows
room for its width. Until [#690](https://github.com/vocaro/queuekeeper/issues/690) only `wholeHost` gave a place,
so a gate that declared `"width": "jobs"` with eight jobs held none on Macs of seven slots.

Once a whole-host lane's first wait here ends unadmitted, `qk run` starts a *holder* over SSH on
each other Mac of the farm that may run the lane, and says it holds a place in that Mac's queue.

- **A place** is a queued whole-host request in that Mac's `exclusive-queue.json`, labeled
  `LABEL (waiting, sent by NAME)`, owned by the holder. It claims no checkout and holds no slot.
  The holder records the project checkout pool and its count. Under `coordination.lock`, admission
  treats the place as eligible to keep heavy slots when its pool has a usable free checkout or a
  held checkout lock names the place. When every usable checkout is occupied by other runs, the
  place keeps its arrival but temporarily stops holding heavy slots back. This allows admission
  of the runs that can free those checkouts, including a provision or ad hoc command with no timing
  history. The capacity reading applies the same eligibility rule.
- **Checkout priority.** A receiver uses the same coordination lock to probe unclaimed earlier
  gate places and keep the last usable free checkout for them before claiming one for a later
  arrival. The checkout lock record names the receiver and the sender's place before releasing the
  coordination lock. The receiver retains that flock across placement, provision, work, and result
  collection. A held lock with an unreadable owner still occupies a checkout, and an unlocked record
  proves no owner. This permits priority to return as soon as a usable checkout can be claimed,
  without taking heavy capacity in order to wait for a checkout. Legacy places without checkout
  metadata use their previous priority rule.
- **Renewal.** The sender writes to each holder every third of `HEAVY_PLACE_SECONDS`. When the
  sender ends, the connections close and holders remove their places at once; a silent sender's
  place lapses after `HEAVY_PLACE_SECONDS`, and its holder ends after twice that. An unreachable
  Mac holds no place and is retried at each renewal. A Mac a probe missed gives up its place, and
  takes it again once a probe reaches it, since it isn't offered the lane until then.
- **Starting.** The sender reads the Macs every 30 seconds at most (`PLACED_WAIT`). After the
  initial offer, these checks send work only to a Mac whose capacity reading says it has room.
  A Mac doesn't count the lane's own place as ahead of it; the lane is offered there, carrying
  `QUEUEKEEPER_ADMISSION_PLACE` so its `provision` lane and the lane itself are admitted past it.
- **Never twice.** One process starts the lane, in one place at a time. Admitted here, it gives up
  its other places before its command starts; started elsewhere, within one renewal.
- **Screens.** A lane that needs an unlocked screen has a place on a Mac only while that Mac's
  screen reads unlocked (`unknown` counts as locked), checked every 5 seconds.
- **No place** is taken by exclusive work (it joins another Mac's queue only after 900 seconds of
  declined offers), one-slot work, `--if-free` requests, or a lane that stays here.

### A VM lane's places

A lane that needs a VM is sent to a Mac only once a survey finds room there, every 30 seconds
(`remote.wait_isolated`). While it waits it holds a place on each Mac that it waits for, this Mac
included, through the same holder (`remote.EnvironmentPlaces`), so that whole-Mac work that arrives
later doesn't start first ([#736](https://github.com/vocaro/queuekeeper/issues/736)).

- **What it keeps back** is what the lane's own request there would (`placement.environment_place`),
  by the greater of the lane's width and its VM's slots: every slot, the guaranteed slots, or, for one
  slot, nothing from other one-slot work.
- **No place** is taken on a Mac whose VM, memory or disk budget is full, since its slots would stand
  idle until that ends, nor on one that is paused or about to restart. A Mac that a survey can't read,
  often a busy one that answers late, keeps the place it has for `HEAVY_PLACE_SECONDS` after its last
  reading, and takes none until it is read. The next survey
  that finds only slots or CPU in the way takes the place again, at the lane's original arrival.
  Exclusive work, `--if-free` and a run waiting for its project's own VM limit take none.
- **The hand-over.** The run carries its age and the place's identity to the receiver, whose request
  passes that place. The sender stops renewing it, and the receiver takes it out once it admits the
  lane. It also goes when the delivery or the sender ends.
- **Inside another admission** an isolated run is refused before it waits, so its place never waits
  for slots its own caller holds.

The holder's file is sent with each place, so the VM's Mac may run an older Queuekeeper.

The run itself needs the sender's exact revision there. A command keeps the landed copy it started from,
while each Mac's shared checkout follows `origin/main` in its own time, so either can be ahead. The receiver
then hands the request to its own copy of the sender's commit (`isolated_transport.landed_copy`), but only if
its `origin/main` holds that commit, after one fetch if need be. It refuses any other
([#752](https://github.com/vocaro/queuekeeper/issues/752)).

### Nested admission

Nested work reuses its inherited admission and never takes a second slot. Admission exports
`QUEUEKEEPER_RESOURCE_TOKEN` and keeps its lock descriptors open across `exec`. A nested `qk run`,
`qk admit` or project gate validates them against the lock files, the owner's nonce, its guard
entry and its process start, then runs inside the outer admission without waiting behind a queued
exclusive request. An exclusive request inside shared admission is refused, as is a model request
inside an admission that doesn't hold the model.

The process supervisor and `qk unittest` pass a child only the descriptors their own process
holds. A child started by a plain `subprocess` call keeps the token but not the descriptors, so a
nested admission there is refused rather than given a slot. A process wrapper must forward the
descriptors; copying the token's environment alone transfers nothing.

### Process supervision

`processes.supervise`, which `qk run`, `qk admit` and the resource CLI use, makes sure nothing a
command starts outlives it unseen.

- **Starting.** The command starts in a new session and process group. The supervisor captures the
  root's start identity (`ps -o lstart=`) before `poll()` can reap it. A command that cannot start
  raises `NotStarted` and releases admission.
- **Sampling.** The supervisor lists every process about every 50 ms while its command runs. Each
  listing (`processes.snapshot`) reads the kernel's process table through `sysctl`'s
  `KERN_PROC_ALL`, the table `ps` reads, and formats each start as `ps -o lstart=` prints it,
  padding included, so that identities from either source compare equal. A `ps` for each sample
  took 24 ms of CPU and this takes about 2 ms, and with every lane and nested test supervised the
  difference was a large share of a gate's CPU (#257). The listing falls back to `ps` when the locale
  would have `ps` print a start differently (anything but C, POSIX or `en_US`), or when the table
  cannot be read or doesn't list this process.
- **Signaling.** It signals the group and each observed descendant by PID, checking each one's
  start identity, since Swift drivers start other groups and sessions. A refused signal never ends
  supervision: Darwin answers `killpg` with EPERM when the group's only member is an unreaped
  root. An unknown or reused PID is never signaled. A process first seen after the first signal
  gets it once, unless its parent is an admission owner, which forwards the stop itself.
- **The grace.** Once the root exits, its descendants have 60 seconds, then SIGTERM and SIGKILL
  10 seconds later (120 seconds for a foreground run, which restores the Mac first). Programs
  inside an Xcode bundle that launchd adopted, other than `xcodebuild`, get no grace. A lane's
  `timeout` bounds only the root.
- **Stops and timeouts.** SIGTERM, SIGINT and SIGHUP are a stop. Once admitted, the job first marks
  its guard entry uncertain, in case SIGKILL follows, then forwards the signal and sends SIGKILL
  10 seconds later. A later signal doesn't hasten SIGKILL, since a task stop can deliver SIGTERM
  twice. When the deadline has passed, the supervisor checks whether the root is still running
  before it sends a timeout signal. A root that is still running is stopped the same way and the
  run raises `TimedOut` (exit 3). If a delayed sample first discovers the root's exit after the
  deadline, the root keeps its status because polling gives no exit time.
- **Nested owners.** When SIGKILL falls due and an observed process is an admission owner, the
  outer supervisor waits up to `SETTLE_WAIT` (30 s) more for it to stop its own command and settle
  its entry.
- **Processes that stop themselves.** Some commands must run more commands after a stop, to put back
  what they changed. Such a process enters `processes.self_stopping()` inside `forwarding_signals()`,
  before it changes anything, which registers its PID and start beside the guard
  (`GUARD.self-stopping/PID`). Every supervisor above it then signals it and leaves the processes
  below it alone, and SIGKILL waits up to `SELF_STOP_WAIT` (120 s) for it, then for the ordinary
  grace from its end, so that what started it can end too. It must end its own commands: those still
  running after it are signaled then. `qk apple simulator-tests --voiceover` does this, since a stop that
  reached its own `simctl` and `devicectl` left VoiceOver on and the simulator booted and reserved
  (#545). `qk android emulator-tests` and `qk android cargo` do it too, to release their emulators
  (#683). Raising the grace alone would not help, because commands started after the stop are signaled
  too.

**The final census.** A nonzero exit, a stop or a timeout counts only after a census. At each
sample the supervisor records the process group and session (`os.getsid`, since `ps -o sess` prints
0 on macOS) of each live observed process. Once all have ended, any live process in one of those
groups or sessions leaves the run uncertain. It checks groups and sessions, not PIDs, because PIDs
wrap within minutes; an ID that is now a live process's PID is skipped, since the kernel never
reuses a PID that still names a group or session. It cannot see a child that moved to its own
session and was orphaned between two samples. A zero exit has no census.

When the census finds nothing, admission is released; otherwise the entry stays uncertain for
recovery. A push keeper that supervises its own commands applies the same census to a command that
fails, and keeps its checkout's transaction lock (`"failed": true`) until someone reads why.

**Testing supervision code.** Bound stalls, not durations: start a timeout under test only once
the real descendant has published its identity, and check a bound the supervisor enforces at each
sample rather than with a wall-clock limit on the run.

**Using `Admission` directly.** The supplied commands leave admission normally and return the
child's status. A caller using `Admission` itself must leave the context before raising
`SystemExit` for a nonzero result, since an exception inside it keeps the entry uncertain. To stop
as the commands do, enter `processes.forwarding_signals()` and pass
`on_stop=admission.interrupted` to `supervise`. Run long-lived processes through `supervise`, or
record them with `Admission.observe`, since recovery sees only the record.

### The guard and the process record

Three kinds of marker hold work, each freed differently:

- **Admission's guard**, `/tmp/queuekeeper-gate-suite.lock.warm-push-guard` (or
  `QUEUEKEEPER_GATE_LOCK_FILE` with `.warm-push-guard` appended), records each owner. It is never
  reclaimed by time, only by PID. Read its path from `resources.guard_path`, never from the name
  (**The guard's place**, below).
- **The exclusive queue**, `exclusive-queue.json`, records waiting requests, which hold nothing and
  are dropped when their process ends.
- **The device record's lock**, `device-handoff.json.lock`, is an `flock` the kernel releases. A
  reservation in the record ends only by its owner's release or an attended recovery.

**How a process is identified.** By its PID and its start, since a PID is used again. The text of a
start is what `ps -o lstart=` prints: local time with no zone, so one process reads differently once
its Mac's time zone has changed, or to a reader whose `TZ` differs (vocaro/queuekeeper#667). Daylight
saving alone changes nothing, as a start prints in the offset of its own moment. Records keep the
text, which older versions compare, and admission's own records also keep `born`, the kernel's start
in seconds since the epoch: the guard's entries, the queue's requests, their observations and
withdrawal receipts, the process record's first line and a dispatch's record. A place that
`place_holder.py` holds for another Mac has only the text, as that program runs by itself. Where a
record has `born` and the kernel answers, it alone decides (`offload_host.same_process`), but only a
`born` that some zone prints as the recorded text is believed (`offload_host.stated_birth`), so one
left behind by a writer that changed the record's process is read past. A text in another locale's
form, such as `Thu 24 Dec 03:42:00 2026`, cannot be checked so; its `born` is believed where its seconds
are the text's and the process now at that PID was born then. Otherwise
`offload_host.same_start` compares the texts and answers yes, no, or `None` for two that differ by a
whole number of quarter hours within 26 hours, as two zones print one moment. Never compare two start
texts with `==` across time or processes; on `None`, take the side that does no harm: keep a holder,
a place or a registration, and signal or delete nothing. A process that took the PID that far from
the recorded start to the second reads `None` too, so without `born` it is taken for the recorded one.

A supervisor goes further, as it signals by what it compares. It keeps each process's start as first
seen, with the kernel's birth to the microsecond (`processes.Sightings`), and puts that text back into
every later listing and CPU reading of a process the birth proves to be the same, so that `supervise`
and `end_tree` go on comparing texts exactly. A birth is kept only where it prints as the text first
seen. A process with no proved birth, as in a locale whose `ps` prints dates another way, is taken for
another after a change, and is not signaled.

**The guard's place.** Every account may write in `/tmp`, and the guard's name is free there while
nothing is admitted. So `offload_host.guard_file` uses the usual path only while it is free or holds a guard that
this account owns. Otherwise, or when writing there fails, admission keeps its guard in the slot directory, which
only this account can write in, until that guard's last entry goes. Admission chooses again at each attempt, under
the coordination lock, and an admitted owner keeps the place it was published in, which its token names.

Owning a file does not show that this account put it there: macOS lets another account hard-link one of this
account's files and move the link in later, even an old guard. So in a folder others can write in
(`offload_host.exposed`), admission stops processes only for an entry that this account's own records vouch for
(`Admission._vouched`): the admission log shows it admitted and not gone (`resources.logged`), or, where the log
could not be written, a slot's file names it. An entry whose owner runs must be vouched for or hold its slots, or
it is dropped. A process record must begin with its own admission's line (`resources.own_record`).

The usual path stays the default because versions of Queuekeeper that know only that path run side by side on one
Mac: each must see the others' owners, or it could take their processes and simulators for leftovers. While a guard
is aside, an older version may admit work at the usual path, so `guard_owners`, `guard_entries` and `admissions_now`
read both; recovery, and the count of stranded slots, work on the one admission uses. The older version does
not see what is aside. A guard at the usual path that does not parse, whoever wrote it, also sends admission aside
and is left as it is; elsewhere it stops admission until someone looks at it. The slots' own
locks hold either way. The folders beside the guard follow the same rule (`offload_host.guard_folder`), and their
readers read both. A guard that `QUEUEKEEPER_GATE_LOCK_FILE` names has no other place, and one that another account
owns there is refused as unreadable. With `HEAVY_SLOT_DIR` alone, the guard is in that folder, since the slots and
the log there vouch for no other namespace's entries.

**The guard's format.** JSON with `"vocaroEngineering": 1` and `owners`, an object of entries by
identity. Each entry has a positive integer `pid`, a `start` string, a `label` string and an
`exclusive` flag, and may have `born`, `model`, `uncertain` and `admitted`. It may also have `limitEndsAt`,
the ISO 8601 time when a limit its caller stated ends (`qk admit --time-limit` or a lane's own
`timeout`), which a waiter judges its deadline by
(`lane_wait.after_deadline`, shared with the foreground wait). Unknown fields are read past.
A guard with one bad entry, or without an `owners` object, is out of format as a whole: admission
and `qk admissions recover` refuse it, never overwrite it, and nested work inside it fails.

A job leaving admission changes only its own entry: a clean exit, or a stop or timeout that saw
everything end, removes it, and the guard with its last entry; anything else marks it uncertain.

**The process record**, `<guard>.IDENTITY.jsonl`, lists what supervision saw of an owner's
commands. Admission writes its first line under the coordination lock before publishing the entry,
and gives up its slots if it can't: `admission`, `owner` as `[PID, start]`, the owner's `group`
and `session`, its `ancestors`, and `supervised`. Supervision then appends, per command, `argv`
before it starts, `root` once started, the `processes` and `spaces` (groups and sessions) each
sample first sees, `closed` times for spaces, and `settled` once the command is confirmed ended.
Nested work in another process writes nothing. A line that can't be written deletes the record, so
recovery never trusts an incomplete one. Callers that supervise their own commands append the same
lines through `Admission.observe`.

### Lock reclamation

**An ended owner.** When admission can't confirm an entry's owner still runs (its PID is gone,
runs another process, or its start can't be read), it frees the entry at its next attempt
(`resources.free_holder`). It sends SIGTERM, then SIGKILL 3 seconds later, to the owner and to each
process its record names and everything below them, each only while its PID still has the recorded
start, and never to itself or its ancestors. A process whose start was recorded in another zone is
not signaled; the line names it. A root recorded before its start was written counts
with the start it has now, when that falls between the owner's start and the record's last write.
It then removes the entry and its record, frees the slots and the model, replaces any lock file
something still holds, logs a `reclaimed` line and prints `heavy: reclaimed …`. Uncertainty about a
holder never keeps a slot held: jobs can be rerun, and the queue moving matters more.

**An uncertain entry whose owner still runs** is recovered instead, automatically or with
`qk admissions recover`, once all of these hold:

- its owner has ended (a `ps` that can't say counts as running);
- it has a whole process record naming each unsettled command's processes, or naming none for an
  owner that supervises every command;
- the final census against that record finds nothing, skipping processes born after the recorded
  close of every unsettled command in their group or session;
- for a record naming no command, nothing that started no earlier than the owner remains in its
  group or session.

Otherwise it changes nothing and exits 1 naming what still runs. Until recovered, a stranded entry
counts as the slots it held (every slot for exclusive work, and the model if held); exclusive work
waits behind any stranded entry. This repository's `.claude/settings.json` lets agents run
`qk admissions recover`, since it removes only provably finished entries. `qk admissions remove`,
which no allow rule matches, is for the rest, after a person has checked by hand.

**Tests and the real guard.** Every test module imports `tests/host_isolation.py`, which redirects
the guard and `HEAVY_SLOT_DIR`; `test_host_isolation` fails a module that doesn't. A test that
starts `qk` with its own `env=` builds it from `os.environ` or `host_isolation.reduced`, or passes
`--unadmitted`. `host_isolation` clears every `QUEUEKEEPER_*` and `HEAVY_*` variable a run sets, or
lists it in `INHERITED` with why that is safe. The test that holds it to this (`toolkit_variables`) reads a name
of those prefixes where the code writes it in a string or as a keyword argument's name, not a Python constant
named with the prefix. A variable of another name, such as a dispatch's
`DEVELOPER_DIR`, is found where the code writes it into a child's environment (`child_variables`,
which says what it cannot see) and is held to the same rule. A test that mocks `subprocess.run` and admits work
sets its own `HEAVY_SLOT_DIR`.

### The admission log

Each Mac appends one JSON line to `~/Library/Application Support/queuekeeper/admissions.jsonl`
when a request is admitted and another when it ends, plus one for a request withdrawn unadmitted
and for each recovery or reclamation. Refused attempts and nested work write nothing. A line past
8 MiB first rolls the file to `admissions.1.jsonl` and each older file one number up. Four are kept
(`offload_host.LOG_GENERATIONS`), about eight days of a busy Mac. `qk admissions log` and `usage` read
them all; other readers need only the newest two. A log that can't be written never holds up
admission.

| Field | On | Holds |
|---|---|---|
| `time`, `event` | every line | UTC time; `admitted`, `ended`, `withdrawn`, `recovered` or `reclaimed` |
| `identity`, `pid` | every line | The request's nonce, pairing admission and end; the admitting process |
| `kind`, `label` | every line | `heavy`, `model` or `exclusive`; up to 160 characters |
| `slots` | `admitted`, `ended` | The slots held |
| `wholeHost` | `admitted`, newer `withdrawn` | True for a whole-host request. New withdrawals also record false explicitly. |
| `slotSource`, `askedWidth` | lines of a request that takes the whole Mac | What asked for it, a key of `slot_sources.WHOLE_MAC`, and the width for a source that is one. Absent from an older version's lines, whose source is unknown |
| `foreground` | `admitted`, `withdrawn`, recovery lines | Whether the request itself asked for the Mac's foreground. Absent from an older version's lines |
| `waited`, `held` | `admitted`/`withdrawn`, `ended` | Seconds to admission; seconds held |
| `settled` | exclusive `ended` | The settle wait's `seconds`, last `busy` and whether it read `quiet` |
| `holders`, `load`, `busy` | `admitted`, `withdrawn` | Admissions in the guard, load and busy share when asked |
| `wait` | a refused request's `admitted` or `withdrawn` | `refusals` by kind, `first` and `last` kinds, `load`, `busy` and peak `memory`. New lines also record `blockers`, distinguishing queued work, holders, and the CPU samples while a whole-host request lacked guaranteed slots, and `extraSlots` while it waited for slots beyond them. `environmentRecord` counts refusals for slots, or the model, that only a VM setup or guest record holds. |
| `stranded` | when one was counted | Each stranded entry counted |
| `environmentRecords` | the `withdrawn` line of a request whose latest refusal was for one | Each record from `environments.json`: `record` (`baselineSetup`, `attempt` or `journal`), `name`, `profile`, `slots`, `model`, `supervisor` (`running`, `gone` or `unknown`) and, once it is gone, the `recovery` command; for an unreadable `journal`, `why`. Only `error` when they could not be named |
| `gateId` | whole-host and wide requests | The queue place's identity across slices and offers. A timed-out slice marked `retained` leaves the place for another attempt. A `gate-expired` line ends a final local timeout without counting a second request. |
| `backfill` | a backfilled request's `admitted`, `ended` | `expectedSeconds` (its lane's p90 here), `marginSeconds`, `slotsFreeAt` (when every held slot was expected free), `beside` (the waiting lane), its `gateId` and `otherHolders` (admission identities at the decision). On `ended`, `overrunSeconds` measures time past `expectedSeconds`. |
| `passedExclusive` | the `admitted` line of a request that passed queued exclusive work | A list, one item for each exclusive request passed: its `request` id (its own `admitted` line's `identity`, unless it waited in several slices), `pid`, `label` and `askedAt` (when it first asked), and the `holder` that allowed it, the longest running from before it: `identity` (as in that work's own lines), `label` and `admitted` |
| `outcome` | `ended`, `withdrawn` | `released`, `not-started`, `stopped`, `timed-out`, `uncertain`; or `timed-out`, `stopped`, `failed` |
| recovery fields | `recovered`, `reclaimed` | Census counts, `automatic` or `byHand` with `why`; what was signaled, survived and replaced, and `by` |

The guard entry, the queue record and the waiting request's record carry the same three fields, which only
reports read: no admission rule may. `offload_host.source_of` reads them from any record and gives null for
one that is missing or has a wrong type. They are not among `resources.LATER`, whose types admission checks,
so a Mac with another version never refuses a guard for them. Work sent to another Mac is admitted there by its own
command and configuration, which says its source again. Only a place held there carries the sender's
(`place_holder.py`). `offload_host.capacity` gives them for the work it names, as `sources`, beside the
labels an older version reads alone.

An `admitted` line with no `ended` line is still held, or was killed and a `recovered` line will
follow. The refusal kinds are those of the waiting messages. Older lines lack some fields, and may
count `load` or `legacy` refusals.

`Admission._count` adds to `wait.backfillRefusals` only for a final `wholeHostAhead` blocker.
The requesting lane can lack a timing identity or passing history. The holder's separate reasons
are `holderNoTimingLane`, `holderTooLittleHistory` and `holderPastEstimate`. The older
`holderEndUnknown` remains readable. Before joining old slices, the reader bounds a single cause
by its reservation count and omits a split it cannot recover among multiple causes.

For `qk admissions log --wait-breakdown`, `backfill.py` matches the place held by the sender
to the receiver's `QUEUEKEEPER_ADMISSION_PLACE`. It uses the original admission and release
times, including records outside the request filter. Only the gate endpoint can come from
another Mac. Older backfills need a unique local wait covering their admission. The report
sums intervals per gate where only its backfilled jobs occupied slots. It counts incomplete
cases separately. Even a run below p90 can hold the last slot after an earlier job finishes early.

### Reporting on the admission log

`qk admissions log` and `qk admissions usage` divide into three parts:

| Part | Owner |
|---|---|
| Reading the logs, asking the Macs and the present time | `resources`: `read_log`, `gate_endpoints`, `usage_main` |
| Calculating and wording | `admission_reporting`: `summarize`, `log_lines`, `request_lines`, `usage_lines`, `placement_lines`, `window_lines`, `capacity_lines`, `foreground_line` |
| Printing and the exit status | `resources`: `report`, `usage`, `usage_main` |

`admission_reporting` takes log entries, the period's boundaries and capacity readings. A capacity reading
is `offload_host.capacity()`'s dictionary, or a string saying why the Mac could not be read, and what it
means is placement's to decide: `CapacityRules` carries `remote.spare`, `remote.settings_reading`,
`offload_host.KINDS` and the memory pressure names. `resources` still answers to the old names
(`resources.summarize`, `resources.placed` and the rest) and loads the module only when one is used.
Admission must not import it, and it takes no lock, starts no process and reaches no Mac;
`tests/architecture/test_admission_reporting.py` checks both.

### The wait history

A lane's wait record, which `qk queue status` reads, goes when its run ends, and waits that hold no
slot never reach the admission log. So each Mac appends a line to `waits.jsonl`, beside its
admission log, each time a wait on it ends: it is cleared, becomes a wait of another kind or on
another Mac, or the run ends (vocaro/queuekeeper#233). At 4 MiB the file moves to `waits.1.jsonl`.
Only the Mac a wait is on writes it, and a failure to write prints a line and stops nothing.

Each line holds `time`, `event` (`wait`), `project` and `lane` (the outermost run on that Mac,
`provision` for the step before a sent lane), `kind` (`screen`, `admission`, `foreground`, `space`,
or `overflow`, `unreachable` or `alone` while waiting on an offer), `mac`, `start`, `end`,
`seconds`, `wholeHost`, `reason` (the last words, up to 300 characters), `ended` (`cleared`,
`became a wait for KIND` or `the run ended`) and, for a sent run, `dispatchedFrom`. A wait that goes
on under other words is one wait. `qk admissions waits --there LOG` reads a copy of the first farm
Mac's history instead of asking it.

### The timing history

`lane_timing.py` keeps each Mac's `timings.jsonl` beside its admission log, moved to
`timings.1.jsonl` at 2 MiB. `qk run` appends a `run` line (`time`, `project`, `lane`, `seconds`,
`commit`) for each passing whole run on that Mac, timed from the lane's own work, compile step
included, to its end. `qk timing stale` appends a `stale` line (`lane`, or `*`, and `reason`). A
lane's baseline is the nearest-rank p90 of its newest 20 runs after its latest mark, given at least 5.

A diagnostic can set `QUEUEKEEPER_TIMEOUT_CALIBRATION_EXCLUDE` to carry a reason into its receipt
and passing timing line as `timeoutCalibrationExcluded`. A dispatch sends the reason in its plan
so the receiving Mac can set it for the harness and its nested lanes. For a pass already recorded,
`qk timing exclude` appends a `timeout-exclusion` line that identifies the pass by project, lane,
original time, commit and duration. Doctor uses both kinds of exclusion when selecting its timeout
samples. The ordinary baseline continues to use the journal's passing runs.

`lane_timing.Pace` writes the baseline as the lane starts work to `LANE.json.timing` beside its wait
record. The baseline has no warning text, so older readers ignore it. While the lane's command runs,
`processes.supervise` asks its `Pace` once a second (`pace`), as it reads a stall monitor. A warning
goes to the run log and stderr, and replaces the live timing record with the warning and baseline.
`offload_host.relay_wait` sends that file back with the wait record,
`lane_wait.relayed` writes it here, and `GateWatch` copies it into the round's account as the gate's
`timing`. Past a fail threshold the run raises `processes.TooSlow`, a `TimedOut` whose stop and
cleanup are a timeout's but which `qk run` concludes as a failure. `supervise` asks the pace before it checks the timeout, so
a sample that a loaded host stalls past both, as `ps` can, still ends the run as too slow. In a lane group,
`parallel.lanes` gives each member its own `Pace` (`group` set), concludes a `TooSlow` member as a failure
and records each passing member under its own name. The members share one `LANE.json.timing`, which `qk run`
clears as the group starts: `lane_timing.grouped` keeps each member's record under `lanes` and puts a
failure's words first. A dispatch carries this Mac's
stale marks in its plan (`timingStale`), which the other Mac reads from `QUEUEKEEPER_TIMING_STALE`.
`budgets.gate_warnings` drops entries settled before the gate's mark.

The sending Mac of a direct remote run appends a `step` line (`project`, `lane`, `host`, `seconds`)
for each passing whole single-lane run whose connection held: `remote.Progress.widest_step`, the
longest wait between recognized progress lines as they arrived here, from the log's first line to
its last. `lane_timing.slowest_step` takes the largest of the newest 20 for that lane and host after
its latest stale mark, given at least 5. The clock line names it, and `Progress.beat` reports a
longer wait and sets the direct-status state, but never stops the lane: that policy belongs to
vocaro/queuekeeper#70.

### Landing estimates

`landing_estimate.py` times the queue's rounds for `qk queue status` (vocaro/queuekeeper#49). As
`Worker.round` starts an ordinary round, one that is no bisect's half and no split batch, it keeps the
round's `workload` (`landing_estimate.workload`: the lanes run, the group members chosen and a digest
of those lanes' definitions) in the round's account and in `round_timing`. `Worker.keep` writes
`roundSeconds`, `workload` and `mac`, the normalized Mac of the round's last lane, into `batch.passed`,
unless the round reran failed tests, reused a lane's pass or ran on an unknown Mac. The journal is
the repository's, so the history is too. `merge_queue.landing_estimates` reads those events, plans the
rounds ahead on main's configuration with the paths each entry's commits change, through
`docs_first` and `without_docs` as `Worker.docs_ahead` does, and gives each waiting entry its
estimate from `landing_estimate.estimates`. A failure there makes every estimate unknown with its
error and never fails the status.

A round's range runs from `landing_estimate.LOW_PERCENTILE` (25) to the p90 of its newest 20 passing
rounds, so that the low end is an earliest time most rounds do not beat (vocaro/queuekeeper#467).
`merge_queue.journal_estimates` writes each shown estimate as an `entry.estimated` event when
`landing_estimate.moved` says it is the entry's first, it became known or unknown, its unknown reason
or rounds changed, or a time it names moved by more than the larger of `MARGIN` (5 minutes) and
`SHARE` (20%) of its span, comparing the time each end names, not the seconds left. This keeps a
heartbeat from writing a line each. The write is wrapped so that a journal that cannot be read or
written changes nothing. `qk queue estimates` (`landing_estimate.compare`) judges each landed entry by
its first range.

To rerun the backtest that chose the low end, run
`python3 -I tools/probes/landing-backtest.py [JOURNAL] --low 50 --low 25 --low 10`. For each timed passing
round it takes the range the earlier rounds would have given and reports how often the round came
in faster than the low end, inside the range and slower than the high end, with the Mac known and not
yet known. On the journal of 2026-12-08 (98 timed rounds, 44 with their Mac known), the share of rounds faster than
the low end was 43% for the median, 25% for the p25 and 11% for the p10, with the range widening from 2.9 to 4.0 and 4.3 times
its low end; the high end was exceeded by 7%.

### How agents' tools stop commands

Measured with the probes below. The rule that follows for every agent is in the [user
guide](user_guide.md#deadlines-and-stopping-commands): follow an admitted command to its result,
and never stop its task to retry or end it early.

**Claude Code.**

- A command that outlasts its tool timeout moves to the background and runs on. A subagent that
  ends its turn, a fork included, leaves its background commands running.
- TaskStop sends SIGTERM to every process descended from the task's shell, then SIGKILL 1.5 seconds
  later. Its scan of descendants is abandoned after 500 ms, when it signals the shell's group
  alone, so it can miss a child in its own session. `qk admit` runs in the shell's group, so it
  always gets the SIGTERM, but a command that hasn't ended by SIGKILL leaves its entry uncertain.
- Stopping a subagent, by TaskStop or from the app, stops every command it started, background
  ones included. A subagent that ends at the usage limit leaves nothing behind.
- Interrupting a turn stops only its foreground command. Archiving or deleting a session from the
  sidebar, or quitting the desktop app, stops its background commands.

**Codex.** Its shell tool never times a command out; it returns after the requested wait and
leaves the command running under a session handle. When the session ends, the command gets SIGKILL
with no SIGTERM, so an `qk admit` there never marks its entry uncertain and its command may run on
unsupervised. `codex exec` ends its session with its turn. A Codex Desktop thread keeps its
commands past its turn; archiving the thread ends them, closing the window doesn't.

### Probing stop signals

`tools/probes/stop-signals` holds standard-library probes for measuring what an action does to a running
command:

- `siglog.py LOG child SECONDS` logs each SIGTERM, SIGINT and SIGHUP it gets, and starts a child in
  a session of its own that does the same; each writes `exiting` after SECONDS.
- `watch.py LOG OUT SECONDS` polls every 5 ms for each process the log names, and its shell, and
  records when each is gone.
- `detach.py COMMAND …` starts a command in its own session under launchd, out of reach of a stop.
- `report.py DIR` prints each probe's signals and ends in seconds from the first signal.

```sh
K=~/Development/queuekeeper/tools/probes/stop-signals D=/private/tmp/stop-probe/NAME
mkdir -p "$D" && python3 -I "$K/detach.py" python3 -I "$K/watch.py" "$D/probe.log" "$D/probe.watch" 1800
python3 -I "$K/siglog.py" "$D/probe.log" child 300 && true    # run by the tool under test
python3 -I "$K/report.py" "$D"                                # once the action is done
```

`&& true` keeps the shell as the probe's parent, as Claude Code's Bash tool has it. In the report,
a process signaled that went without `exiting` was killed after the signal; one gone with no
signal was killed by SIGKILL alone; a `session-child` that ran to its end while its `child` was
signaled was missed; and both running to their end means the action stopped nothing. A stop or
quit in the Claude desktop app is the owner's to perform; the session starts the probe and reads
the report.

## Scheduling

Scheduling here means admission on each Mac, placement across the Macs and the merge queue's
order. This section states what they are for, the rules in force with the reason for each, and
the choices behind them. Read it before changing admission, placement or the queue's order,
and weigh a proposal against these goals rather than against the latest incident.

### Goals, in order

Scheduling optimizes for throughput without starving jobs, respects each Mac's CPU limit, balances
load where possible, and treats every Mac alike except for its own settings. Where two goals
conflict, the earlier wins:

1. **A verdict is true.** A pass, failure or timing describes the commits, never what else the
   Mac was doing. Work that could not be measured runs again rather than passing or failing.
2. **Each Mac stays within its own limits.**
3. **Nothing waits without bound.** Arrival order is the default. Only an explicit user request
   through `qk admit --front` or `qk admissions front REQUEST` gives work priority on this Mac.
4. **Landings flow, and no Mac idles while work waits.** This is the objective the first three
   bound: entries landed per hour, across every project.
5. **A session's own run starts soon**, served by spare capacity unless the user explicitly asks for priority.

Two rules stand beside them. **The owner is not the scheduler**: Queuekeeper chooses the Mac and
the moment, and a queue holds for the owner only over a cause only the owner can fix. **No Mac is
special**: Macs differ only by their own settings (CPU limits, which kinds of work each takes and
which labels each has). In one sentence: land as much as the Macs can verify truthfully, within
each Mac's limits, in arrival order by default with bounded waits, and only then make a single run start
sooner.

### Resources

| Resource | Per | How much | Taken by |
|---|---|---|---|
| Guaranteed slot | Mac | `slots` (3) | Any admitted work under `busyLimit`; the first job at any reading |
| Slot beyond them | Mac | up to `slotsMax` (half the cores) | One-slot work, one at a time, under `busyLimit`, normal memory pressure, after `settleSeconds`; while a whole-host lane waits, only backfill |
| Whole host | Mac | one lane | A whole-host lane: every guaranteed slot, once every slot up to `slotsMax` is free; nothing else admitted beside it |
| Exclusive host | Mac | one request | Exclusive work: every slot and the model, once the CPU reads quiet or after 300 s |
| Model and GPU | Mac | one run | A model run, with one slot |
| Unlocked screen | Mac | a state | A lane with `"unlockedScreen": true` |
| Foreground | Mac that takes it | one holder | A foreground lane or command, coordinated with admission |
| Device, pool simulator | device; project and Mac | one holder each | Device and simulator lanes, under a reservation |
| Checkout | project, on another Mac | four | Any run sent there |
| `main` | repository | one worker, one batch, one stacked gate | A queue's entries |

`busyLimit` bounds when work starts, on a Mac and in placement, and when a worker reruns after no
verdict. It doesn't bound what work does afterward: a slot holds a lane however many processes it
starts, nothing is preempted, and load that never asks is not counted, though it delays every
admission but the first.

Admission knows a request's kind, arrival and label, not who asks: a queue's gate and a session's
hand-run lane are requests alike, and two one-slot requests count the same however many cores
each uses.

### Rules in force

**On one Mac.**

1. All heavy work asks one queue per Mac; a private pool is not allowed. *Work that skips the queue
   can overload a Mac and starves the work that asks.*
2. First come, first served unless the user explicitly asks to move work first. *A class that goes first starves
   what it passes, and admission can't tell how long work will run.*
3. `busyLimit` bounds every admission but a Mac's first job. *A fixed number of slots leaves a
   Mac idle or overloaded, so the load reading decides whether there is room. The first job is kept
   so load that never asks can't stop all work.*
4. Each Mac sets its own limits; raise `slotsMax` and `busyLimit` to load a Mac more, not `slots`.
   Setup writes 70% for its Mac; the default, which an added Mac keeps, is 90%. *Each guaranteed
   slot added makes a Mac worse for gates.*
5. One whole-host lane per Mac, running alone: it starts once every slot up to `slotsMax` is free,
   those beyond the guaranteed ones too, and nothing is admitted beside it. A lane that declares a width N
   counts as N slots, the guaranteed ones first, takes them whole, and leaves the rest of the slots
   up to `slotsMax` to one-slot work, which takes them by the usual tests (the guaranteed slots by the
   CPU limit, those beyond by the settle time, CPU and memory). *A gate's load dips between phases, and
   work admitted on a dip beside a whole-host lane would leave the gate unmeasured, or overpack the Mac
   and end with no verdict; a declared count is not a reading, so it holds through the dips. A width that
   reaches `slotsMax` is whole-host there* (D8). Until 2026-12-13 a whole-host lane waited only for
   the guaranteed slots and started beside one-slot work beyond them (56 of 200 gate starts, 629
   minutes of overlap); the owner decided it waits for them too (vocaro/queuekeeper#536). A wide lane
   below `slotsMax` is unchanged: it takes its width and shares the rest.
6. A waiting whole-host lane keeps every slot, guaranteed and beyond, from later arrivals, and a
   waiting wide lane the guaranteed slots, on every Mac where a whole-host lane holds a place
   (rule 19; a wide lane holds none off its own Mac). A remote place without a usable checkout
   keeps its arrival and temporarily releases that priority. A later checkout claim preserves a
   checkout for an earlier eligible place. One exception, **backfill**: a later one-slot
   `qk run` lane may take a slot a whole-host lane keeps when its p90 on that Mac, plus a margin of
   the larger of 60 s and a quarter of that p90, ends before every held slot is expected free, the
   latest of the holders' admissions plus their own lanes' p90 there. Work with no such history, and
   work beside a holder with none or one that has outrun its p90, gets none. A backfilled run's
   `ended` line says how long it held past its p90 (`overrunSeconds`), and `qk admissions log` counts
   those overruns. *Otherwise later work takes each slot as it frees, and the gate can wait until it
   times out. Backfill keeps short work moving meanwhile, as EASY backfilling does, at the cost of the
   overruns: 40 of 48 requests held back by a waiting gate then held a slot 5 minutes or less*
   (vocaro/queuekeeper#533).
7. An older one-slot request holds back a later whole-host or exclusive one. *Arrival order holds
   across kinds* (D2).
8. Exclusive work takes every slot and the model, one request at a time, and starts once the CPU
   reads quiet or after 300 s. *A timing is void beside other work or its trailing reading.* While it
   waits, it holds back every later request, with one exception, **passing**: a later one-slot request
   may start ahead of it while some work admitted before the exclusive request asked still runs and
   has held its slot for at least 10 minutes. The request must pass every request that holds it back:
   behind a whole-host or wide lane too, or a place held for another Mac's lane, it waits as before.
   Slots, the CPU limit, memory, the settle time and the model bound it as always, and a time that
   can't be read lets nothing pass. *One old run of unknown length otherwise idles the rest of the Mac.
   The work from before the exclusive request only runs out, so passing ends and the exclusive request
   still starts* (D10, vocaro/queuekeeper#579).
9. Only a timed part is exclusive; a gate suite never is, and a self-voiding check doesn't belong in
   a shared gate. *An exclusive gate would hold a whole Mac for the length of a suite.*
10. One model or GPU run per Mac, with one slot. *The hardware runs one; holding the host would
    stall builds for nothing.*
11. A request keeps its arrival and place while offered to other Macs; a place whose work another Mac
    started, or not renewed for 180 s, holds nothing back. *Otherwise a request offered elsewhere loses its turn here.*
12. Nothing is preempted, and a wait ends at 5,400 s with nothing run. *Stopping admitted work loses
    it; the cost is that later work can void a run (#28).*
13. An owner that has ended, or can't be confirmed running, holds nothing. *Otherwise one stranded
    entry would hold back everyone's work.*

**Across the Macs.**

14. Queuekeeper chooses the Mac: of those with room, this Mac included, the one with the most
    headroom (its `busyLimit` less its busy share); the farm's order between equals, this Mac after
    the listed ones; whichever admits first when none has room. *Each Mac's limit says how much it
    is to be loaded, so load spreads* (D5).
15. Every lane is offered unless it says `here` with a reason; a reason that is a property of a Mac
    is a label instead. *A difference between Macs is a defect to fix.*
16. A Mac has room by its own admission's rules, one test for every Mac. *An offer where admission
    would hold it costs a checkout and a wait.*
17. Exclusive work sent to another Mac is offered to start at once, and joins that Mac's queue only
    after 900 s of declined offers. *A queued exclusive request idles the Mac.*
18. An unreachable Mac is passed over; a misconfigured one runs nothing and stops for the owner.
    *A different Xcode gives results that can't be compared.*
19. A waiting whole-host lane takes a place in the queue of every Mac that can run it, runs on the
    first to admit it and gives up the others. A lane is one on a Mac by `wholeHost`, or by a width
    that reaches every slot of that Mac. A lane that needs an unlocked screen holds a place
    only where the screen reads unlocked. *Otherwise gates queue for one Mac while another sits
    idle* (D6).
20. A lane that needs an unlocked screen goes only to a Mac whose screen reads unlocked, holding no
    slot while it waits; a locked screen holds back only that work, and an entry behind a batch
    waiting for one goes first when its lanes need none. A gate that gives back its admission
    unstarted or detects a lock while waiting removes its place but keeps its arrival within the attempt.
    Once unlocked it reenters the admission line at that original arrival, allowing eligible work
    to proceed while it is locked and without preempting work already admitted. *A run on a locked screen can't be measured.*
21. One foreground holder per Mac, only on Macs whose settings take foreground work. A request waits
    for its turn in the foreground queue without occupying heavy capacity or reserving heavy queue
    places on other Macs. When eligible, it joins host admission with its original arrival and claims
    its screen once admitted. A race releases the heavy capacity before the request waits again.
    *The screen is the owner's until the owner says otherwise; the two resources must not keep each
    other idle.*
22. Devices and pool simulators have one holder each, under a reservation; the owner's phone needs
    the owner's word first.
23. A Mac takes only the kinds of work its `mac-settings.json` allows, and a lane runs only on a Mac
    with every label it needs. When no Mac takes a lane, it stops for whoever sets what Macs take.
    *Preferences and licenses are facts about a Mac, not rules naming one* (D7).

**In a merge queue.**

24. One worker per repository takes everything waiting, oldest first, as one batch with one gate.
25. A failed batch tries failed tests alone, then one suspect entry, then a bisect. *A bisect costs
    about a gate per halving.* When both halves pass, a search gates subsets for the fewest entries
    that fail together and sends each back naming the others, and an entry that fails alone after
    the bisect landed its partner names that partner. *An agent told its partner can rebase onto it;
    one blamed alone cannot tell why it failed.*
26. A bisect's halves gate at once on two different Macs, and entries arriving during a gate are
    gated on its tip on any Mac but the one that admitted it. *The next gate is under way before this
    one lands.*
27. A docs-only entry never rides a code gate. It passes an older entry only when they share no
    path, and it passes a running gate only when its changed paths let that result carry over.
28. The worker runs preflight lanes, the docs check and quick checks without admission; one that
    runs past a minute runs again admitted. A quick check is a light lane of one command with a
    `timeout` of 60 s or less that `queue.quick` lists, or the project's own `docs` lane meeting
    the same test; a gate lane never is one. *Checks that take seconds should not wait behind gates
    for slots. The cost is up to a minute of unmeasured CPU beside a whole-host gate, one check at
    a time per worker; whole-host gates' `cpuBusy` or no-verdict reruns rising while quick checks
    overlap them would prove it wrong* ([#255](https://github.com/vocaro/queuekeeper/issues/255)).
29. A run with no verdict blames nobody and reruns once the Mac settles. Three in a row send
    back the batch. Runs voided by a locked screen, or by a verified fault of the other Mac, have a
    separate limit of five.
30. `--front` and `--no-gate` are for emergencies, with the reason recorded.

Rules 27, 28 and 30 are the only exceptions to rule 2, and none gives a class of work priority in
admission. Backfill (rule 6) and passing (rule 8) let one-slot work use slots that a waiting request
can't use yet; the waiting request keeps its place.

### Choices behind the rules

The rules above cite these by their labels.

- **D1, the order of goals.** With limits above bounded waits, a Mac kept over its limit by work
  that never asks delays everything but its first job, and a request there can time out with
  nothing run.
- **D2, a gate does not pass one-slot work queued ahead of it.** Arrival order holds (rule 7). Only
  a small share of gate waiting is behind older one-slot work, too little to give up goal 3 for.
- **D3, hand-run lanes keep their guaranteed slots while a gate waits.** Reserving slots for gates
  would make them a priority class and starve hand-run work on Macs over their limits. While slots
  keep gates out, the Mac is nearly always at its CPU limit: the holders are using it, and the
  shortage is Macs for gates (D6).
- **D4, a Mac's CPU limit bounds every admission but the first** (rules 3 and 16). This makes the
  limit mean what it says, and it is safe only with D5, or an over-limit Mac would push all work to
  this one.
- **D5, load is balanced by headroom against each Mac's own limit** (rule 14), so one Mac's
  guaranteed slots don't fill with one-slot work while every gate goes to another. A 15-second
  reading can send several placements to one quiet Mac, and leaving a warm checkout costs a colder
  build.
- **D6, a waiting gate takes a place in each Mac's queue** (rule 19). Most gate waiting is one
  gate behind another, and places drain every Mac toward a waiting gate with no new priority; the
  effect reads as each Mac's whole-host share in `qk admissions usage`. A Mac runs one gate at a
  time: two on one Mac overload it and leave most gates with no verdict.
- **D8, a lane declares its width** (the owner's decision of 2026-12-09, vocaro/queuekeeper#494).
  Whole-host lanes held a Mac that a gate used 28% of, and one-slot work waited about 52 hours in
  all behind them over eight days (#494). Measured-headroom admission was rejected: a gate's load dips
  between phases, work admitted on a dip stays when the gate ramps back up, and an overloaded gate
  ends with no verdict and reruns. So the lane says how many slots it uses and admission counts them.
  The width is clamped by each Mac's own `slotsMax`, so it is whole-host on a smaller Mac. A wide lane
  counts against all slots: it takes the guaranteed ones first, then slots beyond them when it is
  wider than they are, and no slot beyond them is closed to one-slot work while it runs (the owner's
  decision of 2026-12-12, which counts a width against `slotsMax`; before it a width of `slots` or more
  was whole-host, so on a Mac of 3 guaranteed and 7 in all only width 2 left room). Its queue record and guard entry say `wholeHost` as well as
  `width`, so that a toolkit older than widths treats it as a whole-host lane, the safe reading; the
  capacity reading lists it under `wide`, not `wholeHost`, so that placement counts its slots and not
  the Mac. A project configuration that says `width` fails to load in an older toolkit. A lane takes
  no place on a Mac where it is only wide: placement offers it there when its slots are free. Where
  its width reaches every slot it is a whole-host lane, and takes its place as one
  (vocaro/queuekeeper#690).
- **D9, a declared width is checked against use, and only reported** (the owner's decision of
  2026-12-09, vocaro/queuekeeper#494). `lane_width.Meter` wraps a run's command in `qk run` and samples its
  process tree once a second through `proc_pid_rusage` (CPU time and physical footprint of each process
  below the run's own). A sample's CPU time includes what each of those processes, and the run itself
  (`RUSAGE_CHILDREN`), has waited for, so that a process that starts and ends between two samples counts
  in the later one; samples of running processes alone read a gate's p95 at about half its average
  (vocaro/queuekeeper#638). The average is the run's `RUSAGE_CHILDREN` over its wall time. A record without
  `peakMethod` 2 was sampled the old way: it stays in the history and suggests nothing. A run that ends within the
  history's stale mark, runs shorter than 30 s, and a run with other work using 15 points or more of the
  Mac (the Mac's mean busy share, read every 5 s, less the lane's own share) are kept with the reason
  and not counted. The newest 10 counted runs, 5 at the fewest, give the suggestion: the highest of
  their 95th-percentile peaks, and at least the average reported with it (bursts can put a mean above a
  p95), rounded up, or the memory share where memory is larger. Nothing here may
  change a lane, admission or width: an owner reads the line and edits `queuekeeper.json`.
- **D10, one-slot work may pass queued exclusive work while an old holder runs** (the owner's
  decision of 2026-12-26, [#579](https://github.com/vocaro/queuekeeper/issues/579); the rule is in rule 8).
  - **The problem.** On 2026-12-13 an exclusive request needed all seven slots of the workstation
    while one untimed job held one. For over an hour later one-slot requests were refused beside 3 to
    6 idle slots, with the CPU 40 to 59% busy, for exclusive work that then ran for 13.7 seconds. In
    one Mac's log of December 13 to 23, 318 of 5,159 one-slot requests waited behind a queued exclusive
    request, for an estimated 70 of 465 hours of one-slot waiting (median 8.8 minutes, p90 31,
    maximum 71); five episodes made up 73% of it.
  - **Why only a holder from before the exclusive request.** Those holders are a fixed set that only
    shrinks: nothing admitted later joins it, neither work that passed nor any other. When the last one
    ends, nothing new passes, what passed drains, and the exclusive request starts. That holds as long
    as admitted work finishes, which strict order assumes too. If any long-running holder counted, work
    that passed would in time let more work pass, without end.
  - **Why 10 minutes.** The threshold tells a holder that has already run long from work that may be
    about to end: while every holder is younger, the Mac is left to drain as before. That is how the
    rule reads, not a reason the proposal gave: it gave none for the value, and the replays tried no
    other threshold, so nothing here says that 10 minutes is the best one.
  - **The cost accepted.** The exclusive request can start later by as much as the longest run that
    passed, which only that run's time limit bounds: 2 hours by default, more if it asks for more. Work
    that passed and never ended would hold it for good, where strict order would not have admitted that
    work ahead of it. In a replay of the log above, passing saved 36 of 414 hours of one-slot waiting
    and delayed 5 of 124 exclusive requests by more than 30 seconds (median 7.7 minutes, maximum 23).
    Take the 36 hours as a high estimate: the replay held CPU use at 40%, so it rarely refused work that
    passed, and arrivals did not react.
  - **Why it still waits behind a whole-host lane.** The proposal's replay had no waiting gate, so the
    owner had that case measured first. In a replay of the workstation's three days to December 27 (85
    gates, 38 exclusive requests, 15 settings) there was no sign that gates start later: gate waiting
    changed by a median of -0.59 hours, of about 32, which is no more than the replay's own noise, and
    one gate started more than 5 minutes later, by 8.8, in one setting. That replay kept passing work
    behind a whole-host lane queued ahead. Without that rule one gate started later in 2 of the 15
    settings, by 8.8 and 6.6 minutes; the difference is small, but the rule keeps a gate's place
    whole. The limits: three busy days on one Mac, a model and not the admission code, no backfill,
    memory limit, lane widths or second Mac's queue in it, and arrivals that do not react.
  - **What was not chosen.** Backfill by estimate (rule 6) does nothing when a holder's end is unknown,
    as in the reported case, and saved 3.6 of the 414 hours. Passing only for the first 10 minutes, then
    draining, saved 11.6 and delayed 7 exclusive requests. An allowance, a count of runs or of
    slot-minutes, does not bound how long the work that passes runs.
  - **What it leaves.** Its condition held for 7% of the one-slot waiting behind exclusive requests in
    those three days (11.2 of 171.3 hours). In the rest, the exclusive request itself waited behind older
    one-slot requests queued ahead of it, or for work admitted after it asked, and still holds later
    work back.
  - **Where it applies.** Admission alone decides it. Placement still counts no room on a Mac with
    queued exclusive work (`queuedExclusive`), so a lane goes first to another Mac with room, and
    can pass only once no Mac has any and it asks that Mac's own admission. `passedExclusive` in
    [the admission log](#the-admission-log) records each pass, to measure the policy by.
- **D7, no Mac is special.** Setup is the one exception: it writes 70% for its own Mac, and an
  added Mac defaults to 90%. This Mac is a placement candidate like any other, with one test of
  room, either half of a queue's pair on any Mac, the foreground only where a Mac's settings allow
  it, and kinds plus labels in each Mac's `mac-settings.json`. These settings apply across
  projects. A lane that needs inputs available only in the current checkout declares `here`
  with a reason. Physical-device reservations have their own constraint. One Mac's record
  holds them, the sending Mac's unless its `farm.json` names another keeper (`deviceRecord`, the
  owner's decision of 2026-11-27), and an explicit remote device dispatch carries the reservation. `qk devices
  declare` records the expected ways to reach a device and how to report its absence. `qk devices
  status` reports those readings. A run on a declared device starts only on a Mac that reaches it
  by a declared way.

The November 19 follow-up ([#232](https://github.com/vocaro/queuekeeper/issues/232)) measured 8%
whole-host occupancy on the workstation and 15% on worker, against 40% and 11% on November 15.
Mean concurrent admissions were 1.7 and 1.4, against 1.4 and 2.2. One-slot admissions had 95th
percentile waits of 120 s and 5 s on November 19, and 1,571 s and 621 s on November 18. Use both
days when weighing D4 through D6. Workloads and gate configurations also changed over this period.
For D2 and D3, older records combine ordinary work queued ahead with requests short of free slots.
`qk admissions log --wait-breakdown` distinguishes the two on new records and shows the CPU readings
when guaranteed slots kept a whole-host request out.

On Friday, November 20, whole-host occupancy was 17% on the workstation and 25% on worker.
Mean concurrent admissions were 0.7 and 0.8, and admitted one-slot waits reached 179 s and 206 s
at the 95th percentile. From 20:28 to midnight Pacific, the detailed records charged 9m25s of
the workstation's whole-host wait time to one-slot work queued ahead, 7m58s to busy guaranteed
slots with CPU below the limit, and 5m10s to busy guaranteed slots at or above the CPU limit.
Use this interval as an additional reading for D2 and D3. It covers detailed refusals for
two project gates. Detailed blocker records began around 20:27 on both Macs and cover
about 24% and 22% of Friday requests with recorded refusals.

On Monday, November 30, from 09:00 to 17:00 Pacific, both journals covered the same working day
after worker returned. `qk admissions usage` counted the following admissions and held time.

| Mac | Admissions | Time at 0 / 1 / 2 / 3 jobs | Mean jobs | Whole-host occupancy |
| --- | ---: | --- | ---: | ---: |
| Workstation | 341 | 52.8% / 40.3% / 6.4% / 0.5% | 0.55 | 6.6% |
| Worker | 85 | 63.5% / 32.0% / 4.5% / 0.01% | 0.41 | 26.6% |

The wait report had detailed blockers for all 24 whole-host and 77 one-slot requests with
refusals. On the workstation, whole-host requests waited an estimated 4m57s for guaranteed
slots with CPU below its limit and 2m41s with CPU at or above it. On worker, the same
blockers accounted for 1m54s and 2m21s, with another 5s behind older one-slot work. The
admitted one-slot p50, p95 and maximum were 0s, 4s and 1m48s on the workstation and 0s, 15s
and 18m06s on worker. Another 40 and 13 one-slot requests timed out, respectively. One-slot
requests spent most of their estimated wait behind a whole-host holder, 44m45s on the workstation
and 35m26s on worker.

Use the November 30 window when weighing D2 through D6. One project was its only whole-host
gate label. The November 15 baseline covers 24 hours and six gate labels. A comparison of
the same gate cohort remains open.
[November 30 measurements in #232](https://github.com/vocaro/queuekeeper/issues/232#issuecomment-7327220862)

The next three matched working days, December 1–3, use the same 09:00 to 17:00 Pacific
window. The one-slot percentiles below cover requests that took a slot. The timeout column
counts withdrawals with a timeout, and the blocker estimates use refused attempts.

| Date | Mac | Mean jobs | Whole-host occupancy | Admitted one-slot requests | One-slot wait p95 | One-slot timeouts |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Dec 1 | Workstation | 0.39 | 8.4% | 37 | 15m19s | 58 |
| Dec 1 | Worker | 0.71 | 16.4% | 80 | 5s | 67 |
| Dec 2 | Workstation | 0.08 | 4.0% | 12 | 12s | 0 |
| Dec 2 | Worker | 0.34 | 9.1% | 59 | 7m14s | 0 |
| Dec 3 | Workstation | 0.60 | 8.1% | 157 | 5m31s | 11 |
| Dec 3 | Worker | 0.32 | 4.5% | 31 | 0s | 8 |

On December 1, the largest estimate for one-slot wait on each Mac came from refusals at
its CPU limit, about 1h41m on the workstation and 13m34s on worker. On December 2 the
worker's largest estimate was also from CPU refusals (33m07s). On December 3 the
workstation's largest was behind a whole-host holder (about 1h08m). One worker
whole-host request on December 2 waited 7m15s, of which an estimated 7m10s was behind older
one-slot work. All 266 requests with recorded refusals across these six host windows had
detailed blocker counts.

Two projects were the only whole-host gate labels from the original six in these
windows. The workstation's two retained journal generations start on November 20, after
the November 15 baseline. The surviving worker baseline uses the older wait categories
and leaves withdrawal scope unrecorded. The new windows show how the cost varied by Mac
and day under the current rules. Isolating the effect of the November 17 change would need
a matching workload and more detailed baseline records.

On Monday, December 7, a full Pacific day with ordinary gate traffic on both Macs, the same
readings as the November 15 baseline came from `qk admissions usage` and
`qk admissions log --wait-breakdown`, which joins a wait's slices of about 30 s into one request
([#232](https://github.com/vocaro/queuekeeper/issues/232)).

| Reading | Workstation, Nov 15 | Workstation, Dec 7 | Worker, Nov 15 | Worker, Dec 7 |
| --- | ---: | ---: | ---: | ---: |
| Admissions | 451 | 759 | 553 | 101 |
| Mean jobs at once | 1.4 | 1.4 | 2.2 | 0.4 |
| Time at three or more jobs | not kept | 20% | 48% | 3% |
| Held by a whole-host lane | 40% | 11% | 11% | 15% |

Five of the six gate labels waited on the workstation, 6h19m in all against 14h34m on
November 15; the sixth did not run that day. Joined into whole requests, 19 gates were admitted
after a median 13m12s and a 95th percentile of 33m42s, and 8 more did not take a slot there. The
report's unjoined admitted percentiles, 12 s and 31 s, were only each request's last slice.

| What the gates waited for | Nov 15 | Dec 7 | Dec 7 share |
| --- | ---: | ---: | ---: |
| Whole-host work holding the Mac | 5h39m (39%) | 41m | 11% |
| Whole-host work queued ahead | 4h08m (28%) | 2h53m | 46% |
| Guaranteed slots busy, nothing queued ahead | 3h21m (23%) | 1h05m | 17% |
| One-slot work queued ahead | 1h10m (8%) | 1h07m | 18% |
| Exclusive work | 15m (2%) | 33m | 9% |

The slot waits split by the CPU reading as 25m at or over the limit and 39m below it, against
4h22m and 19 to 53 min on November 15. The issue's overlap script, run on the same day, gave 32m
and 41m and charged 2h10m to a whole-host holder instead of 41m: the CPU split agrees between the
two methods and the split between a holder and a queue ahead does not. Worker's gates waited 2
minutes in all, because a gate offered there waits on the workstation.

For one-slot work (`qk run`, `qk admit` and the lanes of a gate), 737 requests were admitted on the
workstation with a median wait of 0 s, a 95th percentile of 11m47s and a maximum of 45m03s, and 91
on worker with 0 s, 2m06s and 26m09s. 15% of the workstation's one-slot wait time, 3h35m, was
behind the CPU limit that D4 sets; 58 requests that waited a minute or more waited mostly for it,
a median 2m40s and at most 10m45s. Whole-host holders (8h45m) and exclusive work queued ahead
(7h54m, in 24 requests) cost more.

What this changes: D6 holds, as most gate waiting is still behind another gate (46% queued
ahead and 11% holding, from 67%), the whole-host share on the workstation fell from 40% to 11%,
and worker's rose from 11% to 15%. D2 holds with a larger share, 18% of gate waiting behind older
one-slot work against 8%. D3's claim that the Mac is nearly always at its CPU limit while slots
keep gates out is not supported: 61% of that time by one estimate and 56% by the other had the CPU
below its limit, so slots, not the CPU, kept the gate out, though the whole slot-waiting share is
17%. D4's cost is the 2m40s median and 10m45s worst of the CPU-limit waits above, the worst about the
ten minutes a session saw on November 17. D5's aim of an even load was not met on
this day: worker held 0.4 jobs at once to the workstation's 1.4, but the work that stayed on the
workstation was the lanes that stay (255 admissions) and `qk admit --here` (383) and, of the 108 offered
to worker, most were declined because a gate held it or was queued ahead of the lane. This is one day, with
a different mix of gates from November 15's, and it cannot show what any rule alone changed.

### Weighing a change

A proposal to change a rule says which goal it serves, which it costs, what bounds the cost, and
which reading would prove it wrong. Three readings exist: `qk admissions usage`, for each Mac's
capacity, limits and share of time at each count of admitted jobs; each Mac's
[admission log](#the-admission-log), for every wait for admission with its reason and the load it
saw; and `qk admissions waits` over each Mac's [wait history](#the-wait-history), for the waits
that take no admission, such as for an unlocked screen.

## Device, simulator and foreground internals

How the platform plugins keep their reservations and guards. The
[user guide](user_guide.md#apps-devices-and-simulators) covers using them. Code lives in
`plugins/mobile/src/queuekeeper_mobile/` (the device record, bounded runs, the device pass, reach),
`plugins/apple/src/queuekeeper_apple/` (simulators, VoiceOver state, device notifications, kept builds)
and `plugins/mac-desktop/src/queuekeeper_mac_desktop/` (the foreground, crash alerts, Notification
Center, opened apps, capture approvals).

### The device record

`queuekeeper_mobile/devices.py` is the record's only writer. It finds the record from the account's home
directory, not `HOME` or `TMPDIR`, so a session with a private environment joins the same record.
`QUEUEKEEPER_DEVICE_RECORD` names an isolated record, for tests only. Committed documentation keeps no
device identifiers or live session details.

The Apple simulator pool and the Android emulator pool share their reservation steps from this module
(vocaro/queuekeeper#246): `reserve_candidates` and `reserve_numbered` take the next free or new member
when another session wins a race; `reset_candidates` resets each reserved member by its platform's
steps and `create_numbered` makes a new one, abandoning a member or name whose reset or creation fails or is
stopped, so that a pool never hands back a member it left half reset; and `release_confirmed` releases a
member only after its platform confirms a fresh stop of the unchanged reservation, keeping it for recovery
otherwise. A kind's warmed template follows the same shape: `await_template` waits, a poll at a time, while
another session holds the template to warm it or copy from it, and `prepare_template` finds the template
ready or makes, warms and records it under the template's reservation, abandoning that reservation when a
step fails or is stopped. The platform steps stay in each plugin: the simulator's boot, VoiceOver and voices,
and the emulator's AVD creation and first boot.

- **A coordination record, not a mutex.** Each change takes an exclusive lock, reads the record fresh,
  refuses unless the entry is at the caller's revision (and, for an update or release, still the
  caller's), and replaces the file whole without touching other entries. The lock covers one change,
  never a reservation. Scripts use `devices.Record()` and its `reserve`, `update`, `release` and
  `recover`; a plugin or client uses the [reservation operations](#reservation-operations) as well.
- **An entry records** the device and owner, its revision, its state (reserved, testing or released),
  whether a run is active and the process whose end ends it (`hostProcessIdentifier` and start time),
  the purpose and expected release, original settings and what to preserve, launched apps, and at
  handoff the outcome, restoration and release time. A released entry's apps move to `previousLease`.
  The mobile record marks physical devices with `physicalDevice: true` when their entries are written,
  so the standalone farm census can classify them without loading a platform plugin. Older Apple
  entries are also recognized by their hardware UDIDs. An existing Android entry gains the marker
  the next time the mobile record changes it with the Android platform loaded.
- **Beside the entries** it keeps `mac-foreground`, the owner's notification setup, the `queues` that
  `take` waits in (so joining a line never changes the holder's revision; a place whose `take` process
  is gone drops out), `declarations`, and `deviceUse`. Reach readings go in `device-reach.json` beside it,
  never in it.
- **No approval, and a declared use that is shown.** The record schedules devices and `mac-foreground` first
  come first served, and refuses `--approved-*`. `devices.require_window` stops work under a reservation whose
  recorded approval has ended. The owner's `qk devices declare KEY --use standing|ask` is kept apart, in
  `deviceUse`, as `{KEY: {"use", "declaredBy", "declaredAt"}}`, never inside a declaration: `reach.problems`
  refuses a declaration that holds a key it does not know, so an older toolkit on another Mac that read a
  `use` there would take the device as undeclared and lose its reach. It ignores `deviceUse`. `reach.use_of`
  reads it; `take`, `devices pass`, `devices run` and `status` show it, and nothing checks it (`reach.use_notice`
  words the reminder). `doctor` notes a physical device without one through `plugins.DOCTOR_NOTES`, which
  adds to the report's `notes` and never to its warnings or errors.
- **Legacy records.** The helper refuses a record in `/private/tmp`, where entries can be lost. `qk devices import PATH… --by SESSION` merges one once, by its SHA-256:
  a held version wins over a released one, the later activity between equals, the loser is kept in
  `importedVersions`, and two holds of one device leave it uncertain.
- `python3 -m queuekeeper_mobile.devices` finds its module only in a process `qk` started, which is why
  recovery messages print the full `bin/qk --project` form.

#### Reservation operations

`queuekeeper_mac_desktop.reservations.Record` is the record every client changes. Code outside that
module uses only its public names, and `test_queuekeeper_imports` fails on a private one.

A revision is an entry's own, 0 for no entry. An operation that names one raises `Stale`, a
`Refused`, when the entry has moved on, and writes nothing. `Refused` also covers a record that
cannot be read and every ownership or state refusal; a lock that stays held for the record's
`timeout` (30 s) raises `TimeoutError`; a file the system will not let it read or write raises
`OSError`.

| Operation | Revision | What it does |
| --- | --- | --- |
| `load()`, `entry(key)` | none | Read without the lock: every write replaces the file whole. |
| `reserve`, `update`, `record_window`, `release`, `recover`, `claim_recovery`, `recovery_failed` | required | The named changes, each with its own checks: `update` and `release` require the caller to own the entry, `record_window` to hold the foreground, and `recovery_failed` to hold the entry's recovery claim. |
| `modify(key, revision, change)` | required | Any other change of one entry. `change(entry, record)` returns the entry to write or raises; it checks ownership with `require_owner(key, entry, owner)`. |
| `locked()` | none | Holds the lock while the caller reads with `load()` and acts, writing nothing. It is not reentrant. |
| `transaction()` | each changed entry advances its own | Yields `(record, write)`, read under the lock, for bookkeeping that spans entries or is kept beside them. Only `write()` writes, and it refuses a changed or removed entry whose revision did not advance. |
| `join`, `leave`, `waiting(record, key)` | none | The line for an entry, which changes no entry's revision. |

`condition(entry)`, `identity(entry)` and `running(entry)` read an entry, and `held_by(entry, owner)`
says whether a session holds it. A subclass for entries of its own kinds overrides `check_device`,
`check_placement`, `holds_physical` (whether an entry is a physical device's, which makes `recover` check the
Mac its run went to, before the lock), `cannot_restore` (why a pending notification restore cannot be put back
here, which makes `release` and `recover` refuse), `cannot_operate` (why nothing here can operate an entry's
physical device, which makes `reserve` refuse; vocaro/queuekeeper#664) and `classify` (the entry each change writes).

Whether an entry *is* a physical device and whether this project can *operate* it are different questions.
A project that leaves out a platform's plugin has no platform that knows that platform's devices, so
`platforms.physical()` is false for them (vocaro/queuekeeper#658). Anything that guards the device asks
`devices.holds_physical(entry)`, which also reads the record's `physicalDevice` mark and asks the adapters
switched off. What needs the platform's own code asks `platforms.physical()` or `devices.inoperable(key, entry)`.

The lock and the replacement are the host program's `offload_host.record_lock(path=None,
timeout=None, busy=None)` and `replace_record(record, path=None)`, which `Record` calls with its own
path and timeout. The standalone simulator reaper (`queuekeeper_apple/simulators/reap_host.py`) uses
them with `device_record_whole()`: it takes `record_lock()`, reads the record, compares each entry's
`revision` with the one it judged, advances it in each entry it changes, logs, and only then calls
`replace_record(record)`. These raise `ReapProblem` for an unreadable record or a lock held for
`REAP_LOCK_SECONDS` (5 s), and check no ownership: the reaper's own checks do.
`tests/mac_desktop/test_reservations.py` runs one set of contract cases against both. They differ
where their callers do: the host program reads a missing record without `about` and `imports`, and
does not refuse a path that a restart empties.

`tests/mac_desktop/test_reservations.py` also holds the record's own behavior and command line, and
`tests/mobile/test_device_record.py` what it and its bounded runs do for any mobile platform's devices, over
the platform in `test_support/fake_platform.py`. Neither imports the Apple or Android plugin, whose tests keep
what is their own: [test ownership](#who-owns-a-test-or-a-helper) refuses the import, and
`test_portable_device_tests` refuses it in a program one of them starts.

### Bounded runs and device identities

`devices.BoundedRun` (and `qk devices run`, `qk remote --device` and the device pass, which use it) marks
the entry's run active with its own PID, records the command's process, and records the outcome once the
command and its observed descendants have ended. An end it cannot confirm leaves the run active and the
entry uncertain. It updates only its own entry; a change the holder makes mid-run, such as extending its
window, does not stop the run's end being recorded, since it rereads the entry while the same owner holds
it with this run active.

**Automatic recovery** (`queuekeeper_mobile/upkeep.py`, vocaro/queuekeeper#230). A run killed outright
records no end. A physical device's orphan is recovered without a session asking once its end is proven:
`hostProcessIdentifier` no longer runs, or runs with a start other than `hostProcessStart` (or, with no
start recorded, one after `run.startedAt`). Recovery stops each of `run.processes` (the command's PIDs,
which `BoundedRun.own` records) still running with its recorded start, by its process group, runs the
platform's restore when `restore: pending`, and clears `activeRun`, appending to `runRecoveries`; the
reservation stays held. An entry without `run.processes` but with a live owned process, a run with
`run.host`, an uncertain entry, or a failed stop records `runRecoveryFailed` with the step and the
`devices recover` command, and is not tried again for the same run. A failed restore leaves `restore:
pending` and does not stop the recovery. The same module puts back notifications left pending 15 minutes
(`QUEUEKEEPER_DEVICE_RESTORE_GRACE`) past a held entry's expected release, recording `silence: put back`
and `putBack`, and tells the owner by a banner (`queuekeeper_mac_desktop/owner_notice.py`); a failure is
retried after ten minutes.

**Where upkeep runs.** There is no timer of its own. `plugins.HOST_COMMAND` calls `upkeep.spawn` before
every command that reaches the hosts: it reads the record, and only when something is due, at most once a
minute, starts `python -m queuekeeper_mobile.upkeep` apart from itself. The queue's signed launcher runs
such a command every two minutes, which is what bounds how late an overdue restore runs on a Mac with a
launcher. `devices status`, `doctor`, a waiting `take`, `BoundedRun`, `devices release` and the device
pass call it inline for the entries they touch, so the next pass never meets an orphan its run left. An
flock beside the record (`device-upkeep.lock`) lets one upkeep act at a time. Tests switch the spawn and
the banner off (`QUEUEKEEPER_DEVICE_UPKEEP`, `QUEUEKEEPER_OWNER_NOTICE`).

The bound's 105 seconds cover supervision's grace, SIGTERM, settling and SIGKILL waits. An empty test
run is unmeasured because `xcodebuild` has reported `** TEST EXECUTE SUCCEEDED **` after `Executed 0
tests`.

**Which hex strings name a device.** A hardware UDID is 8-and-16 hex digits, or 40. A simulator UUID and
longer runs, such as a SHA-256, name none. Nor do 40 digits that the current directory's Git knows as an
object (`git cat-file -e`), or that follow a signing setting (`…IDENTITY=`, `--identity`, or `-s` and
`--sign` in a `codesign` command). A device's name or CoreDevice identifier is not recognized, so devices
must be named by UDID.

### Devices across Macs

- **Deferral.** `qk devices defer MAC` records `physicalDevicesRecordedOn`. Only `--replace` changes the
  Mac and `--end` ends it; a record that already defers elsewhere, or holds a device, stops a `qk remote`
  run as an owner's configuration problem.
- **The keeper.** `farm.json`'s `deviceRecord` holds the keeper's hardware UUID and farm name, which
  `qk farm rename` keeps current; without it this Mac keeps the record. `remote.device_keeping` gives a
  dispatch the keeper's name to defer to, and no setup when the dispatch goes to the keeper. Records
  name the keeper by its farm name, so give a keeper the same farm name on every Mac that sends work.
  `farm.changing` writes back every key beside `macs`, but a toolkit from before the key drops it. The setup runs in the toolkit the sending Mac sent. Only the
  record's own refusal (status 2) is reported as configuration; a toolkit lacking the module is a version
  difference.
- **Another Mac never reads this Mac's record**, which would give code there a way in. A run carries
  its lease in `QUEUEKEEPER_DEVICE_LEASE`: `{"record": MAC, "devices": {KEY: UDID}, "until": END}`.
- **The dispatch** marks each entry's run active with the `qk remote` process, records the connection's
  `ssh` as the entry's process, and records outcome, host, work and results directory in `run`. Its end,
  however it comes, stops the run there, so a vanished dispatcher leaves an orphan here. The time left
  and cleanup allowance are reported before sending and when the work starts, with an advisory warning
  when cleanup plus `--time-limit` or the lane's `timeout` exceed them.
- **Recovery after a remote run** checks that host for a process whose command line names the UDID, or
  is left over in a checkout or the temporary directory since the run started. `offload_host.py`,
  `xcodebuild` and `devicectl` all name it; a process that reaches the device without naming it is not
  seen.
- **`--git-commit`** verifies the full hash as a commit in that local repository before sending; only an
  exact, separate positional argument is exempt from the device checks.
- **A pinned checkout's path** holds its commit's 40 digits, which an older device's UDID looks like, so the
  device checks leave that commit out of the path of one that is on this Mac at that commit, as Queuekeeper's own
  copy is (`devices.without_pins`). The digits anywhere else are still judged.

### Notification watch

`device_notifications.py` (Apple) and its Android counterpart implement silencing and the watch.

- **Why shortcuts.** Nothing on the Mac sets or reads a device's Focus: `devicectl device settings` has
  no Focus, and the notification-settings profile needs a supervised device. `devicectl device process
  launch --payload-url shortcuts://run-shortcut?name=NAME com.apple.shortcuts` runs a shortcut by name,
  so that is what Queuekeeper does. The marker in iCloud Drive's Shortcuts folder
  (`~/Library/Mobile Documents/iCloud~is~workflow~my~workflows/Documents/silenced.txt`) is the only
  confirmation; Restore overwrites it with `off` because iOS asks to confirm every Delete. On a Mac,
  `shortcuts run` of either shortcut changes the owner's shared Do Not Disturb before failing at Go to
  Home Screen, and another Mac with no iCloud Drive cannot restore, so never run them there except the
  Test shortcut.
- **Bookkeeping.** Every silencing records `restore: pending` before its shortcut runs, so a run that
  dies afterward still restores; then `silence: requested` with `confirmed: false`, or `failed` with
  `devicectl`'s answer. Shortcuts is recorded among launched apps. `Record.release` from a script refuses
  while a restore is pending; the CLI restores first.
- **The watch.** `idevicesyslog` relays SpringBoard's lines over USB and the network into a temporary
  directory only this account can read. A network relay needs lockdown's
  `com.apple.mobile.wireless_lockdown` `EnableWifiConnections` on the device; a device never listed over the network needs it off.
  CoreDevice's own Wi-Fi tunnel is of no use to libimobiledevice.
- **What counts as watched.** A relay must have reached the device before the command started (its
  `[connected:UDID]` or a log line; each running relay gets up to 3 seconds), relayed its log, and still
  been relaying when the command ended. Relays start with `-x`, which ends them when the device goes. A
  relay that lost the device or joined late read only part of the run; with no complete relay the run is
  recorded as not watched, naming the relay and why. A banner a partial relay did see still makes the run
  unmeasured.
- **What is kept.** `notificationWatch` keeps only the banner count, the device clock at the first one,
  and the `transport` (`usb`, `network` or `usb+network`); the lines are deleted. A rerun's first run is
  kept as `rerunOf` with `measured: false`.
- **Remote runs** are watched from the sending Mac for the whole dispatch, admission wait included, since
  this Mac holds the reservation and already reaches the device, and `offload_host.py` imports none of
  it.
- **Reading SpringBoard.** A shown banner logs `Destination BulletinDestinationBanner presentable did
  appear as banner`; a Focus-silenced one logs `Banner for notification … was dropped. suppressed: 1 …
  do not disturb: 1`. Both follow `Posting notification ID to destination
  SBNotificationBannerDestination`, which alone proves nothing. The recorded lines are in
  `tests/apple/fixtures/DeviceLog`.
- **Verifying on a new device.** Post the test from an app in the background (iOS shows the frontmost
  app's own notifications through a Focus), for example a Reminders reminder made on the Mac; confirm
  `device_notifications.presentations` finds the banner with Do Not Disturb off and nothing with it on;
  add the lines to the fixture if they differ; and confirm Restore leaves a Focus the owner had already
  set.
- **CoreDeviceService check.** `core_device.py` runs `devicectl --timeout 30 device info details`,
  waiting 15 seconds beyond that for `devicectl` itself, so a stuck service fails a shortcut in about 30
  seconds rather than the launch's 120.

### Device reach

`queuekeeper_mobile/reach.py` reads each Mac with `xcrun devicectl list devices --json-output`, another
Mac over SSH in its login shell. Reach is `connectionProperties.transportType`: `wired` for a cable,
`localNetwork` for the network; simulators (`sameMachine`) are left out. `tunnelState` is not reach. A
device's way changes by itself over hours, which is why the owner declares intent rather than
Queuekeeper inferring it from one reading.

Each reading by `qk devices status`, `qk doctor` or `qk queue health` updates `device-reach.json`: when a
Mac last reached each device by a declared way, and since when none has. A Mac that could not be read
changes nothing, and a record with no declarations is not read. `reach.SETTLE`, 300 seconds, is far
longer than any listing (3 seconds at most) or a Wi-Fi rejoin after sleep, and shorter than the 600
seconds after which `qk queue health` calls a gate's wait slow, so a missing device is named before the
wait is. The clock starts at the first reading that misses the device, never at the last one that saw it.

**Placement** (`reach.place` and `reach.placement`, through `plugins.DEVICES.placement`). `qk run` calls it
for a lane with devices before any offer, unless another Mac sent the run or it is nested in an admission.
`qk remote run|admit --device` calls it to choose or check the Mac it sends to. A Mac qualifies when it
reaches every declared device of the run by a declared way. Ranking adds each device's way index in its
declaration, then follows reading order: this Mac first, then the farm's order. Reservations stay in
this Mac's record, so `qk run` runs here whenever this Mac qualifies, even if another Mac ranks higher,
and reports the fallback. Otherwise it names the `qk remote run --device` command. An earlier way that
was seen and has been missing for less than `SETTLE` makes the run wait, so one drop never causes a
fallback (`POLL` is 15 s; the wait is at most `SETTLE + POLL`). An unreachable `error` device returns
`MISCONFIGURED`, which a queue holds for; an `offline` one returns `BUSY`. `reach.cable_findings` gives
`doctor` its warning for an expected cable missing for `SETTLE`, and `reach.offline_gates` its warning
for a lane a landing runs (`config.landing_lanes`) that needs a device declared `offline`, through the
mobile plugin's `doctor.offline_gates` hook.

### Device pass timing

A device lane's admission estimate is the larger of `deviceRunMinutes` and the median of its five latest
whole passing runs for the same device plan, each of which must report every device passed. Filtered,
failed or unmeasured runs and older records without a verdict do not count. Without either it uses the
lane's timeout; a run with arguments or `--expect` keeps the shortest bound. Devices come from the
command's `--device` options or the lane's `devices`. Admission keeps the lane's place in the queue while
it waits for its latest start.

### Simulator pool internals

Code: `queuekeeper_apple/simulators/pool.py` and `template.py`.

- **Taking.** A member is reserved under its name, observed still shut down under the reservation, then
  reset, booted to `bootstatus -b` under a limit and handed over by UDID. A booted member, or one whose
  entry is held, is another session's. A new member reserves its name before `simctl create`, takes the
  lowest free number, and reuses the label the pool gives its kind; its first boot finishes before
  shutdown, since an early shutdown leaves crash reports. CoreSimulator can store a device before
  `simctl create` prints its UDID, so recovery goes only by exact name, and two devices of one name stop
  for inspection.
- **The reset** reserves the kind's settled template, erases the member, replaces its data folder with a
  `clonefile(2)` of the template's (instant on APFS, everything preserved), and releases the template.
  The member keeps its `device.plist`, so its UDID and the simulator tool's approval; `simctl clone`
  would give a new UDID. A copy keeps the template's absolute paths, so the pool repoints every link
  naming another device at the member's own data and logs and removes the copied LaunchServices store
  (`var/db/lsd/*.csstore`); otherwise members shared the template's app-group containers. A copy that
  still names another device is refused: a reset falls back to an erase, a clone is erased. Entries
  record `resetFrom`, `clonedFrom` or `erasedBecause`, and `keptState` for a kept take.
  For a successful reset on take or on `release --reclaim`, `resetFrom` records `freeBefore` just
  before the erase, `freeAfter` after checking the copy, and `freed` (after minus before), in bytes
  on the member's volume. An unreadable measurement and any difference that depends on it are null.
  Concurrent writes and other removals count in the difference (vocaro/queuekeeper#387).
  When `simctl boot` rejects a reset member with POSIX invalid argument (22), the log reports the
  member and template runtime settings from their `device.plist` files and the template's recorded
  warm-up build. The normal retry can use another member. A `bootstatus -b` failure is reported
  separately.
- **Warming a template** (`POOL LABEL template (RUNTIME)`, which the member pattern never matches): create
  and boot it, read the guest's runtime build, switch VoiceOver's sound cues off, mute it until the
  volume reads 0 twenty times running, switch VoiceOver on until the speech extension logs `Processing
  markup for voice locale`, switch it off and confirm, then list the system's voices with
  `_native/simulator-voices.swift` through `simctl spawn`, reboot and list them again. A second use that
  answers makes it settled. The voices are why: a freshly erased simulator's first voice request builds
  a database in memory, which took 285 to 344 seconds per `xcodebuild` clone at rest and over 1,900 under
  load, leaving gates without a verdict.
- **Limits.** A take warms within 300 seconds for the boot, 180 for VoiceOver and 300 per voice use; `qk
  apple simulator-pool template` uses 600 and 900.
- **A failed warm-up** (the boot, VoiceOver silent, sound cues not off, or voices unsettled: `warm_failure`)
  takes the template out of use: `template_current` refuses it, so it is neither cloned nor copied
  (owner's decision on #203, 2026-11-27). The record entry's `warmFailures` counts failures in a row on the
  same installed builds and is carried across reservations; a pass clears it. A take warms each template
  at most once (`Pool._warmed`), and after `REMAKE_LIMIT` (3) failures takes and creations stop remaking
  it until `REMAKE_PAUSE` (24 hours) after the last; `qk apple simulator-pool template` is not bounded.
  `out_of_use` words the count for `list`, `check` and `qk disk`.
- **Currency.** A template is current while simctl lists the same installed builds of its runtime as when
  it was warmed and its record holds its voices. Otherwise, or if it never finished warming, or its
  VoiceOver could not be confirmed off, the next take replaces it. The pool also reads
  `VoiceOverTouchEnabled` from the shut-down template's `com.apple.Accessibility.plist` after warming and
  before each copy, since a template saved with VoiceOver on made members whose Settings rows XCUITest
  read as empty.
- **A template another session holds** past a 60-second wait, or one that is booted, is never touched;
  the member is erased or created plainly. The template is never handed to a tool.
- **App accessibility** is `ApplicationAccessibilityEnabled` in `com.apple.Accessibility`, undocumented,
  written with `simctl spawn … defaults write` after each boot of a member whose lane asks and read back
  as `1`, again for `APP_ACCESSIBILITY_LIMIT` seconds while it does not hold, then unmeasured: why it read
  unset on a busy Mac is not known (vocaro/queuekeeper#542). It is not in the template, which serves every lane of a kind; a kept member whose lane does not
  ask has it deleted. With it, `qk apple simulator-tests` passes
  `TEST_RUNNER_ACCESSIBILITY_SNAPSHOT_SYSTEM_VIEWS=1` so golden reads fail loudly in a process with no
  system views. `xcodebuild`'s parallel clones were not checked to carry it.
- **Spotlight's role** (`spotlight.py`, with `host_processes.py` for the kernel's reads). Both boots,
  `pool.boot` and `matrix.Run.boot`, start a `spotlight.Lift` before `simctl boot`; a template's warm-up does
  not. The launch begins 5 to 12 seconds after `bootstatus -b` ends on an idle Mac, so the watch is a thread
  that outlasts the boot and ends with the lease. It looks every 0.25 s at the children of the member's own
  `launchd_sim`, without starting a command, and sets role 3 where it reads 6, first on `xpcproxy_sim` and
  again after its exec into Spotlight. It stops once Spotlight has kept a normal role for 2 seconds, because
  the simulator itself puts a launched Spotlight in role 6 after 3 to 8. A process
  spawned with no process type has its parent's; where neither has one, as under ssh, the kernel answers
  ENOTSUP to `PRIO_DARWIN_ROLE` (vocaro/queuekeeper#543).
- **Hold log.** Each take, extend, release and reap of a member taken by `qk apple simulator-pool take` appends
  a line to `~/Library/Application Support/queuekeeper/simulator-holds.jsonl`, beside
  `simulator-reaps.jsonl` (`HEAVY_SLOT_DIR` moves both), rolling at 4 MiB, so the hour's hold can be
  sized from measurement.
- **Pruning.** `PRUNE_AFTER` (an hour) is a grace between takes, not an idle limit: every take resets
  from the template, so a kept member is no warmer than a new clone. A prune reserves the member at the
  revision found eligible, rechecks it is shut down and unchanged, deletes by UDID, highest number first,
  and records `pruned` and the release. `KIND_PRUNE_AFTER` (7 days) guards a kind's last member and its
  template; `prunable` and `template_prunable` hold the conditions.
  A deletion that fails is kept on the device's entry as `deletionFailed` (when, how many in a row, simctl's
  error, whether permission was refused), which each later reservation of the same device carries over and a
  deletion, a reset or an erase clears. `deletion_retry` says when a take may try again; a prune that names no
  kind always tries (vocaro/queuekeeper#669). A reservation that ended without handing the member out, because its
  erase or deletion failed, records the release before it as `notHandedOut`, and `last_release` counts that one:
  otherwise takes more often than hourly would keep a member they cannot use from ever being pruned.
- **File provider domains.** `simctl delete` and `simctl erase` move the device's `data` folder to a temporary
  one, and macOS answers EPERM to renaming any folder above a file provider domain's root, even in place. The
  root itself can be removed where it is with `/bin/rm -rf` (Python's `shutil.rmtree` times out opening the
  domain's dataless `.Trash`), and both commands then work. `clear_domains` does this
  just before a prune's deletion and a take's erase, on a member reserved and seen shut down. A refused
  deletion leaves `isDeleted` set in `device.plist`. The device can still be deleted, but an erase leaves the mark
  and `simctl boot` answers "Unable to boot deleted device", so a take passes over a marked member
  (`marked_deleted`) without reserving it, and `prunable` never lets it keep its kind: the lowest-numbered member
  that is not marked does. `broken` gives `qk doctor` those with no failure on record. `clear_domains` cannot free a device whose app called
  `NSFileProviderManager.remove`: that moves the root, dataless, into
  `Library/Application Support/FileProvider/Purgatory`, where it blocks the same way and `rm` fails too
  (measured on macOS 27.3.1 with iOS 27.2 simulators, vocaro/queuekeeper#669).
- **Stale explicit modules.** `qk run` puts the Apple package's `_shims` first on each Apple lane's PATH,
  here and on another Mac, so `xcodebuild` and `swift` called by name go through a wrapper that removes
  the module cache named in the error (`SwiftExplicitPrecompiledModules`, `ModuleCache.noindex` or
  SwiftPM's `ModuleCache`) inside the checkout, reruns once, and records it in
  `results/stale-modules.log`. Both this and `qk apple simulator-tests`' own recovery are tested only with
  stand-ins so far.
- **A replaced Metal Toolchain mount.** The same wrapper watches for `unable to spawn process '…' (No
  such file or directory)` naming a tool under cryptexd's mounts (`stale_toolchain`). It removes each
  `Intermediates.noindex/XCBuildData` inside the checkout whose files name the mount's folder, the part
  with the random suffix, reruns once and records it in `results/stale-toolchain.log`. When no plan inside
  the checkout names it, or the rerun fails the same way, it writes the reason to
  `results/toolchain-fault.txt`; the plugin's `plugins.HOST_FAULTS` reader returns it, and `cli.host_faulted`
  turns the lane's failure, a failed `compileFirst` build included, into unmeasured with that reason. It is
  tested only with stand-ins (vocaro/queuekeeper#281).
- **A missing Metal Toolchain.** The same wrapper watches for `error: cannot execute tool '…' due to missing Metal
  Toolchain` at the start of a line (`missing_toolchain`). It does not rerun the build. It writes the reason to
  `results/missing-toolchain-fault.txt`, which a second `plugins.HOST_FAULTS` reader returns with the kind
  `HOST_MISSING_TOOL`. In a run that started a test the line is a test's own output and does not count, since one
  command builds before it tests. Only builds through the wrapper are covered, so not a script's own `xcrun metal`.
  The words are from a real failure, but the handling is tested only with stand-ins (vocaro/queuekeeper#682).
- **Host faults in a lane group.** `cli.perform` asks `host_faulted` for each lane of a group, whose results folder is
  its own, and the group's receipt records the fault when every unmeasured lane has one (`cli.group_faulted`).

### Foreground internals

- **Readiness: the lease from the core, the screen from Mac desktop.** The Mac desktop plugin's `readiness.py` reads
  everything about a Mac's screen: the console's and this account's names, the front app, the accessibility, System
  Events and screen-capture grants, the desktop's own settings (XCTest's automation mode, the VoiceOver welcome and
  the Dictation offer), the system alerts and where each sits among the windows, the crash-report setting and the
  direct screen-capture approvals. It alone decides what is wrong, what the owner has to change and how an alert is
  described. It is one standard-library file that Python 3.9 runs, like the Apple plugin's
  `runtime_host.py`. This Mac imports it (`foreground.problems`). For another Mac, `qk remote foreground` asks
  `offload_host.py` for the `mac-foreground` entry and the runs waiting for it, then `remote.ask` with `program` sends
  `readiness.py` to the same Mac, saying whether a run holds its foreground, so both halves are the sending Mac's
  revision and the other Mac needs no toolkit. The return check of `qk farm restart` runs it as a process there. The toolkit names the file
  (`providers.readiness_program`), never a project's plugins or configuration, so a project that loads no plugin is
  judged the same. An installation without the Mac desktop plugin has no rules and no `qk remote foreground`, and
  the return check refuses. A Mac desktop plugin
  with a core from before this file uses that core's `offload_host.foreground_problems`. A newer core has no such
  function, so upgrade installed core and plugin wheels together. `tests/architecture/test_desktop_readiness.py`
  keeps the desktop settings out of the core and the probe on the standard library.
- **Creator-owned Finder windows** (`finder_windows.py`, `finder_accessibility.py`). The foreground
  guard provides a private Unix socket to child drivers through `QUEUEKEEPER_FINDER_ENDPOINT`.
  `devices finder-window FOLDER` asks that service to create a window; it never adopts a window
  supplied by numeric ID. The service's single thread subscribes to Finder's creation events before
  making a window on a private temporary folder, correlates one observed creation by that folder's
  random name, subscribes to destruction, and sets the requested target before returning an opaque
  token. Titles and folder paths are not written into the lease or cleanup log.
  Destruction permanently retires the window reference and its descendants. Cleanup drains events,
  checks the same lease and Finder PID/start while holding the device-record lock, presses the retained
  window's close button, and waits for its destruction notification. A lost event source or process,
  failed callback, changed lease, or ambiguous creation closes nothing further; saved tokens are
  evidence only, never recovery locators. `QUEUEKEEPER_FINDER_WINDOWS=off` disables the service in
  tests, which use fake observers. The admitted live checks are `tools/probes/finder-window-probe.py` and
  `tools/probes/finder-window-smoke.py`; run each with `qk remote admit --foreground -- python3 SCRIPT`.
  An attempted close whose destruction cannot be verified marks the lease uncertain and keeps it held.
  Destruction alone can also mean a hidden AX element: a read-only Finder query confirms that the
  creation's numeric ID is absent before reporting a verified close. An ID still present is left alone.
  Finder is resolved only among the current user's processes, including after fast user switching.
  A bounded walk of window chrome refuses tab bars before configuration or closing, without reading
  tab titles or folder contents. Full-screen windows are refused because their tab chrome can live
  outside that tree. Cleanup never presses a tab group's red close button.
  The retained window must also still be in Finder's application children: inactive tabs retain
  window references without exposing the selected tab's tab bar, and are left alone.
  `tools/probes/finder-window-tabs.py` checks that behavior through an owned tab group on an empty Finder
  baseline, using the same foreground-admitted command as the other live checks.
- **The lease.** On another Mac the foreground is that Mac's own `mac-foreground` entry. `foreground.slot`
  reserves it as `queuekeeper PID on MAC`, records its process as the active run and sets
  `QUEUEKEEPER_DEVICE_OWNER` so drivers' checks pass. The check confirms the run by its start time,
  reading it from the kernel when a sandboxed driver cannot run `ps`. A Mac takes foreground work by its
  own settings (`reservations.takes_foreground`), never by name. The run takes the foreground, then
  admission, then clears crash alerts and Notification Center windows, then starts.
- **Waiting.** A canceled waiter checks its stop signal before each 10-second poll and ends without
  changing the holder. `foreground.GRACE`, 180 seconds, covers a late holder already ending: its command
  has 120 seconds (`processes.FOREGROUND_KILL_AFTER`) between SIGTERM and SIGKILL, and VoiceOver
  restoration settles after that.
- **VoiceOver state** (`queuekeeper_apple.voiceover.state`). `read(owner)` uses AppKit's
  `NSWorkspace.isVoiceOverEnabled`, accepting only an exact boolean. That getter follows
  `voiceOverOnOffKey`, which a VoiceOver quit through AppleScript leaves at 1, so an on also needs this
  user's VoiceOver process within a stretched 5 seconds. `set_enabled` sends Command-F5 through System
  Events only when the state differs, and before an ON key waits up to 20 seconds for a quitting
  VoiceOver to finish. Every bound stretches with the one-minute load per core, up to
  `state.STRETCH_LIMIT` (24) times; CPU 95% or more busy permits the full stretch even at modest load. Command delivery and verification
  resample the load while waiting and retain the largest bound they have granted. Each command records its
  elapsed time, bound and reading in `voiceover-stages.jsonl` beside the device record; successful command
  timings can increase a future bound, up to the same ceiling. A timeout reports the reading that decided
  its bound.
- **`preserved(owner, target=None, settle=False)`** captures the state under the checked lease and
  restores it on every exit. A failed transition inside it raises `TransitionFailed`, restores under the
  same lease, and watches for `state.SETTLE` (5 seconds, stretched) so a late key is seen and undone, up
  to `state.RESTORE_ATTEMPTS` (3) times. Verified, the error carries `restored` and the lease releases;
  otherwise the entry stays uncertain. Queuekeeper's guard around a child driver uses `settle=True`. A
  quiet test passes `target=False`; a speech driver enters its own scope and calls
  `set_enabled(True, owner)` inside.
- **Recovering a session's restoration.** The entry records `voiceOverOriginal` with its lease. Over a
  lease left uncertain only by a session's unverified restoration, with the same owner and lease, a live
  host process and nothing written since, `state.recover_restoration(owner)` restores it once and records
  `voiceOverRestoration`; otherwise it raises and the entry stays uncertain.
- **Stops.** Drivers run inside `voiceover.guard.stop_signals`, which raises `Stopped` where the session
  is, so VoiceOver is restored before the probe and observer's slower end. `guard.check_banner` exits
  `guard.BANNER_STOP` (123) when VoiceOver names the Automation Running banner, and `guard.run_again`
  reruns up to `guard.BANNER_ATTEMPTS` times, with `before_again` setting the stopped attempt aside.
- **Capture approvals** (`capture_approvals.py`). macOS keys each direct-capture approval by the app's
  path in `~/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist`, regardless of
  signature, with a hint date that begins 30 days after the prompt. Past that date macOS may ask again. On
  macOS 27.2 (26B123) a runner's first capture after its date recorded no new prompt, and macOS moved the
  date on by 90 days ([#225](https://github.com/vocaro/queuekeeper/issues/225)), so a lapsed record is
  reported and refuses nothing. What happens once a 90-day date passes has not been seen. On an unmanaged
  Mac, a manually installed profile cannot disable this recurring alert. Apple makes the
  [screen-capture alert restriction](https://github.com/apple/device-management/blob/release/mdm/profiles/com.apple.applicationaccess.yaml)
  available through [device management](https://developer.apple.com/documentation/macos-release-notes/macos-15_1-release-notes).
  The [ScreenCapture privacy policy](https://developer.apple.com/documentation/devicemanagement/privacypreferencespolicycontrol/services-data.dictionary)
  controls access to the display and cannot grant it. Apple limits the
  [persistent content capture entitlement](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.developer.persistent-content-capture)
  to VNC apps with Apple's approval. The
  [ScreenCaptureKit picker](https://developer.apple.com/documentation/ScreenCaptureKit) lets the user
  select the source interactively. The owner chose attended renewal for direct capture on the unmanaged Mac.
  `stable_runner_path(PROJECT, BUNDLE)`, `stage` (a `ditto` copy, refused while one runs from it) and
  `rebind` (the xctestrun's paths) launch runners from one path per Mac.
  `qk remote foreground --capture-runner PATH` checks the exact runner's record before a caller builds.
  The check only reads the plist.
  Keep `CAPTURE_RUNNERS`, the project directory and the bundle name stable across rebuilds and checkout
  slots. The stable-path test pins the directory layout, and the signing test checks that staging
  preserves the copied bundle's signature. If a change moves the launch path, tell the owner to
  expect and review the next prompt at that path.
- **Crash alerts** (`crash_alerts.py`). The run keeps `com.apple.CrashReporter DialogType` in
  `~/Library/Application Support/queuekeeper/crash-dialog.json`, sets it to `none`, and puts back the
  exact value (deleting the key if it was unset); the next Queuekeeper command on that Mac restores one a
  dead run left. On macOS 27.2 the setting does not actually stop the alert, so clearing does the work.
  Each look first reads `CGWindowListCopyWindowInfo`, which needs no permission, and asks System Events
  only when an alert process has an on-screen window, the list cannot be read, or 30 seconds (`RECHECK`)
  have passed; looks are 2 seconds (`WATCH`) apart, and one gives up after 60. Ten failed or repeated
  presses end a look. The receipt's `crashAlerts` records the setting, the looks, and each cleared
  alert's process, start, `stoodSeconds` and `duringRun`.
- **Notification Center** (`notification_center.py`). A window counts when it is at layer 23, visible,
  and owned by the process running `NotificationCenter.app`'s binary. Closing uses System Events'
  `Name:Close` action on an element of subrole `AXNotificationCenterBanner` or
  `AXNotificationCenterAlert`, found again by subrole and frame, after rechecking `AXIsProcessTrusted`;
  then the window list is read every 0.5 seconds for up to 5, up to three rounds. The scripts walk UI
  elements (`entire contents` lists no banner) and name variables with a trailing `_`, since `kind` is a
  System Events property. To test, run a Shortcuts shortcut that shows a notification there (`osascript`
  notifications are never shown), hold the banner with a synthetic mouse-moved event and always move it
  away, and read `~/Library/DoNotDisturb/DB/Assertions.json` before touching Focus, which is shared with
  the account's other devices.
- **Opened apps** (`opened_apps.py`). The regular apps running (`NSWorkspace.runningApplications`) are
  read once the run holds the foreground, and again after its command and guards end, only while the
  lease is still the run's. Quitting waits up to `opened_apps.QUIT_WAIT` (30 seconds) and never forces.
  `tests/host_isolation.py` sets `QUEUEKEEPER_QUIT_OPENED_APPS=off` for every test run, so the suite never
  quits a real app.

### Kept app builds internals

`queuekeeper_apple/app_builds.py`. After a gated push, `keep_app` (an `plugins.AFTER_LANDING` hook)
spawns `qk apple app keep --after-landing`. Each build runs through `qk admit --here` on this Mac. The store's
`source/` is a detached worktree locked with the reason "qk app's source checkout for kept app builds"
(so `qk disk` keeps it); `app.links`
links checkouts the build names by relative path. `kept/PLATFORM/SHORT/` holds the newest two
builds with `kept.json` (commit, bundle identifier, build time). A keep holds `lock` while it builds, and
`qk apple app run` waits on it rather than building alongside. `prepare_steps` accepts one argument list or a
list of them, as `settings.app` and the schema's `oneOf` for `app.prepare` do; a test checks that the schema and the parser agree.

`app_stores.py` judges a store under a name no project has. The proof is in its docstring: a name found anywhere keeps
the store, and so does anything that could not be read. Its removal runs as `python3 -m queuekeeper_apple.app_stores`, which
proves it all again under the store's `lock` and takes `source/` last, since that worktree is what shows whose the store is.

### Rules the Unity plugin keeps

- **Match an editor by its absolute project path.** A fragment such as `mpm/lab` also matches the main
  checkout's editor from a worktree, which once closed another session's editor and reopened it on the
  wrong project.
- **Judge the lock by who holds it open.** A closed editor leaves `Temp/UnityLockfile`; it is removed
  only when `lsof` shows no holder, and kept when `lsof` cannot answer or the path has a symbolic link.
- **Use the editor the project pins.** A newer one reimports `Library/` and rewrites
  `ProjectVersion.txt`; `qk doctor` warns when a Mac lacks the pinned version.
- **End a silent run.** A batch run whose log has not grown for ten minutes is ended with its import
  workers, since a stuck run keeps the lock.
- **Check the batch entitlement in the executing session.** The selected editor's licensing client
  can exit successfully with no licenses. Look for the current user's batch grant before launch.
  Keep the client's output private. Hub sign-in alone cannot establish this grant.
- **Stop an orphaned licensing helper** before starting an editor, since a helper left unanswering makes
  the next editor wait 60 seconds and fail.
- **Never pass `-nographics`.** Without a graphics device Unity loads no compute shaders.
- **Rerun one test by an anchored filter, and trust no empty run.** `-testFilter` is a regular
  expression over a test's full name, so `qk unity test --filter` escapes the name and anchors it.
  A filtered run whose results do not hold that test exits 3, never 0, so a filter that matched
  nothing is never a passing rerun.

## Visibility features

The visibility features (watch, notify, the dashboard) are optional and isolated from the queue.
The [user guide](user_guide.md#watch-the-queue) covers using them.

### How features stay separate

- **A feature is a distribution of its own** under `plugins/visibility-NAME/`. It is not a module
  of the core: `queuekeeper.visibility` holds only the switch that finds and loads features.
- **A feature reads the core through [views](#views-the-one-way-a-ui-reads-the-core)**. To act on an
  event as it is written, it adds a hook to `plugins.AFTER_EVENT`.
- **A feature never imports another feature**, and the core imports none of them. Architecture tests
  enforce both. What several features need is a library of its own, which each names in `REQUIRES` and in the
  workspace's `requires`: `queuekeeper_sections` holds what the web dashboard, the Claude pane and the Codex pane
  all show. A library has `"library": "visibility"` in the workspace, no switch and no command, and is held to the
  views as a feature is.
- **A feature that is off is not imported by `qk`** and adds no command or hook. One that fails to
  load is reported and left out.

### Writing a feature

Watch, `qk watch`, is the smallest of the three, one module in a package:

```text
plugins/visibility-watch/
  pyproject.toml
  src/queuekeeper_watch/__init__.py
```

**1. The package.** The first line of its docstring says what the feature does: `qk features status`
prints it, reading the source without importing it. `register()` adds the feature's commands and hooks
to the core's registries, as a plugin's does:

```python
from queuekeeper import plugins, views

HELP = "show the queue's state in the terminal, drawn again as it changes"


def register():
    plugins.COMMANDS["watch"] = (HELP, main)
```

A command is called as `main(argv, project)`: the words after `qk watch`, and the folder that
`--project` named, or None. A feature may register in three places, and the views rule allows it no
other core registry:

| Registry | What the feature adds |
|---|---|
| `plugins.COMMANDS` | `NAME: (help, main)`, a `qk` command that exists only while the feature is on |
| `plugins.AFTER_EVENT` | `hook(directory, event)`, called after the queue writes a journal event, by the process that wrote it. It must return at once. What it raises is dropped |
| `plugins.HOST_COMMAND` | `hook()`, called before a command that reaches the hosts (`run`, `admit`, `remote`, `land`, `queue`, `disk`). It must return at once. An `Exception` it raises is said on standard error and the command goes on, so it cannot refuse the command; `SystemExit` and `KeyboardInterrupt` still end it |

Watch registers only a command. The dashboard also adds an `AFTER_EVENT` hook, which lists each
repository whose queue runs, and notify adds both hooks.

**2. The distribution.** `pyproject.toml` declares the feature's name and its module in the
`queuekeeper.visibility` entry point group. An installed Queuekeeper finds features by this alone:

```toml
[project]
name = "queuekeeper-visibility-watch"
version = "2.0.0"
requires-python = ">=3.14"
dependencies = ["queuekeeper==2.0.0"]

[project.entry-points."queuekeeper.visibility"]
watch = "queuekeeper_watch"
```

The version is the core's, and the dependency an exact pin on it: see
[Cutting a release](#cutting-a-release).

**3. The checkout's entry.** A checkout installs no distribution metadata, so its component in
`queuekeeper-workspace.json` says the same:

```json
"queuekeeper_watch": {
  "source": "plugins/visibility-watch/src",
  "tests": "tests/visibility",
  "requires": [],
  "visibility": "watch",
  "distribution": "queuekeeper-visibility-watch"
}
```

`visibility` is the entry point's name. `distribution` is there because the package's name does not
give the distribution's. `visibility.available()` reads the installed entry points, then adds each
checkout component that has a `visibility` name and can be imported; an installed entry point wins
over a checkout's of the same name. The launchers put each component's `source` on the import path.

**4. The switch.** Every feature is off until its owner turns it on:

```sh
qk features enable watch
qk features status
qk features disable watch
```

The choice belongs to the account on this Mac, not to a project: it is in `visibility.json` beside the
admission log, and `QUEUEKEEPER_VISIBILITY=off` turns every feature off for the commands that see it.
A feature can keep its own settings in the same file, under its name (`visibility.settings`,
`visibility.update`). A feature split from another sets `FOLLOWS = "OTHER"` in its package: until the owner turns it
on or off, it is as `OTHER` is, so that the split turns nothing off. `qk` reads that from the source, as it does the
docstring. While a feature is off, `qk` does not import it, its commands do not exist and
its hooks do not run. (`qk docs check` imports every feature, in a process of its own, to learn the
commands a document may name.) A name that is on in the file but not installed is ignored, and a file
that cannot be read turns nothing on.

`qk` loads the features that are on after the project's plugins. A command that loads those plugins
late, such as `run` or `land`, loads the features then too. `qk hook`, `qk agents`, `qk farm`,
`qk launcher-patch`, `qk run --status` and `qk doctor --isolation` load neither.

**Registration failures.** `visibility.load` imports and registers one feature at a time. If one
raises, `qk` says on standard error that it did not load and how to disable it, loads the rest and
runs the command; the command's exit status does not change. Nothing is undone: what a `register()`
added before it raised stays.

**5. Reading the queue.** Import `queuekeeper.views`, and no other module of the core's but those
[Views](#views-the-one-way-a-ui-reads-the-core) names. Watch takes the queue's folder and name from
`views.place(root)`, its state from `views.snapshot` and `views.queue`, and its last events from
`views.journal`. A judgment that no view gives is added to the core as a view or a field of one.

**6. Tests.** Put them in `tests/visibility/test_NAME.py`, which
[the name gives to the feature](#who-owns-a-test-or-a-helper). Nothing else lists the features for the
checks: `tests/architecture/test_visibility_features.py` compares each component's `visibility` name and
module with its entry point, and the [views rule](#views-the-one-way-a-ui-reads-the-core) and
`tests/core/test_release.py` take the components from the workspace. Tell users about the feature in
the user guide's [Watch the queue](user_guide.md#watch-the-queue).

The other two features show more of the same:

- **notify** has rules and channels. A rule is an entry in `rules.py`; a channel is a module in
  `queuekeeper_notify/channels/` with `ready(config)` and `send(notice, config)`.
  `qk notify test --scheduled` leaves `visibility-notify-test.json` in the queue directory; the next
  check sends it once, so an alert's whole unattended path can be proved without making the queue stuck.
- **dashboard** has panels. A panel is `panels/NAME.py`, with `TITLE`, `ORDER`,
  `data(repository, query)` and optionally `everywhere(repositories, query)` and `summary`, and
  `panels/NAME.js`, which draws what they return. A panel whose figures come from the core adds its words in a
  `present` step of its own, as Farm's and Trends' do, which the screenshot tool calls on its made-up figures too.
  The Now tab's is drawn from
  [sections another UI can draw too](#the-now-tabs-sections). A panel that fails shows its fault in its own
  tab while the others go on.

The dashboard's server (`queuekeeper_dashboard/server.py`) answers `GET` and `HEAD` alone, and any
other method with 405. It binds `127.0.0.1`, port 8750, unless `--bind` or `--port` says otherwise,
and answers only a request whose `Host` is `localhost`, `127.0.0.1`, `[::1]`, the address it bound or
the `--host` name, so that a page elsewhere cannot read the queue through its visitor's browser.
That check is no sign-in: `--bind` with another address lets whoever reaches it read the queue and
its logs. The opt-in HTTPS mode takes `--https CERT KEY`, `--password-file` and `--host` together and
requires the password for every request; it does not by itself change the address served (see
[Read the dashboard from a phone](user_guide.md#read-the-dashboard-from-a-phone)).

#### The dashboard's readings

`queuekeeper_sections/sources.py` alone owns the readings of the Macs, devices and doctor: their cache, its
locks and the threads that refresh it. A panel is given a source and may ask it three things: `fleet()` (the
last Macs' and devices' reading, all of one moment), `findings(repository)` and `unasked`. `sources.LIVE` is
the server's, so one reading serves every panel and every request: a Macs' reading serves for `FRESH` (10 s),
doctor's findings for `DOCTORED` (60 s), and a request never waits for a new one. A failed reading keeps the
last one, with why. `sources.Saved` holds what `views.kept` gave, for one answer of `qk dashboard now` or a
conversation pane; it starts no reading and shares nothing with `LIVE`. A panel's `data`, `everywhere` and
`summary` take the source, `LIVE` when none is given.

The Now tab's answer is `queuekeeper_sections/queue.py`'s, which the panes read too; the panel adds a line from each of
the page's panels, where a pane has the Macs' alone (`overview.macs_line`).

Queue and Farm never load each other. What both draw, the flow map, comes from `flow.py`, which takes the
queue view's `testing` and `pending` as given: `flow.part` for Farm's one repository, the Queue answer for its
own, `flow.combined` across repositories and `flow.model` for the picture.
`tests/architecture/test_dashboard_panels.py` refuses either panel reaching the other, and anything but
`sources` reaching into a source.

Admission names in the dashboard use the same `qk7318-description` format as queue entries, kept
in `dashboard-admission-ids.json` beside the dashboard's repository registry.

### Project plugins, features and the MCP server

Three kinds of optional component are under `plugins/`, and they are switched on differently:

| | Project plugin | Visibility feature | MCP server |
|---|---|---|---|
| Examples | Apple, Android, Unity | watch, notify, dashboard, claude-pane, codex-pane | `queuekeeper-mcp` |
| Switched on by | `plugins` in the project's `queuekeeper.json` | `qk features enable`, for one account on one Mac | Registering it with an MCP client |
| Loaded into | `qk`, for that project's commands | `qk`, for every project's commands of that account | A process of its own, which the client starts |
| Imports the core | Yes | Views, and the few exceptions above | No: it runs `qk` with `--json` |
| If it fails to load | The command does not start | It is left out and the command runs | The client reports it; `qk` is unaffected |

The `qk` commands that the MCP server runs load the features that are on, as any other does. The
Codex pane's MCP server, `qk codex-pane serve`, is the `codex-pane` feature's, not this one.

### Python decides, the page draws

The dashboard's logic lives in Python so that `qk`, the Claude pane, the MCP server and any later UI
can reuse it. A panel's script holds none. Put each piece where the most consumers reach it:

1. **A judgment about the queue, the farm or the lanes goes in the core**, in the module that owns
   its data, such as `lane_timing`, `farm`, `host_health`, `landing_estimate` or `merge_queue`.
   Examples are whether a run passed, failed or was flaky, whether a Mac is over its limit, when an
   entry may land, and a period's figures and their change. A `qk … --json` command or the snapshot
   carries it. The core imports no feature, so a judgment kept in the dashboard is lost to the CLI.
2. **How the dashboard says it goes in the dashboard's Python**: headings, words, order, tones and
   link targets, as data that another UI can draw, as `now.py` does for
   [the Now tab's sections](#the-now-tabs-sections).
3. **A panel's script only draws**: its elements, SVG geometry, times that tick on the reader's
   clock, and the page's own state, such as open toggles, scroll, focus and what is typed. It does
   not classify a status, choose the words for data, or sort, group, count or total it. It may
   show only the rows the reader asked for, by a filter or a search over text the answer gives,
   head them by day on the reader's clock, and name its own controls and say what the reader did,
   such as a fold's lines or a find's "3 of 12".

Test the logic in the Python suites. Every panel follows this rule: `trends`, `host_health`,
`health`, `resources`, `round_feed`, `log_index` and `landing_estimate` judge, and each panel's
`present` step, or the Queue panel's `tower`, says it. A change adds no logic to a script.

### Views: the one way a UI reads the core

`src/python/queuekeeper/views.py` is Queuekeeper's public read API. Each view answers one question a UI asks,
such as `views.devices()`, with the core's judgments as versioned JSON (`schemaVersion`). `qk view NAME --json`
prints exactly what the view returns, so the command and every UI give one answer by construction. The dashboard,
the Claude and Codex panes, notify and watch draw what a view says; none judges the core's data itself.

- **A UI in Queuekeeper's Python** (`queuekeeper_dashboard`, `queuekeeper_notify`, `queuekeeper_watch`,
  `queuekeeper_mcp`) imports `queuekeeper.views` and no other core module, except the version, its own
  `queuekeeper.visibility` settings, the plugin hooks it registers in (`plugins.COMMANDS`,
  `plugins.AFTER_EVENT`, `plugins.HOST_COMMAND`), `queuekeeper.restartable`, by which the dashboard's server
  restarts itself when its checkout moves, and `queuekeeper.installed`, which gives the lasting path of a UI's own files.
  Neither of the last two reads the queue. `test_a_ui_reads_the_core_through_its_views_alone` in
  `tests/architecture/test_queuekeeper_imports.py` refuses anything else, with no exceptions left. It takes the
  list from `queuekeeper-workspace.json`: each component with a `visibility`, `interface` or `library` role.
- **A UI in another process** reads `qk view NAME --json`, or another `qk ... --json` command, as the Claude pane
  and the MCP server do.
- **The dashboard** reads the Macs and devices ([`sources`](#the-dashboards-readings)) through `views.fleet`, which keeps what it read for every process
  (`readings.store_fleet`) and lets the last conditions stand when the Macs cannot be read again.
  A receiver with a VM registry adds `environmentInventory` to its admission survey. The statement of physical
  slot charges comes from the same journal snapshot as the profile and attempt facts; a durable reservation overlays
  an otherwise free slot. `environment_views` validates the receiver's public data, applies the placement rules,
  and supplies `environmentView` under the existing host in `views.macs`. The kept fleet carries those same facts
  in `environmentHosts`, with their original observation time. An unreachable parent retains a stale reading;
  a released attempt occupies no live capacity. Gates match the attempt's durable identity or its unique recorded
  repository, round and lane. Provider identity, source paths, login data and private receipt fields stay on the host.
- **The dashboard's own plumbing** reads through views too: `views.snapshot`, `views.journal` and
  `views.entry` for each repository's queue, `views.kept` for the readings `qk dashboard now` takes without asking a Mac, `views.place`
  for the repository a folder is in, `views.about` for the About page's commit, and `views.range_words` to say a
  usual time as `qk` does. The macs view gives each admission's short name (`slug`) and the queue view each
  unknown landing estimate's `brief`, judgments the dashboard once made itself.
- **Notify and watch** read nothing else. `views.place` finds the queue of the repository a folder is in (its main
  checkout from a linked worktree), `views.journal` gives the journal's events with a mark that changes with it, so
  that watch reads it again only once it has changed, and notify's look for a stuck queue reads `views.diagnosis`,
  doctor's findings or why it could not finish, `views.hold` before an owner-hold retry, and `views.doctor_errors`, what the plugins' checks that fail
  `qk doctor` find, read as `--check-only` reads them, after loading the project's plugins.

Which entries are being tested and in what order the rest wait is one of those judgments. `views.snapshot` and
`views.queue` both give `testing`, the ids of the waiting entries in the round, in any of its gates, or whose
own state is testing or passed, and `pending`, the ids of the others, in the order the worker takes them
(`views.testing_order`). An entry in a gate alone is being tested. A UI shows both as given: the dashboard's
Queue answer carries them as `testing` and `pending`, and its lists, counts, flow map and Home headline
follow them. Across repositories it interleaves their entries by when each was submitted, keeping each
repository's own order.

Two reads cover the queue's records that a snapshot leaves out. A UI never opens those files itself.

- **`views.entry(root, id)`** answers one entry however long ago it settled:
  `{schemaVersion, id, entry, problem}`. It looks first in the `state` the caller passes, a snapshot or queue
  view, then reads `entries/ID.json`. `entry` is null with a `problem` of `unsafeId` (not a letter or digit
  followed by at most 159 letters, digits or hyphens), `missing`, `notAFile` (a link, folder or pipe),
  `oversized` (over 1 MiB) or `unreadable` (it cannot be read, or is not that entry's JSON record).
- **`views.hold(root)`** answers the hold now: `{schemaVersion, held, error}`, which `qk view hold` prints.
  `held` is the hold's words, or null when there is none. With `error` set the hold could not be read, so
  `held` says nothing: notify keeps a pending owner-hold retry for its next look.

Each takes `directory`, the queue's folder, for a process given only that; otherwise `views.place` finds it.
`tests/architecture/test_core_file_reads.py` watches which module opens each of these records and the journal,
the round's account, the closure and the locks, and reads the UIs' sources for a path built to one.

A UI that needs a judgment no view gives gets a new view, or a new field in one, in the core, with its test in
`tests/core/test_views.py`. A field is added, never renamed or removed, without raising `views.SCHEMA`. A plugin that
contributes to a view, as a device provider does through `plugins.DEVICES.observations`, builds on the same core
judgment as its `qk` command: the Farm tab once took the iPad for disconnected because the Apple plugin read
`devicectl` a second way for it, while `qk devices status` judged reach from every Mac.

`qk queue activity` and `qk queue log-summary` print two of these judgments with no dashboard, from
`queue_views.py` in the core: the activity view, the feed `round_feed.feed` builds with each round's `cameBack`
and `landed` and each lane's `outcome` (`{schemaVersion, rounds, total, feed}`), which `qk view activity` and
the Activity tab read too, and a
log's `log_index.outcome`, failures, summary and reruns (`{schemaVersion, name, outcome, failures, ...}`), from the
same reading of the queue's logs as the logs view. That view (`qk view logs`, which the Logs tab reads) lists the
logs with each one's `outcome`, `failed` and `at` (`queue_logs.described`); with a name it reads a chunk of one
(`queue_logs.read`) with each line's `kinds` and, of the whole log, its `lines`, `tests`, `failures` with their
reruns, the lines where it is `failing` and whether it is still `writing`.
The JSON holds the core's judgments alone: the dashboard's pills, chips and links stay in its panels. The
text is plain words, built in `queue_views`, not the dashboard's. `qk queue trends [--days 7|30]`
prints `trends.period` beside `daily` and `totals`, passing gate seconds and their `durations`, and
local lane `baselines`: the trends view, with `asOf` and the period asked for. The view (`qk view trends`, which
the Trends tab reads, and `views.trends_everywhere` for every repository at once, `trends.combined`) gives every
span's period (`periods`), each lane run's `outcome` and Mac, the `macs`, each baseline's `points` with whether
it counts and `sinceStale`, and `landedChange` (`trends.judged`). Its versioned JSON keeps those core answers,
including missing history, without dashboard presentation fields. The chosen period includes today, using local midnights.

### The Now tab's sections

The Now tab's verdict, Needs attention and Queue sections are data, so that a second UI can draw
the same ones. `queuekeeper_sections/now.py` decides what they show, in which words and order, and
how pressing each piece is. A renderer draws them and decides nothing: the dashboard's is
`QK.section` in `static/app.js`, and the [Claude pane](../plugins/visibility-claude-pane/claude-pane/README.md)
draws them too, with a picture of the line of waiting entries. The Queues picture and the Farm tab's Flow map are not
sections; the page draws them, the Queues picture from the answer's `tower` (`queue.tower`) and the Flow map from the Farm answer's `flow` (`flow.model`).

The panel's answer holds them as `sections`, a list in the order the tab shows them, at
`/api/r/REPOSITORY/panel/queue` for one repository and `/api/all/panel/queue` for all. With
`?session=ID` the sections hold one agent session's entries alone: its entries, the gates that test
them, the Needs attention rows about them, and the rows about no entry, such as a hold. The verdict
stays the whole queue's. The rest of the answer is the panel's own and may change.

With no server running, `qk dashboard now --json` prints `{"sections": [...], "repositories": [...]}`
with the same sections for this project, `--repository NAME`'s or with `--all` every repository's,
and takes `--session ID`; `repositories` is `/api/repositories`'s list (`overview.listing`). It reads the
queue's snapshot and journal, and the Macs', devices' and doctor's readings as `queuekeeper.readings`
keeps them on disk, in admission's folder (`readings.json`), for every process. It reads none of those
itself: `readings.ask` starts `readings.refresh` in a process of its own when the Macs' are over
`FRESH` (60 s, under `health.STALE`) or a repository's doctor over `DOCTORED` (120 s) old, one at a time
under `readings.lock`, and the next call has them. The server's readings (`sources.Live`) keep
theirs there too (`store_fleet`, `store_doctor`). Before any is kept the Macs' and devices' signs are
`unknown`. It exits 2 when the queue cannot be read, or `--repository` names none the dashboard
shows.

Both conversation panes use `panes.pane` and `pane_sections` for a single snapshot, the notice
fold, the round summary and the waiting list. Claude calls `qk claude-pane read`; the Codex plugin
starts `qk codex-pane serve`, a local stdio server that advertises a thread entry point and serves
the HTML in `static/codex-pane.html`. The Codex pane asks the MCP Apps bridge for fresh readings
while visible. It shows the selected queue's verdict and its reason, with queue-wide gate progress
and entries scoped to the chat. The server uses the host's thread ID when present, then an explicit
chat link. Without either it returns the verdict, current round, and general queue notices. Both panes read locally without the web server.

For isolated work, `GateWatch` records the request and dispatch before delivery. The receiver survey
includes the same opaque dispatch, validated like an attempt ID. `views.gate_environment` matches
that dispatch and any known parent and attempt before consulting job identity for older readings.
A new dispatch cannot adopt a late observation by lane alone. Until the selected parent's journal has
an attempt, its admission queue says what the dispatch does there: it is `waiting` for admission, or
`checking` while admission reads the original VM's disk. For the first minute after it was sent it is
`sent` when that Mac's reading doesn't show it. After that its placement is `unknown`. The VM links
to a Farm guest. Neither pane reads a provider. A gate’s optional `environment` is a text and a link.
The pane flattens that text into facts only for a matching repository and session gate. The scoped
lists may also contain `finished` rows for up to three recent isolated entries.

`environment_views.receipt` projects the host receipt into the exact `gate.ended` event. The event
carries public identity, phase durations, outcome and recovery guidance. Entry detail uses the same
projection over `environmentAttempts` and `gateExecution`, deduplicated by dispatch. History never
looks up today’s profile to fill in an older result. Keep private provider data, event details and
paths out of these summaries. Isolated runs retain their physical timeline and separate phase times.
The native duration distribution excludes those samples.

Sections are plain JSON, with no markup, style names or addresses. **Draw every text as text, never
as markup**, since subjects and reasons are whatever was committed or logged. A key with nothing to
say is left out unless the tables say otherwise, and a reader ignores what it does not know.

| Piece | Form |
|---|---|
| Text | A string, or a list of strings and times said one after the other. A fact is a text; join a row's facts with " · " |
| Time | `{"at": SECONDS, "as": HOW}`, seconds since the epoch. `since` is the time since then and `ago` the same with "ago", both ticking; `roughly` is how long ago in its largest unit alone, 3m ago or 2h ago; `time` is an hour and minute in the reader's locale; `minute` is an hour and minute, and `clock` adds seconds, both with the date unless it is today. `""` when not known |
| Link | `{"to": KIND}` with `panel` (`panel`, `repository`, null for all), `entry` (`repository`, `entry`), `gate` (`repository`, `gate`, `round`), `log` (`repository`, `log`), `admission` (`repository`, `host`, `admission`: an admission's own page on the Farm tab) or `url` (`url`). Each renderer resolves it, as `QK.target` does |
| Tag | `{text, repository, link}`: the repository a row belongs to, where several are shown |
| Pill | `{text, tone}`: an entry's state, its tone `plain`, `active`, `good` or `danger` |
| Bar | A gate's is `{from, low, high, lateAt, text}`: it began at `from`, usually takes `low` to `high` seconds (its repository's median to its nearest-rank p90, the trend's `medianGateSeconds` and `p90GateSeconds`, the queue view's `usualGate` (`health.usual_range`), none with fewer than five passing runs) and is late past `lateAt`, `from` plus `high`. Its `text` is `Usually 5m–10m (` (each end rounded to the nearest minute, a tie down, and said once when both round alike, by `lane_timing.range_words`) and the clock time `lateAt` as a `time`, then `)`; a renderer adds ` · 1m over` from its own clock, rounded the same way, once it is a whole minute late. For a renderer short of room it also has `usual`, the range alone as briefly as it reads (`usually 18–20m`, by `now.short_range`), `due`, a text of when it should be done (`ends ~` and `lateAt` as a `time`), and, when there is one, `brief`, all the bar does not say: the gate's phase, or `Waiting for a Mac`; the Claude pane says how long the gate has run (`3m in`, from its own clock, rounded the same way) across from its title, and under the bar `brief` across from `due` or, once late, how far over it is. A forecast's is `{from, to, late}`, with no `from` when there is no share to fill |
| Level | A verdict's and a sign's are `ok`, `warning`, `danger`, `unknown` or `idle`; a verdict with no `label` has the overview's, `active`, `idle`, `warning` or `danger`. A Needs attention row's are `danger`, `warning` or `notice` |

| Section's `kind` | Its keys besides `id` |
|---|---|
| `verdict` | `level`, `label`, `summary` (what the queues are doing), `text` (the sentence), `signs` (each `id`, `level`, `title`, `text`, the fuller `detail`, `link` and, for a sign that is `ok` or `idle`, `quiet`: true, which the verdict already says, so a renderer may leave it out) and, when there is one, `forecast` (`heading`, `text`, `bar`). With no judgment of health it has `heading` and perhaps `level` and `text` instead of `label` |
| `needs` | `heading`, `summary` and `rows`, a `notice` such as a flaky test after the rest. A row has `id`, `level`, `title`, `text`, `links` (each `text`, `link`) and, when it has them, `repository`, `tag`, `time`, `reason`, `detail` (`heading`, `text`: the whole reason, to show when asked), `entry` and `session`. A row that is a `notice` has `quiet`: true, and the section then has `quiet` too, a line for those rows (`3 flaky tests, each tracked by an issue`, by `now.quiet`) that a renderer short of room may show in their place until asked, as the Claude pane does. The section is left out when nothing needs attention |
| `lists` | `heading`, `summary` and `groups`, and, when the sections are one session's, `brief`: a text of that session's entries in a line, `no entries` or how many are testing and waiting, with when the one entry there is may land if that is known. A group has `id` (`testing`, headed Testing now, or `next`, headed Waiting), `heading`, `summary`, `ordered`, `notes` (texts), `gates`, `rows`, and `empty`, what to say when it has nothing to show |

A gate has `id` (its role), `repository`, `title` (its role's name, or where every repository is shown the repository and the role, `lumen-ios · Current batch`), `facts`, `time`, `state` (`waiting` or `running`),
`link`, `entries` (the IDs it tests), `shows` (those of them no gate before it shows, so that an entry
tested in a batch and ahead of it is drawn once), `bar` and, where several repositories are shown,
`mark` (the repository whose color it bears). An entry's row has `id`, `repository`, `state`, `pill`, `title`,
`link`, `facts`, `time` and, when it has them, `age` (for one still in the queue, its time with what it
is: `queued ` and its submission as `ago`), `session`, `place` (from 1, in its own repository's
queue, for one that waits), `landing` (a text: when it may land, or why that is not known),
`landingBrief` (when it is not known, a few words for why, `landing_estimate.brief`, for a list with no
room for the whole) and `tag`.

An entry's and a gate's own pages carry `detail.facts` (each `label`, `text` and perhaps `link`), and
a gate's also `detail.rows`, the entries it tests, and `detail.notes` (each `heading`, `text`).

The Claude pane is a Claude Code plugin whose hooks module is drawn by Claude. The gate has no Claude, so
`tests/visibility/test_claude_pane.py` checks only its manifests, and its own tests are run by hand after a change:

```sh
python3 scripts/qk admit -- claude plugin validate plugins/visibility-claude-pane/claude-pane
python3 scripts/qk admit -- claude plugin test plugins/visibility-claude-pane/claude-pane
```

Claude writes `.claude-plugin/types/` and, where there is none, `tsconfig.json` beside a plugin it loads from a
folder. The first is ignored and the second tracked, so that neither makes the shared checkout dirty.

### The event journal

The queue appends one JSON object per line to `events.jsonl` in the repository's Git directory
each time its state changes. The queue only writes it, and a journal that can't be written never
stops a round. It rolls over at 4 MB, keeping the previous file as `events.1.jsonl`.

Every event has `v` (the schema version, 1), `id` (unique in the journal), `time` (seconds since
the epoch) and `kind`, plus its kind's own keys. A key with nothing to say is left out. The
schema only grows, so readers ignore what they do not know.

An entry's optional `patchId` is Git's stable patch ID for its submitted changes. Queuekeeper
records it at submission and includes it when the entry settles, so readers can group equivalent
retries after a rebase even when the original refs are gone. An optional `failureKind`
records `test` when the failed tests repeated alone and passed with the blamed entry removed,
or `host` when every attempt in an exhausted no-verdict retry series recorded a confirmed Mac
fault in its gate lane receipt. A missing value leaves the cause unknown.

| Kind | When | Its own keys |
|---|---|---|
| `entry.queued` | A commit range joined the queue | `entry`, `subject`, `commits`, `branch`, `note`, `front`, `noGate`, `aheadWhy` |
| `entry.landed` | An entry is on `main` | `entry`, `subject`, `tip`, `patchId`, `landedAs`, `landedTip`, `landedCommits`, `docsOnly`, `ungated`, `partialGate` |
| `entry.failed` | An entry came back from its gate | `entry`, `subject`, `tip`, `patchId`, `failureKind`, `why`, `log` |
| `entry.conflict` | An entry came back with a conflict | `entry`, `subject`, `tip`, `patchId`, `why` |
| `entry.removed` | An entry was taken out | `entry`, `subject`, `tip`, `patchId` |
| `entry.estimated` | A waiting entry's landing estimate was first shown, or moved (`merge_queue.journal_estimates`) | `entry`, and `low`, `high` (seconds from the event's `time`), `rounds` and `basis`, or `unknown` (the reason) |
| `branch.deleted` | A landed entry's local branch was deleted (`landed_cleanup`) | `branch`, `tip`, `entry`, `how`, and `detached` (the worktree) and `detachedAt` (the commit) for `--detach-landed` |
| `entries.testing` | Entries went under test | `entries` |
| `entries.requeued` | Entries went back to waiting | `entries` |
| `round.began` | The worker started a round | `round`, `head`, `base`, `entries`, `bisect`, `adopted` |
| `gate.began` | A lane of a gate started | `lane`, `round`, `role`, `head`, `entries` |
| `gate.ended` | A lane of a gate ended | `lane`, `round`, `role`, `status` (an exit status, `withdrawn` or `canceled`), `log`, `mac`, `seconds` |
| `gate.stuck` | A gate's wait for admission is held up by dead entries | `lane`, `role`, `why`, `waitingSince` |
| `gate.screen-locked` | A lane ended unmeasured behind a screen that locked (`Worker.no_verdict`), which `qk queue doctor` counts (`screen_hints`) | `lane`, `reading`, `declared` (whether the lane says `unlockedScreen`) |
| `gate.system-crash` | A gate lane failed only because a device's system process crashed | `lane`, `commit`, `process`, `device`, `deviceKind`, `simulator` (for a simulator), `report`, `mac`, `entries`, `again` (a second at that commit, which holds) |
| `batch.passed` | A batch's lanes passed, before its push | `head`, `base`, `entries`, and for an ordinary round `roundSeconds`, `workload` and `mac` |
| `batch.pushed` | A batch was pushed to `main`, or a push without an answer was found there (`reconciled`) | `head`, `base`, `entries`, `ungated`, `reconciled` |
| `test.flaky` | A failed test passed alone at least once | `test`, `commit`, `issue`, `landed`, `entries` |
| `round.together` | A search for the entries that fail together ended | `probes`, `atOnce`, `seconds` |
| `queue.held` | The queue stopped | `why`, `for` (`owner` or `session`), `cause` (only when `main` itself fails a test: `main-broken`) |
| `queue.resumed` | A hold was cleared | `was` |
| `queue.closed` | The queue was closed to new entries | `why`, `by`, `until` |
| `queue.renewed` | A closure's deadline moved, by `close --extend` | `why`, `by`, `until` |
| `queue.lapsed` | A closure passed its deadline, so the queue takes new entries again | `why`, `by`, `until` |
| `queue.reopened` | The queue takes new entries again by `qk queue reopen` | `why`, `by` (the closure that ended) |

## Checks this repository runs

- **The repository-wide rules.** The `repository-rules` lane is this repository's one
  [preflight lane](user_guide.md#preflight-lanes), so `qk land` refuses a change that breaks a rule before it is
  queued, where the gate would find it only in a batch and bisect. Run it with `python3 scripts/qk preflight`. It holds
  `tests/architecture/`, and the tests elsewhere that scan the whole repository for a rule that a change to any
  file can break, so that its author would not think to run them. Add such a test to the lane's command, or put it
  in `tests/architecture/`, which the lane runs whole. One that lists files with `git ls-files` passes
  `--cached --others --exclude-standard`, so that it reads a file not yet added, and copes with a tracked file
  deleted from the working tree. Leave out tests of one component's behavior and tests that depend on the
  Mac's load: the lane runs without admission, and must stay well under the 60 s after which the
  worker runs it again admitted. Its `--unadmitted` is needed, since `qk unittest` started
  with no admission otherwise waits for one. Queuekeeper has no spelling check. See [Spelling](#spelling), below.
- **Docs check.** `python3 scripts/qk docs check` checks links, anchors and the `qk` commands a
  document tells a reader to type. See [Docs check](#docs-check), below.
- **The setup examples and agent rules.** `tests/core/test_setup_examples.py` parses each complete
  `queuekeeper.json` example in the [user guide](user_guide.md), this guide and the [README](../README.md), indented
  ones too, and compares the four agent rules under [Tell your agents](user_guide.md#tell-your-agents)
  with `agent_setup.RULES`, and the text a plugin adds, tagged with its key, with what it adds. The two guides' examples use the core alone, and the README's iOS example
  uses the Apple plugin. Tag a whole configuration `json queuekeeper.json` so the test reads it and
  GitHub highlights it as JSON; `lanes` and `plugins` may be omitted. Tag fragments and `--json`
  results plain `json`. Tag each rule `markdown MODE`, with `MODE` its key in `agent_setup.RULES`.
  A documentation-only change to any of them runs the test through the `setup-examples` lane. The test also
  fails when another document at the root or under `doc/` gives a whole configuration that it does not read.
- **Checks that read a document.** The gate is skipped for a documentation-only change, so give such
  a check a small suite with one purpose and a lane of its own name, and list the lane on each path
  the suite reads under `queue.unread.paths` in [queuekeeper.json](../queuekeeper.json). In the suite,
  assert that route with `config.unread_named`, and show with altered copies of the text that the
  check fails. Give the lane no more than a `qk unittest -s tests MODULE` command and a `timeout`: when
  code changes too, the gate then runs the module, and the lane does not wait for admission first
  (`merge_queue.gate_held`).
- **The plugin lists.** `tests/core/test_plugin_lists.py` fails when a platform plugin, a folder
  under `plugins/` not named `visibility-*`, is missing from `queuekeeper-workspace.json`, is not
  linked from the README's [Plugins](../README.md#plugins) section, this guide's
  [Plugins](#plugins) or the user guide's
  [Further reading](user_guide.md#further-reading), or has no box of its README name in
  `assets/overview.svg`. A documentation-only change to one of those files runs it
  through the `plugin-lists` lane.
- **The packaged guides.** `tests/core/test_package_guides.py` runs the docs check on the Markdown in
  each plugin folder that `queuekeeper-workspace.json` lists, which `qk docs check` with no paths does
  not read. It fails on a broken link, anchor or `qk` command, and on a package with no `README.md`
  beside its modules; a visibility feature needs none. A change to a guide runs the gate, and so this
  module. A documentation-only change to a document the guides link to runs it through the
  `package-guides` lane; the module fails when such a document's `queue.unread.paths` entry does not
  name that lane.
- **Documented module commands.** `tests/architecture/test_documented_modules.py` reads each
  `python3 -m` command (or `"-m", "NAME"` argument pair) that names a `queuekeeper` package in the README,
  `.github/CONTRIBUTING.md`, `AGENTS.md`, `doc/` and the plugins' READMEs, and fails when the module is not
  there or cannot run, or when [the module inventory](#moving-a-module) does not list it. It does not
  read `CHANGELOG.md`, source comments, or other commands such as `qk python-path`. Other packages'
  names and placeholders such as `python3 -m NAME` are ignored; write a made-up plugin's name as a
  placeholder. A documentation-only change to the README or either guide runs it through the
  `documented-modules` lane; a change to another document runs the gate. To reproduce, run
  `python3 scripts/qk unittest -s tests architecture.test_documented_modules`.
- **The component boundaries.** `tests/architecture/test_queuekeeper_imports.py` fails on a
  dependency between components that the design does not allow. See
  [Dependency directions](#dependency-directions).
- **The version references.** `tests/core/test_release.py` fails when the core's version and a
  plugin's version disagree, when a package here pins another exactly or by a range that does not
  admit the version, when Python source stores a version constant, or when a plugin appears that the
  release script would not bump. See [Cutting a release](#cutting-a-release).
- **The README's screenshots.** Changes to assets and the screenshot script take the documentation
  route. A change to the script also runs `test_dashboard_screenshots` through the
  `dashboard-screenshots` lane. Retake the screenshots after changing how the dashboard looks. See
  [The README's screenshots](#the-readmes-screenshots).

### Dependency directions

A component is the core (`queuekeeper`) or a package that `queuekeeper-workspace.json` names. These may depend
on one another:

- The core depends on no plugin. It reaches platform behavior through the hooks in `plugins.py`.
- A plugin depends on the core and the plugins its `requires` lists, and on their public names alone. A name
  that starts with an underscore belongs to its component: another does not import it, read it from a module,
  class or instance, or override or call it in a subclass.
- A UI reads the core through `queuekeeper.views` alone ([Views](#views-the-one-way-a-ui-reads-the-core)).
- Command dispatch, `queuekeeper.cli`, is the top. No module imports it, at its top or inside a function, except a
  listed process entry point, which calls `cli.main`. What two callers need lives below it.
- Code is loaded by a computed name or from a file only at an approved site, such as `plugins.load`. A project's
  plugins register there; a provider that runs before any project's plugins is the toolkit's to choose.

`tests/architecture/test_queuekeeper_imports.py` checks these by reading the source
(`tests/test_support/boundaries.py`), and runs in the gate. Its failure names the file and line, the dependency
and what to use instead. The edges it lets stand are in
[boundary_exceptions.py](../tests/architecture/boundary_exceptions.py), one `ALLOWED` entry each: the edges the design
needs, such as registration, forwarding and process entry points.

An entry is a rule, a source module and a dependency. It holds no line number or count, so an unrelated edit
leaves it standing, while a different edge fails even as another is removed. A loader's dependency names how it
loads and in which function, so a second loader in an approved module is a new edge. The change that removes an
edge deletes its entry, or the check fails and says to.

To change what components may use of one another on purpose, in one change: give the owner a public name or
operation and document it where the owner is documented; update the workspace's `requires` if a plugin now needs
another; and, only for an edge the design needs, add an `ALLOWED` entry with its reason and update this section.
There is no list of edges to remove later: such an edge is removed first.

Reading the source cannot see every dependency, so give these a test of the behavior instead:

- a computed attribute or module name, such as `getattr(module, name)`;
- a private name of an object whose type the source does not give, when the reading component defines the same
  name itself;
- a file another component owns, read or written by its path or layout;
- a program another process runs from a string or a file, such as `python3 -c`, `-m` or a provider's script;
- a protocol of words, such as another component parsing what a command prints.

### Investigating a slow process listing

Apple's [published ps implementation](https://github.com/apple-oss-distributions/adv_cmds/blob/main/ps/ps.c)
requests `KERN_PROC_ALL` when `-p` names more than one PID. A lookup naming recorded PIDs therefore can still
read the full kernel table. The recorded-PID census uses `kernel_start` first in locales where its formatting
matches ps, preserving unreadable identities as unknown and using ps when native reads cannot answer.

For a stall such as [#76](https://github.com/vocaro/queuekeeper/issues/76), run:

```sh
python3 scripts/qk admit -- python3 tools/probes/process-listing-probe.py
```

Admission chooses the Mac. The probe starts sixty pairs of process listings, at least two
seconds apart, one with command arguments and one without. `--trials`, `--interval`, `--timeout`
and `--sample-after` set the trial count and bounds in seconds (defaults: 60, 2, 30 and 2).
Each listing still running after the sampling threshold gets a one-second native `sample`
while it is alive, before its timeout kills it. A sample failure, including a macOS permission
refusal, is kept in its status file; a named sample file alone does not prove sampling succeeded.
The sampler gets at most five more seconds to finish after the listing ends. Killing a process
blocked in the kernel can still delay reaping it, as with `subprocess.run`.

When `/bin/ps` is setuid root (`ls -l /bin/ps`), native sampling needs elevated access.
Authorize sudo in the Terminal session that will run the probe (`sudo -v`), then add
`--sudo-sample`. This uses `sudo -n` for the sampler only and never prompts. Admission and
the probe run as your user. If admission chooses another Mac, authorization must be available
there; an unavailable authorization is recorded in the sample's status file. An exact-PID
capture authorized on the Mac admission chose can also be taken separately.

Add `--native` to compare the same pairs with the native supervision census, including the two
sysctl calls' durations. The native child runs as the admitted user and can be sampled by PID.
For a kernel stack, `--kernel-stack` uses previously authorized `sudo -n /usr/sbin/spindump`
with `-onlyTarget` for the slow process. It never prompts. A pending entry in `slow-census.jsonl`
can also identify the supervisor to sample during a real gate, while the census is still blocked.
Run `python3 tools/probes/process-listing-probe.py --watch-live 3600` on that Mac to watch the log for an
hour and sample fresh pending censuses by their verified supervisor PIDs. It also reads the wait
channel of pending or still-reaping `ps` listings by exact PID, and samples them with either privileged option.
This observer starts no full
process census or build and takes no admission slot. Add `--kernel-stack` after authorizing sudo
in that Terminal to capture kernel stacks. The output folder retains the pending rows, the exact
target samples and their statuses.

The investigation of #76 reproduced the wait during a cold simulator boot. Simultaneous listings
with arguments, without arguments, and the native census each took about 28 seconds. Kernel
stacks from both the size and read queries matched the installed kernel's process-iteration path
and its `proc_transwait` sleep while another process is in creation or exec. Apple's
[process iterator and transition wait](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_proc.c)
and [process-table sysctl handler](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_sysctl.c)
explain how a process transition delays the entire table walk, including a size query. Simulator
startup supplies a burst of such transitions. Removing command arguments leaves this wait possible;
the mitigations reduce full table walks and bound the wait experienced by callers.

`offload_host.listing` returns unknown at its deadline, sends SIGKILL to the listing and leaves a daemon
thread to reap it if it is still blocked in the kernel. A retry of the same command in that process returns
unknown until the killed child ends. The shared pending census log names the live `ps` PID before the
deadline and records when a delayed reap starts and completes, if the caller is still present. The slow
listing log's extra pressure and process-state readings share a three-second budget and do not wait
for a killed child to reap either.

The remote checkout's `Launches` journal needs arguments only for recent processes with parent PID 1
that belong to the account. `proc_listpids(PROC_PPID_ONLY, 1)` enumerates launchd's children, and
`proc_pidinfo(PROC_PIDTBSDINFO)` obtains their UID and birth time. Single-PID `ps` reads the arguments
for remaining candidate identities and rechecks their birth before the slot owner records them. A
missing native API falls back to the full census within the five-second sample interval. The native
candidate enumeration is itself a bounded child command, so a blocked kernel call cannot keep the
dispatch process alive. While a lane
runs, these best-effort readings happen on one background thread per slot; only the dispatch's own
thread can write the journal. A late reading cannot write after the slot is released, and a stop does
not wait for a final reading.

The printed output folder, under `.build/process-listings/` on the Mac that ran it, keeps
`run.json`, `timings.jsonl` and a folder per trial with the samples and their status files.
`--output PATH` chooses a new folder instead. Timings include sample overhead on slow trials;
use them to identify a wait, not to claim a speedup. The probe keeps row counts, not the listed
processes' command arguments, and records pressure and swap before and after each pair. It reads the
slow target's wait channel with a separate single-PID `ps` while it is alive. Slow
production listings in `slow-listings.jsonl` record only the state after the command ends, so
cannot identify its blocked stack; they include the wait channels of other processes still in
uninterruptible wait when that state is read. A quiet probe does not rule out an intermittent stall, and
a timeout without arguments does not establish that argument reads never stall too.

### What a pull request's label approves

A label names no commit, so `pull_requests.approval` decides which one it approves: the last push to the
branch must be of the pull request's head and older than the label's last adding, and whoever added it must
have write access. It uses GitHub's repository activity and issue events, whose times GitHub sets. Commit
dates are the author's to choose, and recording the head at the launcher's next look would approve a push made
in the two minutes before it. Where the record is missing or names another commit nothing is approved, and where
GitHub cannot answer the look tries again and a landing holds. `for_queue` asks before queuing, and `recheck` and
`hosted_batches.original_lapse` before anything is published.

### No hosted CI

The gate runs only through the merge queue, on the owner's Macs, and that is Queuekeeper's CI. No
GitHub Actions workflow or other hosted runner runs its tests or builds, and a change must not add
one. A workflow that ran `qk run gate` on a hosted macOS runner started a job at every landing,
since each landing pushes to `main`; the jobs were cancelled or failed on timing tests that pass
on the owner's Macs, and the workflow was removed
([#282](https://github.com/vocaro/queuekeeper/issues/282)). An outside pull request needs no hosted
check either: a maintainer lands its commits through the queue, whose gate tests them
([CONTRIBUTING.md](../.github/CONTRIBUTING.md#pull-requests)).

### Spelling

Write American English. Queuekeeper itself has no spelling check: a project that wants one lists a
check of its own as a preflight lane ([preflight lanes](user_guide.md#preflight-lanes),
[#69](https://github.com/vocaro/queuekeeper/issues/69)).

### Docs check

`python3 scripts/qk docs check [PATHS]` checks a project's Markdown. With no paths it reads the
Markdown at the root and under `doc/`, `docs/`, `guides/`, `knowledge/`, `agents/` and `policies/`.
It takes under a second here.

- **Links.** Each link's file and anchor, and each `PATH:LINE` reference, must exist. Local HTML
  image sources must point to files in the checkout.
- **Size.** An `AGENTS.md` must stay under 32 KiB.
- **Commands.** Each `qk WORD` in a fenced shell block (`sh`, `bash`, `zsh`, `shell`, `console` or
  none, also inside a list item or quote) or a code span, one that wraps across lines included, must
  name a subcommand of the core, the project's plugins, or any plugin or visibility feature in the
  checkout, loaded or not. Any path to the command and a `--project` before the word are allowed. A
  word in capitals, as in `qk COMMAND`, is a placeholder. The word after a command that
  `plugins.add_group` registered must name one of its actions. A hit names the file, the line and the
  command.

**Citations are an option.** With `"docs": {"citations": true}` in queuekeeper.json, the check also
reads citations of a document by path and section title, such as `(doc/setup.md, Install)`, or by
path and anchor, in every Markdown file, source file, script and `*.schema.json` that Git tracks or
would add (never under an `evidence/` or `archive/` folder). Each must name a document of the
checkout and begin with one of its headings or a bold lead-in of one of its paragraphs; hits read `cites a missing document`,
`cites a missing anchor` or `cites no heading or bold lead-in of`. A citation of another repository's
document ("the toolkit's doc/...") is not read. It is off by default, and Queuekeeper itself leaves
it off: a project fixes its own hits before turning it on.

## Maintenance

### Farm maintenance fencing

`farm_restart` binds the sender's pause and receiving maintenance record to the registered
hardware UUID and a unique request. The receiving record is durable in the account's admission
directory. A receiver takes the coordination lock before checking admissions and actual slot
locks, then also fences checkout locks, the worker and landing locks, environment registry and
device record. Current admission, offload checkout claims, queue workers and device/environment
reservations check the maintenance record. An SSH disconnect cannot prove that macOS executed
the request; the recorded request is observed and verified before the sender removes its pause.
An attended retry is explicit and assumes the owner dismissed any previous prompt.

`qk farm pause NAME --wait` (`farm_drain`) repeats that receiver's read-only plan through
`farm_restart.drain_reading`, so there is one judgment of a drained Mac. It takes no lock and records nothing on the receiver.
`remote.offline` is the one judgment of a deliberate absence: `qk admissions now`, the macs view and the
environment inventory all take a paused Mac's failure to answer to it.

The interrupted-baseline exception requires the exact exclusive charge and a corresponding
normal supervised admission recovery record. A by-hand removal is insufficient. The Mac
desktop provider proves the managed candidate's concrete identity, stopped state, staging
ownership and local stopped inventory. The restart does not consume or clear that reservation.
Ordinary baseline recovery after the changed boot writes the recovered journal identity and
boot into the environment registry as it releases the original setup charge. The restart's
verification checks that receipt. Use the same deployed toolkit on both Macs; older pinned
toolkits do not understand the durable maintenance marker and must be quiesced on the target
for the maintenance window.

### Changing Queuekeeper while work runs

- **Edit only in a linked worktree.** A dispatch to another Mac sends its selected toolkit commit
  or snapshot. If the sending Mac takes the lane after the toolkit tree moves, it reconstructs the
  toolkit in a temporary worktree at the recorded revision. The message and receipt identify the
  revision and changed paths. Land through Queuekeeper's own queue, which moves the main checkout
  only when nothing runs from it.
- **Keep the main checkout on `main`.** Off `main`, the installed `qk` runs it in place of a
  [copy](#the-copy-qk-runs), and a project's own `scripts/qk` loads it always, so a branch there runs
  that branch's code. When the loaded Queuekeeper is a main
  checkout on another branch, or detached at a commit `main` lacks, every command warns first on
  stderr (`queuekeeper: Queuekeeper loads from PATH, on branch NAME at COMMIT, not main, ...`) and
  `qk doctor` lists it among its warnings.
- **Keep the main checkout clean.** `qk doctor` also warns about staged changes, unstaged changes
  and untracked files in the loaded main checkout. Inspect the changes with `git status` in
  that checkout and preserve the work in a linked worktree. Ignored files and edits in linked
  worktrees do not trigger this warning. A worker that a session starts meanwhile starts from its
  queue's copy instead ([The Queuekeeper a worker runs](#the-queuekeeper-a-worker-runs)). If an
  import fails before the command starts, `bin/qk` and current copies of `scripts/qk` name the main checkout before the traceback. Inspect that
  checkout with Git directly. To start from a known-good Queuekeeper worktree, set `QUEUEKEEPER_ROOT`
  to its path when running the project's `scripts/qk`, or run that worktree's `bin/qk` with `--project`
  pointing to the project checkout. See [Copies in each project](#copies-in-each-project) for how to
  refresh an older `scripts/qk`.

### Moving a module

Projects import Queuekeeper's modules by name, in their scripts and tests and as the module given to `python3 -m`
in a string, and each Mac's checkout takes a move on its own. A move breaks each project that still uses the old
name on that Mac the moment its checkout updates, whatever its queue holds (#103, #116, #213). Queuekeeper keeps no
old names and marks nothing deprecated: its few consumers are known, so they move first and the old name then goes.
This holds for modules, functions, commands and options alike.

- **Search consumer projects' `origin/main`** for the old module, function, command or option. Include
  attribute calls, `mock.patch` targets, and module strings passed to `python3 -m` from shell or
  Swift. If nothing uses the name, move it and remove the old one in one change.
- **If a project uses it, land the replacement first**, beside the old name. Move each project from a session in
  its own repository, search again, and remove the old name as soon as no project uses it, before the next release.
- **Look for uses outside a repository**, such as an installed pane, whose settings or files hold a path or command.
- **Take a gone module out of** [tests/architecture/module_names.json](../tests/architecture/module_names.json), which
  lists the module names of the core and the plugins. `tests/architecture/test_module_names.py` fails when a
  listed name is gone, so that none goes by accident. A new module that no document tells a reader to run need not
  be listed when it lands, since entries gated together often each add one;
  [the release's bump](#cutting-a-release) lists every one. Until then nothing holds its name, so add it under
  `modules` in its own change when another project is to import or run it before the next release. A
  [documented command's](#checks-this-repository-runs) module must be listed at once.
- **Name it in the changelog**, with what to use instead.

Treat a name used by another project's scripts, commands or tests as a compatibility dependency even when it is
undocumented.

### Checking consumers before landing

When a public helper changes behavior, including a CLI command or lane output that callers parse,
search each consumer's `origin/main` for the helper and its observable output in `scripts/tests`.
The [project inventory](#renaming-or-retiring-a-setting) gives a starting list. Search the tracked
tree as well when moving a module or changing shared test isolation. Include split imports such
as `from package import module` and references to shared fixtures such as `tests/host_isolation.py`.
Use fixed strings with `git grep` and read the matches for actual dependencies. For example, in a
consumer checkout, look for tests that name the simulator pool command or check its boot message.

```sh
git grep -n -F -e 'simulator-pool' -e 'did not finish booting' origin/main -- scripts/tests
```

List the matching projects and their file paths in the landing report. Say which expectation or
import may need updating and identify any consumer whose main you could not inspect. The source
search completes the pre-landing consumer check.

### Renaming or retiring a setting

The merge queue judges every entry by `origin/main`'s `queuekeeper.json`, read with the strict `parse`
(`merge_queue.main_config`), and a landed Queuekeeper commit reaches every project at once: each project's
`qk land` runs the newest landed commit or the shared checkout, and each worker moves its copy to Queuekeeper's `origin/main` every round
(or, where Queuekeeper is installed from a release, to that release).
A release that refuses a key some project's `main` still gives makes that `main` unreadable for every entry of
that project (#295). So a `queuekeeper.json` key is renamed or retired in two landings with every project moved
between them, as `extensions` became `plugins` (#48) and `queue.unread` replaced `queue.docsOnly` and
`queue.carryOver` (#189):

1. **Accept both.** Read the new key, and the old one only while the new one is absent, and refuse the
   two together. This lasts only until the projects have moved, which can be the same day: mark nothing
   deprecated and give no date. A key retired with no replacement needs no such step.
2. **Wait for the shared checkout to hold step 1.** A project's own `scripts/qk` and a program that
   imports Queuekeeper load `~/Development/queuekeeper`, which follows `origin/main` only while nothing runs from it. Wait for a file or line that step 1 adds, not
   for its SHA, which a rewrite of `main` would change.
3. **Move every project's `main`.** Each project lands its own change through its own queue, from a session
   started in that project. Rename only the key: a plain text replacement of `extension` also rewrote git's
   `extensions.worktreeConfig`, Apple's "app extension" and the speech extension. A project that missed one
   retirement may hold several refused keys, as one held `spelling` (#69) and `queue.docsOnly` beside
   `extensions`, so move every key the coming release refuses in one change.
4. **Confirm each project from its `origin/main`** (below), and repeat until none gives the old key.
5. **Then refuse.** Refuse the old key with a message naming the new one, and remove the fallback and
   the schema entry (e71d9bc6). Land it only after step 4 finds no project still giving the
   key.

**Find every project from `origin/main`, never from checkouts.** A project is a repository whose `main` has a
`queuekeeper.json`. #48's first list, from `~/Development/*/queuekeeper.json`, missed a project whose checkout
was 104 commits behind and had no such file, while its `origin/main` still gave `extensions`. List the owner's
repositories and read each `main` from GitHub, with the key in place of `OLD`:

```sh
gh repo list OWNER --limit 1000 --json nameWithOwner --jq '.[].nameWithOwner' | while read -r repo; do
  gh api -H 'Accept: application/vnd.github.raw' "repos/$repo/contents/queuekeeper.json?ref=main" \
    2>/dev/null | grep -q '"OLD"' && echo "$repo"
done
```

In a checkout, `git fetch origin` and then `git show origin/main:queuekeeper.json` read the same file. The
folders under `~/Development/queuekeeper-workers/` name the projects whose queue has run on this Mac, a check
on the list. The search matches the key's name anywhere in the file, so read each hit.

**What `qk doctor` reports.** `qk doctor` reads the working tree's `queuekeeper.json`, as every command but
`qk land` and `qk queue` does. Once step 5 lands it stops with the refusal. It speaks for that checkout, not for
`main`: a clean `qk doctor` in a checkout behind `origin/main` says nothing of what the queue reads. Confirm with the read
above, or with `qk doctor` in a checkout at `origin/main`.

**A project the scan missed is not stranded, but it is stopped.** When `parse` refuses `origin/main`'s file,
`main_config` names that file as the fault, and an entry whose own `queuekeeper.json` reads is gated by its own
file instead, less what only `main` may say (`as_batch`: `hookCoveredBy`, `unread`, `preflight`, `fullRun` and
each lane's `inputs`); `Worker.settings` reads the round's batch the same way (#295). So the fix lands through the queue,
not by a hand push. Until it does, every other entry of that project is refused; the fix's gate runs without
those settings, so every gate lane runs; and the fix must clear every key the release refuses, or its own file
does not read either. Step 1 and the scan stay the way to retire a key: this only keeps a missed project from
needing the owner.

**A branch older than the new key is told to rebase.** After step 3, `main` gives a key that Queuekeeper code
from before step 1 cannot read. Where a branch's own code reads the file, as in Queuekeeper's own repository,
whose launcher runs its checkout, an entry from a branch cut before step 1 is refused with `reasonCode`
`behind-main` and `git rebase origin/main` (`behind_main_config`, #279), since `origin/main`'s file changed
after the fork and the fork's copy reads. The user guide's
[When main's configuration can't be read](user_guide.md#when-mains-configuration-cant-be-read) says what a
project sees.

### Copies in each project

Some projects copy `scripts/qk` so their commands can find Queuekeeper without relying on PATH.
A project can use the [installed `qk`](user_guide.md#install) and drop its `scripts/qk` copy.
Without that file, the worker uses the Queuekeeper checkout's `bin/qk` for its own lane dispatch.
Explicit commands in the project still run as written. To remove a copy:

1. In the project, search lane commands, hooks, scripts and agent instructions for calls to
   `scripts/qk`. Use the installed `qk` for agent and Terminal commands. In a lane command,
   write the bare word `qk` first, as in `["qk", "unittest", "-s", "tests"]`. `qk run` starts it
   as the selected Queuekeeper checkout's `bin/qk` with `--project`, so no wrapper is needed
   ([Lanes](user_guide.md#lanes)). A script that a lane runs and that calls Queuekeeper itself,
   such as a shell script, can call the installed `qk`. Every checkout's `bin/qk` hands over to
   the checkout that `QUEUEKEEPER_ROOT` names when that is another Queuekeeper checkout, and marks
   the handover in `QUEUEKEEPER_FOLLOWED_ROOT` so that it happens once. If a lane command runs such a wrapper in place of
   Queuekeeper, name the wrapper `qk`, such as `scripts/lane/qk`: Queuekeeper recognizes its own
   command by that name for single-test reruns, `qk run LANE -- NAME` and the docs lane.
   Check the commands in the worker's environment on each Mac that can run the lanes.
   The project's pre-push hook needs the same fallback when it calls Queuekeeper. The worker runs
   the hook itself, through `git hook run pre-push` with the round's environment (`pre_push`),
   and then pushes with `--no-verify`, so `QUEUEKEEPER_ROOT` names the worker's copy. A hook that
   loads `~/Development/queuekeeper` by its path does not follow it, and a pinned plugin can refuse
   because Queuekeeper "was already loaded from another checkout"
   (exit 70). That happens after the gate has passed, so the landing fails at the push. Hooks that
   only a developer runs, such as post-checkout or a SessionStart hook, can use the installed `qk`.
2. Remove the copy on the project branch. From that checkout, run `qk doctor`, verify the
   affected lanes through admission and land the migration through the project's queue.
   Check the landing to confirm the worker ran the expected lanes without the copy.

When `qk doctor` loads Queuekeeper from a checkout, its `notes` flag a differing `scripts/qk`
copy with Queuekeeper's launcher header and name the source it compared. A project can keep that
header when it customizes the launcher, so inspect the difference before acting on the note.

From the project checkout root, run `~/Development/queuekeeper/bin/qk launcher-patch` to print
a patch for review. The command reads the checked-in launcher from that Queuekeeper checkout's `HEAD` and
requires the project's file to be clean and match a stock copy in that checkout's Git history.
It prints an empty patch when the copy already matches. Save a successful, nonempty patch,
review it, then use `git apply --check PATCH` and `git apply PATCH` in the same project checkout.
If the launcher has project-specific changes or the stock copy cannot be identified, review and
refresh it by hand. The patch command runs the source checkout's `bin/qk` directly.

To queue a reviewed stock patch without putting it in your branch or index, save it as a file
and run `qk launcher-patch --queue PATCH` from the project checkout. Both checkouts must be at
their fetched `origin/main`. The command compares the file with the stock update again, creates
a commit that changes only `scripts/qk`, and submits that commit through the normal `qk land`
route. If the queue refuses it, the command prints the commit to check or retry.

After refreshing the copy, run `python3 scripts/qk --version` to check that the launcher starts
with the project's Python. Combine launcher updates where practical and land them through the
project's existing gate. Include the launcher in the `inputs` of lanes that read it, including
lanes the worker starts through that copy.

### The README's screenshots

The README's dashboard pictures are taken from the dashboard itself, drawing made-up data that
lives in the script. Retake them after any change to how the dashboard looks:

```sh
python3 tools/dashboard-screenshots.py
```

It needs Google Chrome and writes, in the dark theme, `assets/dashboard-queue.png` (the Now tab),
`dashboard-farm.svg` (the Farm tab, with its Flow map animated by SVG and still where the viewer asks
for reduced motion), `dashboard-farm.png` (the same, still, for the reel), `dashboard-history.png` and
`dashboard-activity.png`, and each again in the light theme with `-light` before its extension. The
README shows each reader the theme their own setting asks for, with `<picture>`; `--theme dark` or
`--theme light` takes one. The Trends tab's
samples are drawn at random from a fixed seed, so that they look as uneven as real work and every
retake draws the same.

Each picture shows the part of its tab that tells the most, so that it fits a reader's screen: the script's
`FRAMES` says where each one ends, which cards it leaves out and whether it fades out there. A frame whose
end is no longer on the page is refused, not saved. `--whole` takes each tab to the end of its page; add
`--out FOLDER` to keep the README's pictures as they are.

To compare with another Queuekeeper checkout, run:

```sh
python3 tools/dashboard-screenshots.py --compare ../queuekeeper-before
```

The comparison uses the same made-up data in both checkouts. It captures every panel for all
repositories and for one repository, including queue states such as a hold or a bisect and the
entry and gate detail pages. Both clocks are fixed, motion is paused, and the About page uses a
sample commit hash. The command names the pages whose rendered HTML or pictures differ. It exits
0 if all pages match, 1 if any differ, or 2 if it cannot capture them. It uses temporary files
and leaves the README assets alone. Use `--theme light` to compare the light theme.

The README's picture of the Claude pane is retaken the same way, from the same made-up projects:

```sh
python3 tools/claude-pane-screenshot.py
```

It answers the pane as the dashboard's server would for all repositories, two of the four so that
the picture is no taller than a side panel, from a Claude
session two of lumen-ios's entries came from. The pane's own code draws the answer in
`claude plugin test`, which hands back the tree drawn for the desktop app. No Claude app runs, so
the script paints that tree in the app's manner: a round border is a rounded frame in its tone and
an `Svg` is the pane's own picture, in a side panel headed with the pane's title. It writes
`assets/claude-pane.png` and `assets/claude-pane-light.png`. It needs Google Chrome and the
`claude` command, and it runs directly too. Retake it after any change to how the pane looks.

**Check that the Flow map moves with `--check-motion FOLDER`**, not with two headless screenshots:
headless Chrome's `--virtual-time-budget` does not advance SVG animation, so such pictures show the
dots in one place even when the image is fine. The flag sets the image's own clock to two times,
saves a still of the map at each to `FOLDER`, and exits 1 when no dot moved and 2 when there is no
image (#237).

**Run it directly, not through `qk admit`.** It runs one headless Chrome for a few seconds and
writes into this checkout; through admission it might go to another Mac with no Chrome, so there it
refuses with exit 2. Its test, `tests/visibility/test_dashboard_screenshots.py`, does run through
admission, and fails when a panel's data no longer has the fields the script makes up. That is when
to change the script.

### The dashboard reel

The [dashboard reel](../assets/queuekeeper-sizzle.mp4) is a 23-second square video with captions
and no audio. It starts close on the animated dots in Flow, pulls back to show the whole map,
then shows Farm, Trends and Activity. It is for the website; the README does not show it.
It uses the dark dashboard assets, taken whole, and their sample data.

To regenerate it from the checkout root, use Node.js 22 or newer, Google Chrome, and FFmpeg with
the `libx264` encoder on your Mac:

```sh
python3 scripts/qk admit --here -- node tools/dashboard-reel.mjs
```

The renderer opens headless Chrome with a temporary profile, advances the Flow SVG's own clock for
each frame, and writes a 1080 × 1080 H.264 MP4 at 24 frames per second. Set
`QUEUEKEEPER_REEL_CHROME` to Chrome's executable if it is installed outside `/Applications`.

Edit [the reel template](../tools/dashboard-reel.html) for captions, framing, dot size and scene
timing. For a different total runtime or frame rate, edit
[the renderer](../tools/dashboard-reel.mjs). The reel scrolls over whole tabs, which the README's pictures
are not: run `python3 tools/dashboard-screenshots.py --whole --theme dark` first, and
`python3 tools/dashboard-screenshots.py` afterwards to put the README's pictures back.
To try an edit before replacing the checked-in video, pass an output path after the script name. Play the result and check that the dots move in the opening close-up and the final
URL is readable at phone size.

### The social preview card

[The social preview card](../assets/social-preview.png) is the 1280 × 640 image that GitHub shows
when someone shares a link to the repository. It is the README's banner with the repository
description under it, laid out in [its HTML source](../assets/social-preview.html). After changing
the banner or the description, edit the HTML and render it from the checkout root with Google
Chrome:

```sh
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --hide-scrollbars \
  --force-prefers-reduced-motion --allow-file-access-from-files --window-size=1280,640 \
  --screenshot="$PWD/assets/social-preview.png" "file://$PWD/assets/social-preview.html"
```

GitHub has no API for the card, so the checked-in file does nothing by itself. After landing a new
one, the owner uploads it under the repository's Settings → General → Social preview.

### Cutting a release

Add a line under `Unreleased` in [CHANGELOG.md](../CHANGELOG.md) for changes users would notice,
such as a setting, command, exit code or plugin change. Put changes readers need to act on first.

A release is a tag on a commit of `main` and a GitHub release whose notes give the Homebrew
install steps and link to the guide at that tag. A release rewrites the `version` fields of the
core's `pyproject.toml` and of each plugin's, and every pin between these packages, and they must all agree. Nothing else stores
the number: `queuekeeper.__version__`, which `qk --version` and the dashboard's About panel show,
reads the core's `pyproject.toml` beside its package, as a checkout installed by
`tools/install-checkout.py` has it without package metadata, and falls back to the installed
distribution's metadata. The MCP server reads the same field without importing the core.
`tests/core/test_release.py` fails when the references disagree, when a plugin appears that
`tools/release.py` would not rewrite, when a package here depends on another by anything but an exact
pin, or when Python source stores a version constant such as `__version__ = "1.1.0"`.
`python3 tools/release.py check` lists the references and any problem. It also names each module
[the module inventory](#moving-a-module) does not list yet, and reports a listed name that is gone as a problem. A release takes four steps, in order:

1. **Bump.** In a linked worktree at current `origin/main`, never the main checkout (the bump
   switches its checkout to a new branch), run `python3 tools/release.py bump X.Y.Z`. It refuses a dirty tree, a HEAD other than `origin/main`,
   and a version no greater than the current one. It rewrites the version fields and pins and moves
   the changelog's `Unreleased` entries to a dated X.Y.Z section,
   leaving a fresh `Unreleased` heading. An empty `Unreleased` section stops the bump.
   It also reconciles [the module inventory](#moving-a-module): it refuses when a listed name is gone,
   and otherwise lists every module not yet listed in the same commit and prints their names. It never
   removes a name. It also prints any name the previous release tag held, as a module or in its
   inventory, that is now gone and unlisted. For each, check that the changelog says what to use
   instead.
   The script commits on `release-X.Y.Z` and prints the `qk land` command to run next.
2. **Land.** Run `python3 scripts/qk land --wait --json` from that branch and follow it to its result,
   as for any change.
3. **Publish, at the owner's word.** `python3 tools/release.py publish X.Y.Z` checks that every
   version reference at `origin/main` reads X.Y.Z, the version's changelog section has entries,
   and tag `vX.Y.Z` is available. It drafts the notes with that section as the summary, the
   Homebrew installation instructions from v3.0.0 updated for the new tag, and the commit subjects since
   the previous tag, excluding the release's own bump. Review the draft and use `--yes` to run the
   printed tag, push and GitHub release commands and update the Homebrew tap. The script keeps an
   existing draft. Delete that file to regenerate it from the landed changelog.

   GitHub takes at most 125,000 characters of notes. When the draft would be longer, it holds only what
   the changelog section says before its first `###` heading, the installation instructions and a link to
   the changelog at the tag. So open a big release's section with a short summary, as 3.0.0's does;
   without one, `publish` refuses to draft. To write the notes by hand, pass them with `--notes FILE`: an
   existing file is published as it is, and a missing one is where the draft goes, in place of the
   temporary folder. [3.0.0's notes](https://github.com/vocaro/queuekeeper/releases/tag/v3.0.0) are a
   model: a summary, highlights, upgrade steps, the install and a link to the changelog. Notes over the
   limit, drafted or written by hand, stop `publish` before it tags anything, in a dry run too.

   Before it tags anything, `--yes` tries the release with Homebrew on this Mac, and publishes nothing
   if that fails ([trying a release with Homebrew](#trying-a-release-with-homebrew)). It also refuses
   when it cannot read the Homebrew tap; a dry run says so.
4. **Check the Homebrew tap.** `brew install vocaro/tap/queuekeeper` installs from the repository
   `vocaro/homebrew-tap`. `publish --yes` ends by downloading the new tag's source archive and pushing
   the formula that installs it, with the archive's checksum, to that repository. Its last line says
   that the tap now offers X.Y.Z. If the release was published and the tap was not updated, it exits 1
   and says why: run `python3 tools/release.py tap X.Y.Z`, which does that part alone and can be
   repeated. No commit of the release can hold the checksum, so this repository keeps only the
   template, `tools/queuekeeper.rb`.

<a id="trying-a-release-with-homebrew"></a>
**Trying a release with Homebrew.** `python3 tools/release.py try [COMMIT]` installs a commit, by default
`origin/main`, on this Mac as its release would be, runs the formula's test, `brew style` and
`brew audit --strict`, and removes it again. It takes about a minute and publishes nothing: the archive is
made from the commit, and the formula is in a tap, `queuekeeper/release-check`, that only this Mac has. The
formula has another name there and is not linked, so an installed `queuekeeper` and the `qk` command are left
alone. `publish --yes` runs it, and it can be run before a bump to find a problem early. Homebrew keeps
two things the try needed: `python@3.14`, when it was missing, and the gems of its own style check. A try
cannot show that GitHub's archive downloads or that the tap accepts a push, since both need the release.

**Choosing the number.** Raise the major number (2.0.0) when a project must change to keep working:
a setting, command, exit code, `--json` field or importable module removed or changed in meaning,
or a newer Python required. Raise the minor number (1.1.0) for something new that existing projects
can ignore, such as a command, setting, plugin or lane feature. Raise the patch number (1.0.1) for
fixes alone. The core and every plugin share one number and release together.

**Why the packages pin each other exactly.** Each plugin depends on the core, and on the plugins it
builds on, by `==` the version they were released with. The packages import each other's internals
and change them in any release, a patch release included, and no set of two releases is tested
(vocaro/queuekeeper#646). A lower bound, such as `queuekeeper>=2.0.0`, would have a new plugin refuse
an older core but let an older plugin meet a newer one, which fails just as well. The ranges used from
1.2.0 to 2.0.0 spared a release rewriting these lines (vocaro/queuekeeper#350), which
`tools/release.py` now does itself. A third party's plugin is not held to this: it declares whatever
range it supports.

The pins hold pip's resolver to one release among the packages it resolves together. They don't reach
these:

- A distribution already built from a release with ranges keeps them: 1.2.0 allows `>=1.1,<2`, and
  2.0.0 `>=1.1,<3`, so pip still accepts a 2.0.0 Mobile or Unity plugin beside a newer core. 1.0.0
  and 1.1.0 pinned exactly.
- Every commit between two releases has the version of the earlier one, so to pip a set built from
  two such commits matches.
- pip refuses a conflict only among what one command resolves. Installing a newer core over an
  installed set leaves the old plugins in place; pip reports the conflict and still exits 0. Name
  every installed Queuekeeper package in the command that upgrades them, then run `pip check`.
