# Changelog

User-facing changes to Queuekeeper are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

- Work sent to a farm Mac keeps its Python bytecode in `~/Library/Caches/queuekeeper/bytecode` on that Mac (`PYTHONPYCACHEPREFIX`) instead of running with `PYTHONDONTWRITEBYTECODE=1`, so each `qk` it starts no longer compiles every module again (about 0.5 s of 0.6 s) and the checkout still gains no `__pycache__`. A `PYTHONDONTWRITEBYTECODE` in the farm Mac's environment no longer applies to that work, and a `PYTHONPYCACHEPREFIX` there is kept. Deleting the cache loses nothing.
- `qk devices run` on an Android phone no longer counts a silent `notification_alert` (buzz, beep and blink all 0) or the system's automatic group summary (`AUTOGROUP_SUMMARY`) as a notification that reached the run. A Redmi 14C on Android 16 logged both for a notification that Do Not Disturb kept silent, so a notification posted by the run's own app made the run unmeasured, and one posted notification counted twice (vocaro/queuekeeper#243).
- The dashboard no longer lists a registered repository whose folder has lost its Git directory (a `.git/queuekeeper-queue` with no `.git/HEAD`, as a temporary folder's cleanup leaves), so `qk serve` stops reporting it as one that cannot be read; the entry stays in `dashboard-repositories.json` and is listed again if the checkout returns. A queue's events no longer add a project in a session's scratchpad (`/tmp/claude-*`) to the registry; `qk serve` started in or given one still lists it (vocaro/queuekeeper#497).
- `qk device-pass --device` takes any key in the device record, as `qk devices` does, so a second Android phone's key such as `"AndroidPhone 2"` is no longer refused as an invalid choice. A key the record holds no device for, such as a mistyped one, is refused with exit 2 before any device is taken, naming the keys the record holds (vocaro/queuekeeper#495).
- A foreground lease that a run left uncertain or orphaned no longer waits for someone to check the Mac and run `qk devices recover` (vocaro/queuekeeper#496). The run's own guard now restores VoiceOver over a session's unverified restoration and releases; it used to refuse and leave the lease uncertain with VoiceOver on. Once the run's process is gone, the next foreground run on that Mac recovers the lease first. It proves the run's work stopped: its process ended, none of its recorded processes runs, and no process carries its `QUEUEKEEPER_DEVICE_OWNER`. It then puts VoiceOver back to the original the run recorded and watches it hold, quits the apps the run opened, and releases with the evidence in the entry's `recovery` and `automaticRecovery`. A waiter keeps waiting while an uncertain holder's process still runs. Each VoiceOver transition is watched for the larger of its load-stretched 5 s and three times the slowest of the last 50 measured on that Mac, at most 120 s; measurements go to `voiceover-transitions.jsonl` beside the device record. Attended recovery remains for what cannot be proven or put back, and the refusal and `qk remote foreground` say why.
- `qk queue health` and the dashboard label a problem "Needs you" rather than "Stuck" when nothing is waiting or being tested, such as an iPad declared always reachable that no Mac reaches while the queue is idle. The verdict stays `stuck` and the exit status is unchanged.
- The queue's health has a `summary` beside its `sentence`: one short plain sentence, such as "IPad can't be reached.", that the dashboard's Now verdict shows, where it showed the whole sentence with each device's times and each Mac's reasons. Each sign's short form now names the device or Mac in a few words, and the every-repository verdict uses them, with "Can't tell:" for what could not be checked. The Farm tab's device card is titled Devices, since it lists Android phones too. On Trends, Lane runs and Gate duration are shown at once; only Lane timing is folded. In the Queues picture, a block's subject wraps onto as many lines as the block has room for, a column is up to 420 points wide, and a landing's age reads in hours or days past an hour.
- The dashboard's verdict names a repository it cannot read in a few words ("proj cannot be read."), where it quoted the failed Git command and its error; Needs attention has a row for each, with a short reason such as "Its folder is no longer a Git checkout." and the whole error under Why. On Now, the Queues picture gives no column to an idle queue, and names the idle ones on a line below, where idle queues shared one column whose landings, from many repositories, read as one queue's; when every queue is idle, it says so and lists the last five landings, each with its repository.
- The dashboard is simpler, to answer what each queue is doing, whether it is healthy and when each entry lands (vocaro/queuekeeper#429). **Now** drops the day's number tiles and the Flow map, and adds a **Queues** picture: each repository's queue as a column over `main`, the entry being tested at the bottom, those waiting stacked on top with when each may land, and the last five that landed or came back below `main`, with how many more settled today. Its verdict shows only the signs that are not fine, a flaky test in Needs attention is one line after the rest, and the lists are **Testing now**, a card for each run with the entries it tests, and **Waiting**, in order with when each may land; a landing time that cannot be told says why in a few words, such as "time unknown: bisect under way". **Farm** opens with the Flow map, shows a Mac's load, memory and screen only when they hold work back, folds a Mac's largest processes, and drops the work IDs, the load chart and the hour's slot chart. **Trends** drops the passing-gates strip and the landing heatmap, and folds lane runs and timing under Details. In the Now tab's JSON (`qk dashboard now --json`), the lists are headed Testing now and Waiting, a fine sign has `quiet`, a gate has `shows`, and a row whose landing is unknown has `landingBrief`. The README's pictures come in light and dark, as the dashboard does by the browser's setting; `tools/dashboard-screenshots.py` takes both, and the Farm tab is the moving one, `assets/dashboard-farm.svg`.
- `qk devices run` on an Android phone returns 3, unmeasured, when the command's output shows Gradle's connected-test runner failed on the device (`AndroidTestRunner failed on SERIAL`), where Android Gradle Plugin 9.5 ended the build in success with no test run and `qk devices run` returned 0. This happened on a Xiaomi 14T that refused the app's install. An adb command that fails now keeps the start of a long answer as well as its end, so a Xiaomi phone's `Permission denial, must have one of: [android.permission.WRITE_SECURE_SETTINGS]` is no longer cut off. The Android plugin's README says what its physical-device paths did on that phone, and what a Xiaomi phone needs switched on in Developer options (vocaro/queuekeeper#243).
- The merge queue's worker asks Git once per process whether `origin/main` already holds an entry, for each base commit and entry tip, where it asked again each time a bisect or a probe put the same entry on the same base. Each answer cost 5 to 8 Git calls; an answer Git could not give in full is asked again (vocaro/queuekeeper#257).
- A gate that is one `qk unittest` lane can run only the test classes a batch's changes reach, by a map of the repository functions each class entered. A lane opts in with `"testMap": true` (or `{"maxCommits": N}`, 40 by default) on `main`; a whole passing `qk run` of it then records the map with the new `qk unittest --record-map FILE`, in child Python processes too, and keeps it by commit under `queuekeeper/test-maps/` in the Git directory. The gate runs the classes that entered a changed function, every importer of a module whose top level changed, and the classes that read a changed file, and runs the whole lane when the map is missing, too old or cannot attribute a path. It lands as a `partialGate` with a `tests` entry, so the full run on `main` covers it; `qk queue status`, `qk queue result --json` and the lane's receipt (`testSelection`) name how many classes ran and why the others did not. Nothing changes for a lane without `testMap` (vocaro/queuekeeper#378).
- `qk doctor` now reads each Mac's default Xcode and simulator runtimes through the Apple plugin's own host program, not the core's, through a new `plugins.HOST_INVENTORY_READS` hook; the report's `local` and `remote` records carry the same fields. A core with the hook needs the matching Apple plugin to report them, and an older core still reports them itself (vocaro/queuekeeper#156).
- `qk emulator-pool extend --avd NAME` (or `--serial SERIAL`, `--hold MINUTES`) moves a held member's expected release, as `qk simulator-pool extend` does, and `qk emulator-pool take` and `release` write the same hold log lines (`simulator-holds.jsonl`) that the simulator pool writes.
- The dashboard's Claude pane says "landing time unknown: REASON" for an entry whose landing estimate is unknown, where it said "lands unknown: REASON". A known estimate still reads "lands about TIME" (vocaro/queuekeeper#471).
- A landing estimate's low end is now the 25th percentile, not the median, of the last 20 passing rounds of the same workload on the same Mac, so that "earliest" is a time about three rounds in four do not beat. On the queue's own journal, 43% of rounds had beaten the median low end and 25% beat the new one; the range is wider, about four times its low end, and its high end (the p90) is unchanged. `qk queue status`, `qk land --wait` and `qk queue wait` say it as before, and `landingEstimate.low` in the JSON is the new low end.
- The queue journals each landing estimate it shows as an `entry.estimated` event, when an entry's estimate is first shown and when it changes, and `qk queue estimates [--since WHEN] [--json]` compares them with the landings: the share that landed before the low end, inside the range and after the high end, and the first estimates that were unknown, by reason. `tools/landing-backtest.py` reruns the backtest that chose the low end.
- The SessionStart hook adds one line when the project's `qk agents` rule block in `AGENTS.md` or `CLAUDE.md` is intact but is not the rule this Queuekeeper writes, naming `qk agents setup`. It tells the session not to run `setup` itself but to mention it to the owner, so that every session does not refresh at once. An edited block gets no line. `qk agents check` still exits 0 for such a block (vocaro/queuekeeper#485).
- `qk timing show` and `qk timing runs LANE` take `--all-macs`, or `--host NAME` for one Mac, to list the passing runs and baselines of this Mac and each Mac of the farm as `qk doctor` reads them, so a timeout can be sized against the slowest Mac without a script. A Mac that cannot be reached is named with the reason. A run of a lane on this Mac now records its command's time as `workSeconds` in its receipt, and as `result.phases.work` in the receipt kept by commit, as a run sent to another Mac does (vocaro/queuekeeper#478).
- `qk app run --iphone` and `--ipad` no longer silence the device they take. They used to silence it and restore about 2 seconds later, before the launch, and could not see the restore shortcut finish, which could leave Do Not Disturb on. Nothing is silenced for the run now, and the app is no longer launched a second time about 8 seconds after its launch, which only made up for a restore shortcut's Go to Home Screen, so each run ends about 8 seconds sooner (vocaro/queuekeeper#486).
- `qk doctor` also warns when a lane's declared `timeout` is more than three times the longest of its last 20 passing runs on a Mac, on the same terms as the warning for under twice (at least five passing runs there since the lane's history was last marked stale), names the Mac and gives the timeout the sizing rule would set. The user guide's "Time limits and the gate's budget" now gives that rule: double the slowest recent run, round up to the minute or to 5 minutes, and keep a timeout from 2 to 3 times that run.
- The rule `qk agents setup` writes for a project that lands through the merge queue now says to run `qk land --wait` with no redirect or wrapper, in place of the `qk land --wait > log 2>&1; …` wrapper, which a permission rule such as Claude Code's `Bash(qk land *)` does not match, so that an approved land could be refused. Run `qk agents setup` again to update a project's block.
- `qk agents setup` and `qk agents check` warn, with file and line, of an instruction outside the Queuekeeper block that tells agents what the rule forbids: `python3 -m unittest`, bare `swift test` or `xcodebuild`, pushing to main, a `sleep` polling loop, or a run piped through `tail` or `head`. They never edit the file or change the exit status.
- `qk agents setup` and `qk agents check` also warn of those commands in the project's root `README.md` (any case), reading only its fenced code blocks and inline code spans, never writing the rule into it.
- `tools/release.py publish` drafts a release's notes with the changelog section's subheadings one level below `Summary`, and names the commit list `Commits since vPREVIOUS`, so no heading repeats a changelog section's name.
- Every time estimate is now said to the nearest whole minute, a tie rounding down, and a range whose ends round to the same minute is said once. This covers the dashboard's gate tiles, progress ring and tooltip, the Claude pane's progress label, the "taking longer than usual" warning and the baseline lines (`usually A–B over N passing runs on that Mac`), `qk timing show`, landing estimates in `qk queue status`, `qk land --wait` and `qk queue wait` with their heartbeats, and admission's deadline warning. `(usually 11m30s–12m05s, 2m05s over)` reads `(usually 12m, 2m over)`, and `Usually 4m 10s–6m 40s (7:37 AM) · 1m 0s over` reads `Usually 4m–7m (7:37 AM) · 1m over`. An estimate under 30 seconds is `<1m`, an hour or more reads `1h 5m`, and "over" is said, and the ring turns amber, only once the run is a whole minute past the range. Measured times, such as a run's elapsed time, `qk progress` and receipts, keep their seconds, and so do `--json` fields.
- `queuekeeper_apple.simulators.speech.hold_mute` returns a `MuteHold` named tuple, `seconds`, `unmuted` and `published`, in the order it returned them, so code that unpacks three values keeps working and new code can read the fields by name. It returned two values before 76baa0c9b added the third, which broke a caller that unpacked two and whose tests stubbed the old shape (vocaro/queuekeeper#479).
- `queuekeeper_apple.simulators.matrix.bundle_results` now returns a `BundleResults` named tuple (`executed`, `skipped`, `unmeasured`) and `queuekeeper_apple.voiceover.guard.run_again` a `Ran` (`status`, `transcript`, `stopped`), as `hold_mute` returns a `MuteHold`, in the order they returned them, so code that unpacks them keeps working. The user guide now says to build a stubbed Queuekeeper function's result with the type it exports, never a bare tuple, so a renamed or removed field fails your own tests (vocaro/queuekeeper#479).
- `qk remote admit -- qk ...` runs a leading `qk` on the other Mac as the Queuekeeper toolkit sent with the command, so the Mac needs no `qk` on its PATH; before, it failed there with `Command did not start: No such file or directory: 'qk'`. `qk doctor` notes a farm Mac that has no `qk` on its login PATH (`python3 tools/install-checkout.py` in its checkout adds one).

## 2.0.0 - 2026-12-07

### Breaking changes

- JSON fields that held a median expected time are renamed, with no aliases; a script reading the old names gets nothing. In `qk dashboard now --json` and the Queue panel's data, a round's `medianGateSeconds` is `usualGateSeconds`, `{low, high}`. A gate tile's `bar.usual` is `bar.low` and `bar.high`, and `bar.text` is a list of strings and times, not a string. A lane's live timing record, its receipt's `timing` summary and a dispatch's timing state name `medianSeconds` and `p90Seconds` as `usualLowSeconds` and `usualHighSeconds`.
- `qk land` exits 1, not 2, for a branch whose own commits conflict with `origin/main`.
- `qk disk` and `qk remote prune-results` remove a passing run's results once a later commit's results for the same lane are kept, not after 10 commits and 14 days, so `qk results history` sees fewer passing runs.

### Changes

- An expected time is no longer called a "median". A gate's tile on the dashboard's Now tab, its progress ring and tooltip, the Claude pane's progress label and `qk`'s lane timing say what the gate **usually** takes, from the median to the nearest-rank p90 of its recent passing runs: `Usually 4m 10s–6m 40s (10:47 AM)`, with the clock time its high end is reached. Past the high end the same text adds how far over it is (`· 1m 0s over`), and the bar and ring turn amber only then, not at the median; the ring's tick and percentage are measured against the high end. A lane's late warning reads `gate is taking longer than usual (usually 11m30s–12m05s, 2m05s over)`, and the baseline lines and `qk timing show` say `usually A–B over N passing runs on that Mac` in place of `median A, p90 B`. The History tab's "Median gate" and the `budgetMinutes` warnings still say median, as they report one. Renamed with no aliases: a gate tile's `bar.usual` is `bar.low` and `bar.high` (seconds), and its `bar.text` is now a text of strings and times, not a string; a round's `medianGateSeconds` in the Queue panel's data and `qk dashboard now --json` is `usualGateSeconds`, `{low, high}`; and a lane's live timing record, its receipt's `timing` summary and a dispatch's timing state name `medianSeconds` and `p90Seconds` as `usualLowSeconds` and `usualHighSeconds`. The Overview's trend gains `p90GateSeconds` beside `medianGateSeconds`, which stays a median.
- A request waiting behind a whole-host lane no longer warns that the lane may hold the host until its time limit when the lane's recent passing runs say it ends sooner. With enough such runs the warning judges by their p90 from the lane's admission, says the limit is only the worst case, and appears only when that usual time passes the request's deadline; a lane without them, or past its p90, is judged by its limit as before. The request keeps waiting to its deadline either way.
- `qk land` refuses at once, queuing nothing, an entry that removes a lane that `origin/main`'s `queue.preflight` lists, and says to land the `queue.preflight` change first with the lane kept, then delete the lane in a second landing; before, the round failed it with `No configured lane`. A note that a preflight lane could not be checked now carries the same advice when the entry drops or changes the lane.
- Claude Code's guard, which `qk agents setup --guard` installs, refuses a `while` or `until` loop that runs `sleep` while it polls for a Queuekeeper run (`pgrep`, `ps` or `grep` naming `qk` or `queuekeeper`) or for a background command's output file, and points the agent to `qk queue wait ID`, `qk progress` and the notice a background command gives when it ends. Such loops could match another session's run and keep running for hours. The agent rule now says not to poll for a run; run `qk agents setup` again to update it. Set `QUEUEKEEPER_GUARD=off` to turn the guard off.
- Rerunning a lane at one commit no longer removes its oldest attempts past 20. Every attempt's receipt stays, and its results go only by the `qk disk` rule below.
- A failed `qk admit` run on another Mac, a bare `qk unittest` placed there included, says where it ran and gives `qk admit --here -- COMMAND` to run it on this Mac. When its output says an executable such as `quarto` was not found and this Mac has it, the run gives no verdict (`no verdict: MAC lacks `quarto``) and a command you started runs again on this Mac; a queue worker's gate exits 78 instead. Any other failure stands.
- `qk disk` and `qk remote prune-results` no longer keep lane results by a lane's newest 10 commits and 14 days. A passing run's results go once a later commit's results for the same lane are kept and the process that kept them has ended; a failed or unmeasured run's stay, and receipts are never removed. Results kept by earlier versions name no process, so they stay until you remove them. After pruning, `qk results history` sees fewer passing runs and overstates failure rates, so it now ends with how many of the lane's runs it can no longer count because their kept results are gone.
- `qk queue status`, the `qk land --wait` and `qk queue wait` heartbeats and `qk admissions now` say when this Mac slept during a gate, round or hold, as `qk progress` does (`running 2h46m (29m awake: this Mac slept 2h17m of it)`); their `--json` adds `sleptSeconds` beside `began` and `heldSeconds`, and `batch.passed` events and admission `ended` log lines carry it once the run is over. The user guide now asks that the Mac running the worker stay on power and awake, noting that a closed lid still sleeps.
- A top-level `labels` in `queuekeeper.json` lists host labels that every admitted lane, `qk admit` and bare runner such as `qk unittest` in the project needs of its Mac, so commands no lane selects, such as a render run by hand, are placed too. A lane's own `labels` and a `--label` add to them. The admission line says the labels come from the project. A project without it places as before.
- `qk admissions now` lists a lane the merge queue's worker started as from the merge queue, naming its round and entries, in text and in the `queue` field of the JSON `origin`, on the Mac that runs it and on another that a dispatch sent it to.
- A full run of `main` that fails a lane runs that lane again on the same commit before searching the owed landings. A pass is recorded as an intermittent failure in `qk queue status` and the queue's events, with no search and no hold; a search that finds every landing passing says in its hold that the failure looks intermittent.
- `qk doctor`, `qk remote setup` and a lane that exits 70 on an unpinned sibling now name a `~/Development/FOLDER` that has no `.git`, as moved evidence can leave, and say how to make it a checkout while keeping its contents.
- `qk land` refuses a branch whose own commits conflict with `origin/main`, though its merges only refreshed it from main, with exit 1 and a rebase command naming the files and lines in conflict, not exit 2. The agent rule `qk agents setup` writes now says to settle a conflict by rebasing onto `origin/main` and to keep `qk`'s own exit status when wrapping `qk land` for a log; run `qk agents setup` again to update it.
- A local `qk run` whose tracked files changed during it names only the files that changed during the run, including one whose change was undone, not every file with uncommitted changes; the receipt's `checkoutChanged.files` lists the same.
- A bare `qk unittest` takes the `labels` and `here` of the lanes that select its tests, and says why, so a project's tests that need a toolchain on one Mac no longer run on a Mac without it.
- `qk admissions` lists the lanes a merge queue worker runs as the queue's, not as the agent session whose `qk land` started the worker, so that session's closeout no longer waits on them.
- The user guide shows how to recover a replaced commit by its kept ref from a fresh clone.
- Android `qk emulator-pool reap --dry-run` shows last-use evidence for recently released members inside the retention window.
- Install the Claude pane from Queuekeeper's current-copy link when following `main`.
- Remote reconnect messages distinguish a lost connection from a confirmed remote stop.
- `qk devices run` warns when a reservation's notifications were already restored.
- `qk devices take` accepts any recorded physical-device key, including names with spaces.
- Claude Code's push guard follows the target checkout's integration rules in its refusal advice.
- Apply a standalone lane’s test-count history when it runs inside a gate on another Mac.
- If `simctl boot` rejects a reset pool member with an invalid-argument error, the take log
  shows the member and template runtimes and the build the template was warmed on.
- Use `qk simulator-pool release UDID --reclaim` to discard simulator data at release while keeping its UDID.
- Use `qk admit --json` to read a structured admission timeout with the wait limit and blocker.
- `qk app run --iphone` and `--ipad` request notification restoration before installing the app, and bring it to the front again about 8 seconds after it launches, so the restore shortcut's Go to Home Screen no longer leaves the Home Screen in front. A failed launch still leaves notifications restored.
- Release summaries now start in this changelog and ship with the tagged source.
- The user guide shows how to diagnose a gate waiting for a screen and when it keeps its admission place.
- A batch whose lane waits for an unlocked screen no longer holds back an entry behind it whose lanes need no screen and whose paths the batch does not change: that entry is gated and lands first.
- `qk queue doctor` suggests declaring `"unlockedScreen"` on a lane that a locked screen left unmeasured twice in 14 days and that says neither value.
- Admission's deadline warning shows how long the blocker has held the host and its usual lane time when measured.
- Automatically dispatched and nested `qk run` lanes check required host labels before starting their commands.
- Remote dispatch startup checks only the recorded processes when pruning a checkout's old launch records.

## 1.2.0 - 2026-11-28

### Changed

- Install from a release tag and update by fetching tags and checking out a newer one. A tagged
  Queuekeeper checkout keeps project queues on that release. Use `main` to follow development.
- The default `release.maxCommits` is now chosen by Queuekeeper. Set it explicitly if your
  project relied on the old default of 100. Use `release.maxDays` and `release.limits` to
  tune the limits.

### Added

- Projects can use `direct-main`, `pull-request` or `pull-request-queue` integration. With
  `pull-request`, `qk pr check` tests a pull request merged with the base and posts lane statuses.
  With `pull-request-queue`, a person labels a pull request to approve it for the merge queue.
  The queue tests it with earlier entries and merges it on a pass. Both pull-request modes
  require a GitHub origin and a signed-in `gh`.
- `qk agents setup` writes guidance for the project's integration mode. The guard reserves
  merging and applying the queue label for a person, and recognizes a chained `git switch`.
- The setup guide covers how an agent can identify a project's current integration and help
  its owner choose a mode.
- A lane can set `targetMinutes` and warn when it exceeds that target.
- `qk disk` adapts idle limits to available space, measures space freed by `--delete`,
  and lists retained pull-request checkouts.
- `qk devices status --owner NAME` and `--mine` filter reservations by owner.

### Known limits

- Automatic pull-request checks and queuing of labeled pull requests need a signed queue
  launcher and an Apple signing identity. For manual operation, use `qk pr check --open`
  or `qk pr queue`.
- Farms with more than one other Mac have only been exercised with test stand-ins.
  Android physical-device paths have yet to be verified on a phone.

## 1.1.0 - 2026-11-25

### Changed

- A project can use Queuekeeper without a copy of `scripts/qk`. A lane's bare `qk` uses its
  selected checkout, and app keep and the MCP server work without a project launcher.
- The signed queue launcher starts its worker from the queue's clean toolkit copy. Run
  `qk queue launcher-plist` to remake an installed LaunchAgent. Use `qk queue doctor`
  to see which LaunchAgent is loaded.
- Declared quick checks can run without admission beside whole-host work. Placement selects
  a Mac that reaches a lane's declared devices, and doctor warns about offline device requirements.
- An explicit `--project` selects that project's plugins even when given through a launcher.

### Added

- `qk queue status` estimates each entry's landing time using comparable past rounds.
- `qk progress` recognizes a Mac across network changes and reports sleep time.
- The Android emulator pool can remove idle members when retention is explicitly enabled.
- Release tooling checks and bumps package versions and prepares publication.

## 1.0.0 - 2026-11-22

### Added

- Queuekeeper batches agent commits submitted with `qk land`, tests them, and publishes
  passing changes. Gates can run on one Mac or across a farm over SSH.
- Follow landings through the CLI, dashboard or MCP server.
- Optional plugins cover Apple and Android builds, Unity, and visibility features.
