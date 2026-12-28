<p align="center">
  <img src="assets/banner.svg" alt="Queuekeeper" width="100%">
</p>

Queuekeeper is a local merge queue and build coordinator for one developer working with AI coding
agents. Like traditional merge queues, it shortens development time by batching changes and running
them through the expensive test suites once, pushing to `main` only what passed. Unlike other merge queues, however, it understands how to manage local tools and devices efficiently, making it ideal for mobile app and video game developers.

https://github.com/user-attachments/assets/82de4721-3cc8-42db-9d78-40847ad809f2

## Why another merge queue?

When several agents work in parallel, their builds and tests can still compete for the same Mac,
editor or test device. Queuekeeper lets you give agents work across one or more projects without
having to schedule each run yourself.

- **Give each run its turn.** Queuekeeper starts jobs as build capacity opens up, including jobs
  that require local development platforms like Xcode, Android Studio, or Unity. It can also reserve a
  physical phone or tablet for one agent at a time and give a macOS UI test exclusive use of a Mac's
  desktop.
- **Reuse simulator setup.** Xcode simulator and Android emulator pools give each run its own
  instance and reuse state from a template that has already completed its first boot. Agents can
  get to testing sooner without setting up a fresh simulator or emulator each time.
- **Let agents follow their own work.** Agents can start builds, run tests and submit commits
  without prompts. Queuekeeper reports what passed, which tests failed, or when a machine problem
  prevented a verdict, with next steps the agent can act on.
- **Run on your own Macs.** One Mac is enough to start. Add more when you need more capacity, and
  Queuekeeper automatically distributes jobs across Macs that can run them and have room.

[Related tools](doc/related_tools.md) compares Queuekeeper feature by feature with other merge
queues, including other local queues for AI agents, and says where they are the better choice.

<p align="center">
  <img src="assets/overview.svg" alt="You direct AI agents, each in a worktree of one of your projects. They land commits with qk land and get verdicts back, and run builds and tests with qk run. Inside Queuekeeper, preflight checks refuse bad entries in seconds, each project's merge queue batches and tests entries, admission and placement share every Mac's slots, and plugins drive the platform tools. It runs lanes on your build farm of Macs, simulators, emulators, editors and phones, pushes only what passed to main of each project, and shows you its state on the dashboard and in notifications." width="100%">
</p>

See the [changelog](CHANGELOG.md) for changes by release.

## Getting started

Queuekeeper needs macOS, Python 3.14 or newer and Git. Each project needs an `origin` remote it can
push to without a prompt. Start with one Mac and [add more](doc/user_guide.md#add-another-mac)
later if builds need it. You can do each step below yourself, following the
[user guide](doc/user_guide.md#set-up), or ask an agent to do it. An agent setting it up starts
with [If an agent sets this up](doc/user_guide.md#if-an-agent-sets-this-up), which says how to
tell whether the project should keep its pull requests.

1. **Install once per Mac.** Clone this repository into `~/Development/queuekeeper`, check out the
   [latest release](https://github.com/vocaro/queuekeeper/releases/latest)'s tag and run
   `python3 tools/install-checkout.py`. Keep the checkout. The installed `qk` command and each
   project's merge queue run that release until you [update it](doc/user_guide.md#install).
   Releases after v2.0.0 can be [installed with Homebrew](doc/user_guide.md#install-with-homebrew)
   instead, with no checkout to keep.
   If [project scripts import Queuekeeper](doc/user_guide.md#project-scripts-that-import-queuekeeper)
   with another Python, set up that Python's imports separately.
2. **Configure each project.** Add a `queuekeeper.json` whose gate runs the project's checks, enable
   the [plugins](#plugins) it needs, and resolve what `qk doctor` reports. A project that keeps
   pull requests sets `"integration": "pull-request"`, or `"pull-request-queue"` to have the merge
   queue land them ([details](doc/user_guide.md#pull-requests-or-the-merge-queue)).
   Each project keeps its own
   gate and queue while sharing the Mac's capacity.
3. **Teach your agents.** Run `qk agents setup --guard` in each project. It writes the
   [agent instructions](doc/user_guide.md#tell-your-agents) into `AGENTS.md` or `CLAUDE.md`, so agents
   land work with `qk land --wait` instead of pushing to `main` and run builds and tests through
   `qk run` or `qk admit`, and adds Claude Code hooks that report entries that came back when a
   session starts and refuse pushes to `main`. In a pull-request project the instructions tell
   agents to open a pull request instead. Installing `qk` alone does not change how agents work.
4. **Land the setup.** Commit the configuration and agent instructions on a branch, then run
   `qk land --wait` and follow it to its result, or merge them through a pull request in a
   pull-request project. The first landing uses the checks in the setup
   commit and creates `main` if the remote has none. Later landings use `main`'s queue policy
   ([details](doc/user_guide.md#a-projects-first-landing)).
5. **Follow the work** in the [dashboard, Claude pane, or Codex pane](#dashboards), through
   [notifications](doc/user_guide.md#the-notify-feature), or with `qk queue status`.

## Project configuration

`queuekeeper.json` is a project’s Queuekeeper configuration file. It lives at the root of a
repository and defines the project’s plugins, named checks called *lanes*, and the lanes the merge
queue runs.

In this iOS example, `queue.preflight` runs a quick lint check before an entry joins the queue.
`queue.lanes` names the two checks a batch must pass before landing a code change. The `gate` lane
runs unit tests, and `ui-smoke` runs a small set of UI tests for critical flows on an iPhone
simulator. Each lane’s timeout is in seconds.

Each run of `qk apple simulator-tests` takes its own iPhone simulator from the project’s
[simulator pool](doc/user_guide.md#the-simulator-pool), which `simulatorPool` names, and releases it
when the run ends. Listing the Apple plugin alone reserves no simulator: a lane that runs
`xcodebuild` itself waits for its turn, then uses whichever simulator its `-destination` names.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "MyApp",
  "plugins": ["queuekeeper_apple"],
  "simulatorPool": "MyApp",
  "lanes": {
    "lint": {
      "command": ["scripts/lint.sh"],
      "timeout": 30
    },
    "gate": {
      "command": [
        "qk", "apple", "simulator-tests",
        "--xcode-project", "MyApp.xcodeproj",
        "--scheme", "MyApp",
        "--runtime", "iOS-27-0",
        "--device", "iPhone-17-Pro",
        "--", "-only-testing:MyAppTests"
      ],
      "timeout": 1800
    },
    "ui-smoke": {
      "command": [
        "qk", "apple", "simulator-tests",
        "--xcode-project", "MyApp.xcodeproj",
        "--scheme", "MyApp",
        "--runtime", "iOS-27-0",
        "--device", "iPhone-17-Pro",
        "--", "-only-testing:MyAppUITests/SmokeTests"
      ],
      "timeout": 900
    }
  },
  "queue": {
    "preflight": ["lint"],
    "lanes": ["gate", "ui-smoke"]
  }
}
```

The `$comment` line tells people who find the file in your repository what it is for. Releases through
v2.0.0 refuse it, so leave it out there.

An agent can set up `queuekeeper.json` for you using the build and test commands your project
already runs.

For more details, see the [project configuration guide](doc/user_guide.md#configure-a-project).

## Dashboards

Queuekeeper shows the queues and the build farm on the web and in panes beside the chat in Claude and Codex.

### Web dashboard

The dashboard is a web page of the queue and the build farm, served from your own Mac. It shows
every project whose queue has run since the dashboard was turned on, all at once, and redraws itself
as the queues change. The picker in its header narrows any tab to one project.

```sh
qk features enable dashboard
qk dashboard
```

Try the dashboard with fictional queues and Macs, directly from a Queuekeeper checkout, using
`python3 tools/dashboard-screenshots.py --demo --open`. Press Ctrl-C to stop the demo.

**Now** answers three questions: is the queue healthy, what is it doing, and when will each entry land.
It shows one verdict on every queue, what needs attention, and a **Queues** picture: each project's queue
as a column, the entry being tested at the bottom, the ones waiting stacked on top with when each may land,
and what landed or came back below main. Under it, **Testing now** shows each run with how far it has gone,
and **Waiting** lists what comes next, in order, with when each may land. New arrivals tested on top of the
current batch are labeled **Testing ahead**.

For an [isolated lane](doc/user_guide.md#requiring-a-clean-vm), follow the requested profile,
parent Mac and attempt from admission through disposal. Select a live VM in **Now** to find it on
**Farm**. After disposal, **Activity** and **Logs** keep the profile generation and attempt reference.
Both conversation panes show your chat’s isolated work without a web server.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/dashboard-queue-light.png">
    <img src="assets/dashboard-queue.png" alt="The dashboard's Now view across four projects: a one-sentence health verdict with a forecast, an entry that came back and a flaky test needing attention, the Queues picture with each project's queue as a column of entries stacked over main and its last landings below, then a VM running the reader-ui profile on studio.local, a gate waiting for a VM and native gates and the entry it tests, and three entries waiting, each with when it may land." width="100%">
  </picture>
</p>

**Farm** opens with the **Flow** map, which follows each entry from the agent that queued it, Claude,
Codex or a person, through its project's queue and the round's gates to the Macs they run on and to
main. Below it are each Mac's slots and the work running and waiting on it, for every project, with its
load and memory flagged only when they hold work back, and phone and tablet connections and reservations.
On Macs with VM profiles, the map follows an assigned gate to its guest. The cards show profile readiness,
VM slots, active guests and cleanup still awaiting confirmation.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/dashboard-farm-light.svg">
    <img src="assets/dashboard-farm.svg" alt="The dashboard's Farm tab: the Flow map with moving dots from agents through queues and gates to two physical Macs, including a gate routed to a VM guest and one waiting for VM capacity. Below, host cards show slots, CPU, memory, registered VM profiles and two guest attempts under the remote Mac, running and waiting work, and an iPhone reservation." width="100%">
  </picture>
</p>

**Trends** sets the last 7 or 30 days against the ones before: landings per day, how often entries
came back, gate times against each project's usual, and flaky tests, and each project's day so far.
**Details** opens today's lane runs on each Mac and each lane's timing baseline against its recent
passing runs.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/dashboard-history-light.png">
    <img src="assets/dashboard-history.png" alt="The dashboard's Trends tab across four projects: landings per day, the share that came back, gate time against usual and flaky tests over the last 7 days against the 7 before; a row per project with today's landings, rounds and passing gate times; and a folded Details section for lane runs and timing on each Mac." width="100%">
  </picture>
</p>

**Activity** lists each round, newest first, with how each entry ended and a link to every lane's
log, which opens in **Logs** with its failures marked.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/dashboard-activity-light.png">
    <img src="assets/dashboard-activity.png" alt="The dashboard's Activity tab across four projects: three rounds being tested with their lanes' time so far, a hold and its resume, an entry that came back with the test that failed it and a flaky test a rerun passed, and rounds that landed, one of them a batch of two entries, each with its lanes and the commit it landed as." width="100%">
  </picture>
</p>

See [the user guide](doc/user_guide.md#the-dashboard) for details.

### Claude pane

The Claude pane shows the queue inside Claude Code and the Claude desktop app, beside the chat: the
verdict and when the queue should clear, what needs attention, this session's own entries with when
each may land, each gate's progress against its usual time, and the line of entries waiting. Its
**Queue** menu switches between this repository, all of them and any other. Install it once, then
run `/queue` in a session to open it.

On a release newer than v2.0.0, or on `main`, install it with:

```sh
qk features enable claude-pane
qk claude-pane setup
```

v2.0.0 has no `claude-pane` command. With that release checked out, install the pane from its folder there:

```sh
claude plugin marketplace add ~/Development/queuekeeper/plugins/visibility-dashboard/claude-pane
claude plugin install queuekeeper@queuekeeper
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/claude-pane-light.png">
    <img src="assets/claude-pane.png" alt="The Claude pane in the Claude desktop app's side panel, showing all repositories: the verdict in a framed card with a bar to when the queue should clear, a folded line for a flaky test tracked by an issue, this session's two entries, a VM testing on studio.local with its profile generation and attempt reference, the gate testing ahead, and the entries waiting, one line each, this session's marked as yours." width="50%">
  </picture>
</p>

See [the user guide](doc/user_guide.md#the-claude-pane) for details.

### Codex pane

In a local Codex Desktop chat, open **Queuekeeper** from the right-hand panel's **+** menu to
follow your queue entries and their gates. The pane refreshes from the local queue every ten
seconds. See [installation and chat linking](doc/user_guide.md#the-codex-pane).

## Notifications

Queuekeeper can tell you when a queue needs you, so you don't have to keep the dashboard open.
It sends an alert when a queue holds for a cause only you can fix, when an entry comes back, and
when a check finds a queue stuck. It sends each alert once. With the
[signed queue launcher](doc/user_guide.md#the-signed-queue-launcher), the check runs every two
minutes, even with no session open.

```sh
qk features enable notify
qk notify set imessage to you@example.com   # also reach your phone
qk notify test --scheduled                  # prove the scheduled check reaches you
```

<p align="center">
  <img src="assets/notifications.svg" alt="A Mac desktop with two Queuekeeper banners in its corner: lumen-ios&#39;s queue held for its owner because the remote refused its key, and an orbit-game entry that came back when its gate failed. Behind them, a terminal shows qk notify status with the banner and iMessage channels on, then the iMessage channel turned off and on again." width="100%">
</p>

A macOS banner is on by default. An iMessage, a command of your own or a webhook (such as
Slack's) can reach you away from your Mac. Each channel turns on and off by itself with
`qk notify enable` and `qk notify disable`. Each kind of alert does too.

See [the user guide](doc/user_guide.md#the-notify-feature) for details.

## Plugins

A plugin teaches Queuekeeper a platform. A project switches one on by listing its package in the
`plugins` of its `queuekeeper.json`, such as `"plugins": ["queuekeeper_apple"]`. Omitting that
key loads the core alone.

- **[Apple](plugins/apple/src/queuekeeper_apple/README.md)** lets agents build and test iOS and Mac
  apps without getting in each other's way. Each `qk apple simulator-tests` run gets its own simulators,
  reset from a warmed template in a fraction of a second; one build is tested on several device types
  at once; and agents take an iPhone or iPad in turn, with a run stopped before its reservation
  ends.
- **[Android](plugins/android/src/queuekeeper_android/README.md)** does the same for Android apps.
  Each run gets its own emulator, cloned from a warmed template, and one Gradle build's instrumented
  tests run on several emulators at once. Agents take an Android phone in turn, with Do Not Disturb
  set and confirmed over adb.
- **[Mobile](plugins/mobile/src/queuekeeper_mobile/README.md)** is what the Apple and Android plugins
  share: the record that reserves phones and tablets, bounded runs on them, the device pass, and which
  Mac reaches each device. Listing either platform brings it.
- **[Unity](plugins/unity/src/queuekeeper_unity/README.md)** runs a Unity project's editor unattended.
  It picks the editor the project pins, clears a project lock nothing holds, ends a batch run that has
  gone silent, and runs the project's tests.
- **[Mac desktop](plugins/mac-desktop/src/queuekeeper_mac_desktop/README.md)** handles a Mac's
  logged-in session when nobody is at it. Crash dialogs, notification banners, locked keychains and
  lapsed permissions are cleared, or the run is reported as unmeasured instead of failed. The mobile
  and Unity plugins build on it.

## Documentation

- **[User guide](doc/user_guide.md)**: setting up, landing changes, lanes and admission, the build
  farm, the agent interface, notifications and the dashboard, and troubleshooting.
- **[Developer guide](doc/developer_guide.md)**: how Queuekeeper works inside, the goals behind its
  scheduling, writing a visibility feature, and an index of the detailed reference guides.
- **[Isolation operator guide](doc/isolation_operator_guide.md)**: preparing and qualifying the Macs
  that run isolated lanes, with its [qualification evidence](doc/isolation_qualification.md) kept apart.
- **[Related tools](doc/related_tools.md)**: how Queuekeeper compares with other merge queues.
- **[Contributing](CONTRIBUTING.md)** and **[security](SECURITY.md)**: reporting problems and
  sending changes.

## License

Copyright 2026 Vocaro Technologies LLC

[Apache License 2.0](LICENSE).
