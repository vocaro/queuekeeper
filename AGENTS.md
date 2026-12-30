# Working on Queuekeeper

Read [the user guide's agent section](doc/user_guide.md#for-agents) for exit codes, verification, landing and recovery,
and [the developer guide](doc/developer_guide.md) for how Queuekeeper works inside.
Queuekeeper requires macOS and Python 3.14 or newer. Its Python package has no runtime dependencies.
Use this checkout's launcher, `python3 scripts/qk`, to operate on this repository.
Edit Queuekeeper only in a linked worktree. Keep the shared Queuekeeper checkout clean and on `main`
because other projects may load Queuekeeper from it. See [working on Queuekeeper while it is in use](doc/developer_guide.md#changing-queuekeeper-while-work-runs).

## Claim before you take work

Before taking an issue, read its comments for an active claim, then claim it with a short comment naming your
session by title and id and its branch; update that comment when you release or finish the work. Read the claims
on every issue it links to as well, and look in `python3 scripts/qk queue status` and `git worktree list` for an
entry or branch naming the same issue: a claim on one issue is not seen by a session working a related one.
A coordinator that sends several subagents at once gives each a distinct file prefix or folder in the session
scratchpad, which isolated subagents still share, and names it in the brief.

Add a line under `Unreleased` in [CHANGELOG.md](CHANGELOG.md) for a change users would notice.
Name any setting, command, exit code or plugin behavior they need to act on.

## Verify through admission

Run focused tests with:

```sh
python3 scripts/qk unittest -s tests integration.test_merge_queue_landing.Landing
```

Replace the example with the relevant module, class or test. For more than a class or two, add
`--split class --batch-size 4 --jobs 4` before `-s`, or everything runs in one process. Put the whole
command in a subagent's brief.

Run `python3 scripts/qk preflight` with your focused tests. It runs the repository-wide rule tests, such as the
component boundaries and the variables `tests/host_isolation.py` must clear, which a change to any file can break
and focused tests miss. It needs no admission. `qk land` runs it too and refuses a change that breaks a rule.

Before landing, run the focused tests that cover the change. The queue runs
`python3 scripts/qk run gate` on the batch. Run the full gate by hand when asked, to reproduce a failure the queue reported,
or after a broad change whose failures are cheaper to find first than by a bisect of the queue's
batch. A manual gate holds a whole Mac while it runs and can delay landings. Every test or build must
take admission, even a single test: use `python3 scripts/qk admit -- COMMAND` for other build
commands. Do not run bare `python3 -m unittest`, `swift test` or `xcodebuild`. Use `--unadmitted` only
when testing a runner itself, as described in
[the user guide's admission section](doc/user_guide.md#admission).
The `repository-rules` preflight lane passes it because preflight lanes run without admission.
When a change affects how the dashboard looks, retake the README's screenshots by running
`python3 tools/dashboard-screenshots.py` directly. The script uses local Chrome and writes to this
checkout. See [the screenshot instructions](doc/developer_guide.md#the-readmes-screenshots).

Queuekeeper's merge queue runs its CI on the Macs configured for admission.
Add no GitHub Actions or other hosted-runner workflow that runs them, not even for outside pull requests,
which a maintainer lands through the queue ([why](doc/developer_guide.md#no-hosted-ci)).

## Use the configured Macs and devices

Use the available Macs configured for the project and let Queuekeeper select an eligible Mac
through admission. When work needs a device, reserve it with `qk devices take` and run the device
steps yourself. If a step requires physical access, human approval of a system prompt, or a system
change such as installing a toolchain or changing settings or LaunchAgents, ask the operator to
handle that step and complete the rest yourself. Do not hold a Mac under exclusive admission while
you wait for a person: release it, ask, and take it again once they answer
([Choosing the request](doc/user_guide.md#choosing-the-request)). Pass the same instructions to any subagents.

Before reserving a physical device, read its use declaration and which hosts can reach it in
`qk devices status`. A `standing` grant permits taking it whenever it is free. For `ask` or a missing
grant, get the device owner's approval and agree on a window before reserving it. Wait for the window
to start, set `--release-by` to its end, and release the device by then. A reservation alone grants no
permission. See [Declared devices](doc/user_guide.md#declared-devices).

## Land and recover

When landing work, commit on your own branch and run `python3 scripts/qk land --wait --json` in the
background, following it to its result. Never push directly to `main`. Exit 0 means landed,
1 means refused or sent back, and 75 means held or still waiting at the limit. Exit 75 does not say
that the commit is queued: `queued` in the JSON result does.
Pieces that build on each other ride one gate: give each a branch holding the ones before it, land
them all in order without waiting, and follow them with `python3 scripts/qk queue wait ID ID --json`
([Changes that build on each other](doc/user_guide.md#changes-that-build-on-each-other)).
Stacking your own branches this way is allowed: the house rule below on building on the default branch
bars only somebody else's unlanded branch.
A commit the entry ahead holds is applied once, so queue a stacked branch at once. If that entry is
sent back, withdrawn or replaced, yours comes back too: rebase it, or land it again to include them.
Submit a change as soon as it is reviewed: do not wait for the entries ahead to land, or hold finished
pieces for a slow one, since another Mac can gate a stacked entry meanwhile. Confirm with
`python3 scripts/qk queue status` that it is queued. If it is refused as conflicting with an entry ahead
and not with `origin/main`, `land --wait` queues it by itself once that entry settles. Until then it is
not queued, and nothing lands it if the wait ends: run the same command again.

Name the issue a commit works on in its message so that GitHub acts on it when the commit lands.
Write `Closes #N` on a line of its own when the commit meets everything the issue's "done when" asks,
so that GitHub closes the issue as the queue pushes to `main`. Write `Refs #N` when work is left,
and say on the issue what remains. A reference such as `(OWNER/REPO#N)` in the subject
closes nothing, and the queue refuses a negated claim such as "does not fix #N", which GitHub would
still act on.

Interrupting the wait does not withdraw an entry that was queued. After interruption or settlement, retrieve its
record with `python3 scripts/qk queue result ID --json`; use this record for the verdict, failures
and artifact locations, since a terminal's last lines may omit them. To keep waiting, use
`python3 scripts/qk queue wait ID --json`, or repeat the same `land --wait --json` to follow the
existing entry. Omit `--json` for text output. A successful `queue result` exit confirms the lookup.
Check `state` and `terminal` in the result before submitting replacement work.
For complete log output, use `python3 scripts/qk queue logs ID --json` and continue with its
`nextCursor` through `--cursor CURSOR` while `hasMore` is true and `waitingForBytes` is false, then
stop: `nextCursor` is there even at the end. Retain each chunk; a terminal tail is not the full log.
While `terminal` is false, keep the cursor for a later read, not one at once
([Reading logs](doc/user_guide.md#reading-logs-without-losing-earlier-output)).
Use `queue status` and `queue doctor` to investigate holds; fix and resume a session's hold yourself,
and involve the owner when the hold says it requires the owner.

## Keep the repository tidy

Documentation goes in [the user guide](doc/user_guide.md) or [the developer guide](doc/developer_guide.md); add no other
document under `doc/`. Put evidence, such as measurements, qualification records, test counts and dated run results, on the
issue it belongs to and never in the repository, guides included: a guide says what holds now. Add no file or folder at the
top level when an existing folder can hold it. `tests/architecture/test_repository_layout.py` lists what is allowed;
extend its lists only when the owner approves.

## Stay in your repository and keep its evidence

Work in another repository is done by a session started there. A change spread across repositories runs
as one session per repository, in order; each lands its part and leaves the next a hand-over as a
comment on the work's issue or a message to its session. Never write hand-overs or findings to a
shared notes folder, even when the app's brief names one. Never create a worktree in, write in or
land in a repository this session was not started in, even if the brief asks; if it asks, say so
before starting.

`git worktree remove` deletes ignored files without warning, with or without `--force`. Run it by hand
only on a worktree proved to hold no ignored files except caches. Any other worktree goes through the
project's documented disposal plan, such as a closeout cleanup script, even when the owner said to
remove it, unless the owner named the files. Results, receipts, logs and captures under build folders
are evidence, not caches.

## Find the implementation

- `src/python/queuekeeper/cli.py`: command dispatch and lane execution.
- `src/python/queuekeeper/merge_queue.py`: submission, batching, workers and landing.
- `src/python/queuekeeper/agent_cli.py`, `agent_results.py`, `agent_logs.py` and `recovery.py`:
  structured results, resumable log reads and recovery commands.
- `src/python/queuekeeper/agent_setup.py` and `agent_hooks.py`: `qk agents` and the Claude Code hooks it installs.
- `src/python/queuekeeper/config.py` and `src/python/queuekeeper/queuekeeper.schema.json`: project settings;
  keep the parser and schema consistent.
- `src/python/queuekeeper/plugins.py`: plugin hooks. Keep platform behavior in its plugin;
  the core does not import plugins directly.
- `src/python/queuekeeper/visibility/`: the switch that turns visibility features on and off; each feature is a plugin.
- `plugins/visibility-dashboard/`: the web dashboard. `plugins/visibility-claude-pane/` and
  `plugins/visibility-codex-pane/` are the panes, and `plugins/sections/` is what all three show. Their scripts
  only draw: judgments go in the core and wording in the sections' or the dashboard's Python, never in a panel's JavaScript. See
  [Python decides, the page draws](doc/developer_guide.md#python-decides-the-page-draws).
- `plugins/`: separately packaged platform and visibility plugins; `queuekeeper-workspace.json` declares checkout composition.
- `tests/`: component suites, `integration/`, architecture checks, and `test_support/` fixtures. Follow neighboring tests' `host_isolation` setup.
- `doc/user_guide.md` and `doc/developer_guide.md`: the documentation, for users and for people changing Queuekeeper.

See [the merge queue](doc/developer_guide.md#the-merge-queue) for queue operation and [spelling](doc/developer_guide.md#spelling) for spelling.

<!-- queuekeeper:agents begin sha256=d25a44fc835c8f05 -- written by `qk agents setup`; `qk agents remove` takes it out -->
## Using Queuekeeper

**Landing**

- Never push to main. Commit on your own branch, then run `qk land --wait BRANCH` as a background command and follow it
  to its result. Run it from your own session's folder, even when the branch is checked out in another worktree such as
  a subagent's.
- Unlike other long runs, run `qk land --wait BRANCH` bare, with no `cd`, redirect or wrapper around it. The background
  command's output file and exit status already hold the result, and a permission rule that allows `qk land` matches
  only the bare command, leaving a compound one to Claude Code auto mode's classifier, which may refuse it.
- Exit 0 means landed, 1 means it came back with a reason, and 75 means the queue is held or the wait reached its limit.
- Your branch is in the queue only once the output says `queued ID` or `ID already holds`. It then stays queued if the
  wait ends at 75 or is interrupted: follow it with `qk queue wait ID`, or run the same `qk land --wait BRANCH` again,
  which follows the entry already queued.
- While the output says that your commit `is not queued`, as it does while it waits for conflicting entries ahead,
  nothing lands it. If the wait ends there, run the same command again, and never report the branch as queued.
- When a landing comes back with a conflict, settle it by rebasing your own commits onto `origin/main`, not by merging
  main into the branch.
- A commit that removes tests carries a trailer `Tests-Removed: LANE`, beside its other trailers, for each lane that
  then runs fewer tests, or the queue sends the branch back. A gate that runs those lanes needs none of its own.

**Tests and builds**

- Run tests and builds with `qk run LANE` or `qk admit -- COMMAND`, never bare, so that they wait their turn on the
  shared Macs. Run unittest suites with `qk unittest`, never `python3 -m unittest`.
- Add `--here` only when this session uses the products on this Mac afterwards or the command works on large local
  files, since it waits for this Mac alone and delays all other work here. For any other reason to stay, do what
  https://github.com/vocaro/queuekeeper/blob/main/doc/user_guide.md#keeping-work-on-this-mac says.
- Send a long run's output to a file, never through `tail` or `head`, and trim when reading it. `qk progress` says how
  far a run has got.
- Never poll for a run in a `sleep` loop: a background command reports when it ends.
- Do not commit, switch branch or otherwise move HEAD in a checkout while a `qk run` is running in it: a run on this
  Mac then ends unmeasured (exit 3). Commit first, or hold the commit until the run reports.

**Simulators**

- Take every simulator from this project's pool, also for a quick check by hand:
  `qk admit --here -- qk apple simulator-pool take --device TYPE --runtime RUNTIME` prints its UDID, and
  `qk apple simulator-pool release UDID` gives it back when you are done. `qk apple simulator-tests` takes its own.
- Never create or clone a simulator yourself, and never use one of another project, another session or Xcode's defaults.
- Give the UDID that `take` printed to every tool that drives a simulator, one from an MCP server included, before it
  attaches to a device or picks one itself; never a name or `booted`.
<!-- queuekeeper:agents end -->

<!-- house-rules begin sha256=a3ccf113a4d843a0 -- generated, do not edit -->
## House rules

**Working**

- Before testing or landing, read `AGENTS.md` on the current default branch. A worktree can
  predate its rules.
- Work in a branch or worktree of your own, in this repository only. Build on the default branch,
  never on somebody else's unlanded branch.
- Preserve other people's and sessions' files, commits and processes. Stage explicit paths,
  never `git add .`, `git add -A` or `git commit -a`.
- Keep unrelated formatting out of a change, and land a move or rename by itself. Resolve a conflict
  hunk by hunk, never by taking one side's whole file.
- When a hook, permission or guard refuses an action, report the refusal. Do not reach the same
  result another way. A sandbox denial is not a refusal: request approval for that exact command
  through the tool's own approval path. If that request is denied, stop and report it.
- Carry an issue through to landing. Decide routine matters yourself, and ask a maintainer before
  reversing a recorded decision, accepting a known gap or adding what the issue does not ask for.
- Before building a reusable mechanism, look for a maintained open-source one. Keep the license and
  notice of any code you copy.
- Before doing a tool's job by hand, or saying it cannot do something, read its `--help`.
- An agent you brief may not see these rules. Put the ones it needs in its brief. One that rewrites
  text adds no fact its source lacks and no command it has not run.

**Testing**

- Run the smallest relevant tests first. Find them by searching the tests for the names, messages and
  old values you changed, and check that the run executed the tests you meant.
- Prove that a new regression test fails without its fix. Report failed, skipped and unmeasured
  results as what they are, never as passes.
- A test that fails on your branch and passes on the default branch is yours until shown otherwise.
  File an issue for a flaky test, even when a rerun passes.
- Take expected results from standards, independent implementations or recorded decisions, not from
  what the code happens to do. Never weaken a test, or shrink what is tested, to get a pass or to
  fit the machine.
- Test a check that reads outside output, such as a web page or an API response, on a captured copy of
  the real thing, not only on fixtures you wrote.
- Give every test run and every wait a time limit.
- Automate tests, and say what automation could not reach.

**Issues and evidence**

- Before starting on an issue, read all of it and look for somebody already working on it. Then
  comment with your branch.
- Record results on the issue: the commit on the default branch, what ran, the counts and what is
  unverified. Mark a cause you have not checked as inferred, and never rewrite an old result.
- Close an issue only when the default branch meets each of its acceptance criteria.
- Write `owner/repo#N` for an issue in another repository; a bare `#N` links to this one. Attach images
  to the issue, never commit them only to show them.
- Keep private data, device identities, machine names and personal paths out of files and issues.

**Writing**

- Give the reason itself in a comment or document. Do not cite a private repository, issue or
  path that a reader of this repository cannot open.
- Documents and the README say how things are now, not how they changed.
- Write an invisible character by its name or code point, never as itself: tests and
  diffs do not show it.
<!-- house-rules end -->
