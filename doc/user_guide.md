# Queuekeeper user guide

Everything you need to set up Queuekeeper, land changes through it, and follow what it is doing.
The [README](../README.md) explains what Queuekeeper is for. The [developer guide](developer_guide.md)
covers how it works inside and how to change it.

- [Set up](#set-up): for an agent doing the setup, requirements, install, configure a project,
  pull requests or the merge queue, tell your agents, add Macs
- [Land changes](#land-changes): what the merge queue does with a commit
- [Lanes and admission](#lanes-and-admission): the commands Queuekeeper runs, and when a Mac has room
- [The build farm](#the-build-farm): running work on more than one Mac
- [Apps, devices and simulators](#apps-devices-and-simulators): physical devices, the simulator pool,
  foreground runs, kept app builds, Unity editors
- [For agents](#for-agents): exit codes, structured results, logs and verification
- [Watch the queue](#watch-the-queue): the terminal view, notifications and the dashboard
- [Troubleshooting](#troubleshooting): holds, a stuck queue, checking a project's setup, renaming a
  project's folder
- [Disk space and leftovers](#disk-space-and-leftovers): what `qk disk` finds and deletes

## Set up

### If an agent sets this up

What an agent setting Queuekeeper up in a project needs to know first, for an owner who may never
have used it. None of it is a step to follow in order; it is what to weigh before choosing for the
owner, and when the choice is the owner's to make.

**Find out how the project's changes reach `main` now.** Queuekeeper can work three ways, and the
right one depends on that:

- the repository's rules: `gh api repos/OWNER/REPO/rulesets` and
  `gh api repos/OWNER/REPO/branches/main/protection` show whether `main` requires pull requests,
  reviews or checks. A 404 means none. A private repository on GitHub's free plan has neither,
  so a requirement there lives in the project's instructions instead;
- the project's own instructions, such as `AGENTS.md`, `CLAUDE.md` or `CONTRIBUTING.md`, and
  anything the owner has said about who may change `main` or who merges;
- `main`'s history: `git log --oneline -20 origin/main` shows whether changes arrive as merges of
  pull requests or as direct commits;
- whether checks run on its pull requests in a CI service.

**The three ways**, set by `integration` in `queuekeeper.json`
([Pull requests or the merge queue](#pull-requests-or-the-merge-queue) has the detail):

| `integration` | How changes reach `main` | What it needs | What it changes for the project |
|---|---|---|---|
| `"direct-main"`, the default | Agents run `qk land`; the merge queue tests and pushes | A `gate` lane; a `main` Queuekeeper may push to, with no rule requiring pull requests | No pull requests and no review before a change lands |
| `"pull-request"` | Pull requests, merged as now | `gh` signed in, for `qk pr check` | Nothing about merging; builds and tests take admission, and `qk pr check` can be a required check |
| `"pull-request-queue"` | Pull requests given the queue's label; the merge queue validates and merges them | `gh` signed in; a test lane, hosted checks or both, and rules on `main` that differ with each ([Validation modes](#validation-modes)) | A label is added instead of merging, by a person or, with hosted checks, by the agent; the queue merges |

Every way keeps the rest of Queuekeeper: admission, the build farm, simulators and devices, and
the dashboard.

**When the choice is the owner's.** Which one is a decision about who may change `main`, so it is
the owner's whenever the signs above point away from the default:

- The project requires pull requests or review, by a rule or an instruction, or its `main` is
  made of pull request merges: `"direct-main"` would remove that review. Lay out the three, and
  say which you recommend: `"pull-request"` changes nothing about how the project merges, and
  `"pull-request-queue"` keeps pull requests and adds the queue's testing of each change with what
  lands ahead of it. Its default `local` validation keeps a person's approval; `hosted` and
  `combined` let agents label their own pull requests, which is the owner's choice too
  ([Validation modes](#validation-modes)).
- Other people work in the repository, and the owner has not said how they want changes landed.
- The owner has asked for the merge queue, or the project is theirs alone, takes direct commits
  on `main` and requires no pull requests: `"direct-main"` fits, with no question needed. Say
  which you chose and why.

Never turn off a rule that requires pull requests, or rewrite the project's instructions about
merging, to make `"direct-main"` work, unless the owner says to.

**What setup changes in the session doing it.**

- `qk agents setup --guard` writes `.claude/settings.json`, and Claude Code reads it at once, so
  the guard applies to the session running setup from then on. It also writes `.codex/hooks.json`,
  which Codex ignores until a person [trusts the hooks](#codexs-hooks). The guard refuses pushing to `main` and
  a `sleep` loop that polls for a run and `tail -f` into `grep -m1` or `head` in every mode, `gh pr merge` in the pull-request modes, and
  adding the queue's label in `"pull-request-queue"` with `local` validation. A pull request that carries the setup
  itself is then merged by a person.
- The rule setup writes into `AGENTS.md`, or `CLAUDE.md`, sits between two marker lines, so it
  stays apart from the project's own text; `qk agents remove` takes it out. Where those files come
  from a template, a template update may need the block kept by hand.
- Queuekeeper sets `core.hooksPath` only when `queuekeeper.json`'s `gitHooks` names a folder.
  Without it, `qk doctor` leaves the setting alone, but rewrites an absolute path as a relative
  one so that each worktree runs its own hooks. A hooks manager that installs into
  `.git/hooks`, such as lefthook, is untouched.

**Start `queuekeeper.json` with the `$comment` line** from [the example](#configure-a-project), so that
someone who finds the file in the repository can tell what it is for. Releases through v2.0.0 refuse the
key: leave it out there.

**Landing the setup itself** differs by mode ([Land a first change](#land-a-first-change)), and
`qk doctor` then reports the `integration` it read from the checkout.

### Requirements

- **macOS.** Queuekeeper reads macOS's load, memory-pressure and screen-lock state. It has not
  been ported to Linux or Windows.
- **Python 3.14 or newer**, and no other Python packages. Apple's built-in `python3` is too old,
  so install a current one, for example with Homebrew. A lane's bare `python3` comes from the `PATH`
  of the shell that runs `qk run`. When that finds macOS's or Xcode's own first (`/usr/bin/python3`,
  as in a Codex Desktop shell), and it is older than 3.14, the lane gets a supported `python3`
  instead, and `qk run` says which. Any other `python3` on the `PATH`, such as a virtual environment's
  or a version manager's, is the lane's as it is, and so is a Python that a command names by its path.
- **Git**, and a repository that:
  - has a remote named `origin` you can push to without a prompt, and
  - lets Queuekeeper push to `main`, for its merge queue, unless the project keeps merging pull
    requests itself ([Pull requests or the merge queue](#pull-requests-or-the-merge-queue)).
- **A command that tests the project** and exits nonzero when it fails. This becomes the gate,
  which a `"pull-request"` project, or a `"pull-request-queue"` project with `hosted` validation,
  may leave out.

The Apple plugin has [requirements of its own](../plugins/apple/src/queuekeeper_apple/README.md#requirements).

### Install

Install Queuekeeper from a Git checkout or, from the first release after v2.0.0,
[with Homebrew](#install-with-homebrew). Either installs the core and all plugins of one release
together, for every project on the Mac. Use a checkout on a Mac you add to the
[build farm](#the-build-farm), to follow unreleased changes, or if project scripts import
Queuekeeper as an installed package. There is no supported `pip install` of a Queuekeeper release.
Projects can declare [the oldest release they need](#the-release-a-project-needs).

To install from a checkout, clone the repository, check out the latest release, and run its setup
script with the Python that will run Queuekeeper.

```sh
git clone https://github.com/vocaro/queuekeeper.git ~/Development/queuekeeper
cd ~/Development/queuekeeper
git checkout "$(git describe --tags --abbrev=0 --match 'v[0-9]*' origin/main)"
python3 tools/install-checkout.py
qk --version
```

`git describe` names the newest release tag on `main`, such as `v1.1.0`; the
[releases page](https://github.com/vocaro/queuekeeper/releases) lists each release with its notes.
Git says the checkout is in "detached HEAD" state, which is how a checkout of a tag looks.

The script's first line says whether Queuekeeper is installed, and its last says what to do next.
It makes three changes.

- It puts the `qk` command on your PATH, in `~/.local/bin` unless another writable folder on your
  PATH comes first, and tells you if that folder is not on your PATH yet.
- It makes the core and plugins available to [project scripts](#project-scripts-that-import-queuekeeper)
  that use that Python's user site.
- It gives this Mac a CPU limit of 70% (`"busyLimit": 70` in its limits file), on the assumption
  that it is the Mac you work at. Macs you add later keep the default of 90%, so they take more
  of the load. A limits file that already sets `busyLimit` is left alone.

Keep the checkout: `qk` runs it, and so does each project's merge queue. While the checkout is at
a release tag, a queue gates with that release and nothing landed on Queuekeeper's `main` since
reaches it. To update, fetch and check out the newer release, then read its notes on the releases
page for any step it needs:

```sh
cd ~/Development/queuekeeper
git fetch --tags
git checkout "$(git describe --tags --abbrev=0 --match 'v[0-9]*' origin/main)"
```

Each queue moves to the new release at its next round. Other Macs in a [build farm](#the-build-farm)
run the release of the Mac that sends them work, and `qk doctor` leaves their own checkout at
whatever release tag it holds.

To follow unreleased changes instead, as Queuekeeper's own development does, keep the checkout on
`main` and update with `git pull --ff-only`: each queue then moves to Queuekeeper's `origin/main`
every round, and so does `qk`. Run the setup script again when you switch to `main`. On `main`, the
installed `qk` does not run the checkout's own files. Each command runs a read-only copy of the
newest commit of `origin/main` the checkout has fetched, in
`~/Development/queuekeeper-pins/queuekeeper/COMMIT/queuekeeper`:

- The first command after a commit is fetched makes its copy, which takes a few seconds, and later
  commands use it at once. A command already running keeps the copy it started with, and so does
  each `qk` it starts.
- A commit that does not import is passed over with a message, and the copy before it stays in use.
- A copy no command has used for two days and no process uses is removed when a newer one is made.
  The current validated copy is kept even during a long idle spell.
- A `QUEUEKEEPER_ROOT` you set yourself still chooses the Queuekeeper that runs. A command that
  runs from a copy names it there for what it starts, and in `QUEUEKEEPER_COPY` too.

The Python package registration installed on `main` works the same way. On the first Queuekeeper
package or plugin import, the interpreter selects a validated landed copy and keeps it until exit,
even when a newer commit lands. Later imports in that interpreter use the same copy. Explicit
import paths, as used by lanes, take precedence; `QUEUEKEEPER_ROOT` can also select a checkout.
Run `python3 tools/install-checkout.py --imports-only` again on each Mac and with each Python that uses the old
shared-checkout registration. A release or linked development checkout registers its own sources.

While the checkout is at a release tag, `qk doctor` asks the remote for its release tags with
`git ls-remote --tags`, bounded to 10 seconds, and when a newer release is out it says so among its
`notes`, not its warnings, with the two commands that update the checkout to it. A remote that can't
be reached, or doesn't answer in time, leaves out the note and fails nothing. A checkout on `main`
asks nothing: `git pull --ff-only` already brings it every release.

Use the Python that installed `qk` to run `python3 tools/install-checkout.py --check`. It checks
the command and that Python's import paths. With `--remove` it removes both, leaving the CPU limit
alone.

#### Install with Homebrew

Homebrew can install any release after v2.0.0, once that release is in the tap:

```sh
brew install vocaro/tap/queuekeeper
qk --version
```

Homebrew installs Python 3.14 with it, and there is no setup script to run. The first `qk` command
takes a few seconds: it prepares the release for your account and gives this Mac the CPU limit of
70% described above, unless its limits file already sets one.

To update, run:

```sh
brew upgrade queuekeeper
```

You can upgrade while a queue is running. Queuekeeper never runs from Homebrew's own folder, which
an upgrade deletes. It keeps each release in `~/Library/Application Support/queuekeeper/installed`
and runs a read-only copy under `~/Development/queuekeeper-pins/queuekeeper`:

- A command, gate or worker already running finishes with the release it started with.
- Each queue moves to the new release before its next round, with nothing to restart.
- The next `qk` command you type uses the new release. If that release cannot start, the one before
  stays in use and the command says why.

`qk doctor` notes when a newer release is out, as it does for a checkout, and names
`brew upgrade queuekeeper`.

Some things differ from a checkout:

- **Project scripts** that import `queuekeeper` or a plugin need its path, since nothing is added to
  Python's user site: `PYTHONPATH="$(qk python-path queuekeeper_apple.devices)" python3 SCRIPT`.
- **A project's own `scripts/qk`** finds the installed command only if it was copied from a release
  after v2.0.0. While `~/Development/queuekeeper` exists, it runs that checkout instead.
- **Farm Macs** that take work, and both Macs of a `qk farm restart`, still need the checkout.
- **Build steps in this guide** that run from Queuekeeper's checkout, such as those of the
  [signed queue launcher](#the-signed-queue-launcher), need a clone to run them in.

To move a Mac from a checkout to Homebrew, run `python3 tools/install-checkout.py --remove` in the
checkout first, then move or delete the checkout once no queue runs from it.

Run `brew uninstall queuekeeper` only when no queue is running, since Homebrew can remove its Python
too. Your settings, records and Queuekeeper's copies stay in the folders above.

#### Project scripts that import Queuekeeper

The installer writes `queuekeeper.pth` in the installing Python's user site-packages directory.
For a release or linked worktree it lists the core and plugin source folders. On `main` it registers
the landed-copy selector, with a companion startup file and helper. A script that imports `queuekeeper`
or `queuekeeper_apple` then keeps the selected copy for the lifetime of the interpreter.

A Homebrew upgrade can change `python3` from Python 3.14 to 3.15. By default the new Python has
a different user site, so a project script can lose its imports even while `qk --version` still
works. Run the check from the checkout with the Python the project uses, here `python3.15`.

```sh
python3.15 tools/install-checkout.py --imports-only --check
```

The check names the interpreter and the file. If the file is missing or out of date, set up that
Python's imports and verify where it finds the package.

```sh
python3.15 tools/install-checkout.py --imports-only
python3.15 -c 'import queuekeeper; print(queuekeeper.__file__)'
```

`--imports-only` leaves the `qk` command and the Mac's CPU limit alone. Add `--remove` to remove
only the Python registration shown by the check. Interpreters that share a user site also share that registration.
To switch the command to the new Python too, run the full installer with that Python. On releases
through v2.0.0, which lack `--imports-only`, use the full installer or run project scripts with
the Python that installed `qk`.

Python must load its user site for these imports to work. For example, `python3 -s` skips it.
With the user site disabled, the full installer still installs or removes the command and leaves
the file alone.
`--imports-only` and `--check` report the disabled site and exit 1.

### Configure a project

Queuekeeper reads `queuekeeper.json` at the root of each project. Add `.build/queuekeeper/` to
`.gitignore` to keep Queuekeeper's logs and receipts out of version control. The smallest useful
configuration names one lane, `gate`, the command every change must pass:

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-project",
  "plugins": [],
  "lanes": {
    "gate": {"command": ["scripts/test.sh"], "timeout": 1800}
  }
}
```

| Key | Meaning |
|---|---|
| `$comment` | Optional. A note for people who find the file in your repository and don't know what it is, since JSON has no comments. Queuekeeper ignores its text. Releases through v2.0.0 refuse the key, so leave it out there |
| `schemaVersion` | Always `1` |
| `name` | The project's name, which must be unique among the projects on your Macs. Queuekeeper finds the project's history and kept app builds by it, so [a new name starts them again](#changing-a-projects-name) |
| `plugins` | The [plugins](../README.md#plugins) to load. `[]`, or leaving it out, loads the core alone. Its name was `extensions` until vocaro/queuekeeper#48: a file that still says `extensions` loads no plugin, so a plugin's command, such as `qk apple simulator-pool`, is an invalid choice, and qk says to rename the key |
| `disk` | `{"startFreeGB": N}`, the free space a lane that fills the disk waits for ([Free disk space](#free-disk-space)) |
| `queuekeeper` | `{"minimum": "X.Y.Z"}`, the oldest Queuekeeper release the project needs ([The release a project needs](#the-release-a-project-needs)) |
| `command` | An argument list, not a shell string |
| `timeout` | Seconds. A lane that reaches it ends as *unmeasured*, not failed |

The queue always reads its settings from `main`, so a branch cannot loosen its own gate. The one
exception is the commit that adds `queuekeeper.json`, which is gated by its own file since `main`
has none yet ([A project's first landing](#a-projects-first-landing)).

Then check the setup:

```sh
qk doctor
```

It reports missing commands, lanes without a timeout, tests that no lane runs, and problems on
any Mac.

Defaults to know about:

- **Preflight lanes.** List the project's cheap checks, such as a linter, in `queue.preflight`.
  The queue runs them before it accepts an entry and first in every round
  ([Preflight lanes](#preflight-lanes)). Without it, or with `"queue": {"preflight": []}`, there
  are none. Queuekeeper has no spelling check of its own.
- **Documentation-only changes** skip the gate and run the documentation lanes instead
  ([Documentation changes](#documentation-changes)). Set `"queue": {"unread": false}` to gate
  every change.
- **Every gate lane runs for every code change** unless the gate lanes list their `inputs`
  ([Gate lanes chosen by changed paths](#gate-lanes-chosen-by-changed-paths)).

[Lanes and admission](#lanes-and-admission) describes the other lane settings.

#### The release a project needs

A project that relies on something a Queuekeeper release added can say which release that is:

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-project",
  "plugins": [],
  "queuekeeper": {"minimum": "1.2.0"},
  "lanes": {
    "gate": {"command": ["scripts/test.sh"], "timeout": 1800}
  }
}
```

It is a floor, not a pin. Every project on a Mac runs that Mac's one Queuekeeper, so a
project can't choose its own release, only say which it can't run without. When the Queuekeeper
that runs is older, each `qk` command that reads the project's `queuekeeper.json` says so on
standard error, naming the two releases and the update: `git fetch --tags` in Queuekeeper's
checkout, then a checkout of that release's tag or a newer one ([Install](#install)), or
`brew upgrade queuekeeper` for a Homebrew install. `qk doctor`
gives it as a warning instead. Nothing refuses to run: the commands go on with the older release.

Queuekeeper compares the minimum with the version in its checkout's `pyproject.toml`, which
`qk --version` prints and each release's commit sets. A checkout at a release tag is that release.
A checkout on `main` is the newest release `main` holds, so it meets every minimum that names a
release already out, and falls short of one that names a release still to come. A version Queuekeeper
can't read meets any minimum.

### Pull requests or the merge queue

A project chooses how its changes reach `main` with `integration` in `queuekeeper.json`:

| `integration` | How changes reach `main` | What Queuekeeper does |
|---|---|---|
| `"direct-main"`, the default | Agents run `qk land`; the merge queue tests each change with what lands ahead of it and pushes what passes | Everything in this guide |
| `"pull-request"` | Agents push a branch and open a pull request; a person, or the project's own merge rules, merges it | Everything except the merge queue: lanes and admission, the build farm, simulators and devices, the dashboard and notifications |
| `"pull-request-queue"` | Agents open a pull request; once it carries the queue's label, the merge queue validates it with what lands ahead of it and merges what passes. Who adds the label and what validates it follow [Validation modes](#validation-modes) | Everything in this guide, with pull requests as the queue's entries ([The queue for pull requests](#the-queue-for-pull-requests)) |

Choose `"pull-request"` when the project's `main` requires an approved pull request or checks
that run on GitHub, or when you want to review every change before it lands:

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-app",
  "integration": "pull-request",
  "plugins": [],
  "lanes": {
    "check": {"command": ["scripts/check.sh"], "timeout": 600},
    "build": {"command": ["scripts/build.sh"], "timeout": 1800}
  }
}
```

In such a project:

- **Builds and tests still take admission.** Agents run them with `qk run LANE` or
  `qk admit -- COMMAND`, so that several agents share the Mac's slots, simulators and devices
  instead of all building at once. Name the lanes as you like; none has to be `gate`.
- **`qk land` queues nothing.** It says the project integrates through pull requests and what
  to do instead. `qk queue` has no entries for it.
- **`qk pr check`** runs the project's lanes on a pull request and posts the results as
  statuses GitHub can require
  ([Checking a pull request on your Macs](#checking-a-pull-request-on-your-macs)).
- **`qk agents setup`** writes the pull-request rule into the agent instructions, and its guard
  still refuses pushing to `main` and `gh pr merge`, pointing agents to a pull request instead
  of `qk land` ([Tell your agents](#tell-your-agents)). Syncing local `main` with
  `git merge --ff-only origin/main` or `git pull --ff-only` after a merge passes.
- **`qk doctor`** reports the project's `integration`, does not ask for a gate lane, and warns
  when the agent instructions hold another mode's rule. In either pull-request mode it also fails
  when `gh` is missing or not signed in, or `origin` is not a GitHub repository, since every
  pull-request command reaches GitHub through `gh`.

To move a project from one mode to the other, change `integration` and run `qk agents setup`
again, which rewrites the rule it wrote. The mode is read from `main`, so the pull request that
switches a project into `"pull-request-queue"` is merged by hand: labeling it queues nothing
until it is on `main`. Moving to `"direct-main"` also needs a `gate` lane and a `main` that
Queuekeeper may push to, so remove any rule that requires a pull request.

#### Checking a pull request on your Macs

A pull-request project has no merge queue to test its changes, but its lanes can still be the
check GitHub waits for, run on your Macs and not on a hosted runner. With
[`gh`](https://cli.github.com) installed and signed in, run this in the project:

```sh
qk pr check 42
```

- **What it tests.** It fetches the pull request's head and base and merges them in a checkout
  of its own under the repository's Git directory, `.git/queuekeeper-pr-checks/42`, kept between
  checks so builds stay warm. Once GitHub says a pull request is merged or closed, its checkout
  goes, with its build output and logs, at the next `qk pr check` of it or any other, or the
  next `qk pr check --open` or launcher look. `qk disk` lists each kept checkout and its size. The merge is what would land, so that is what the lanes run on.
  Without a number it checks the current branch's pull request.
- **What it runs.** Each lane runs as `qk run LANE` in that checkout, so it waits for admission
  and goes to whichever Mac has room. The default is `gate`; name others with `--lane LANE`,
  repeated. No Git hook runs while the merge is prepared, so a lane must do itself any setup that a
  hook such as `post-checkout` does in your own checkouts.
- **What it posts.** On the pull request's head commit, a commit status named `queuekeeper/LANE`
  for each lane: `pending` when it starts, then `success` or `failure`. A head that conflicts with
  its base fails without running. A lane that requires a [clean VM](#requiring-a-clean-vm)
  ends the check with exit 78 before the merge's files are written, and posts nothing. A merge that
  Git cannot prepare for any other reason posts `error`, and the check prints Git's reason. A run with
  no verdict, such as an unmeasured one, stays `pending`, never `success`; run the check again.
- **What a pass means.** The lanes are the merged tree's own, so a pull request can change what they
  run. When its `queuekeeper.json` does, the check says so, and so does the `success` status: read
  that change before you merge. A change to a script that a lane runs is not pointed out.
- **Exit status.** 0 when every lane passed, 1 when one failed or the check could not start,
  75 when a lane gave no verdict or the same pull request is being checked already, and 78 when a
  lane requires isolation.

To make GitHub wait for it, add `queuekeeper/gate` (or each `queuekeeper/LANE`) as a required
status check in the branch's ruleset.

**Checks start by themselves.** With the [queue launcher](#keep-the-queue-running) set up for the
project, its look every two minutes checks each open pull request on `main`, from a branch of your
own repository, whose head has no status yet: one just opened, or pushed since its last check. It runs the lanes
`"pullRequests": {"lanes": [...]}` names, `gate` unless it names others, one pull request at a
time. `qk pr check --open` makes the same look by hand.

**A pull request from another repository, such as a fork, waits for you.** Checking it runs its
author's code on your Macs with your account's access, so neither look starts it; each names it
instead. Read its changes, then run `qk pr check NUMBER`, and again after each push you want checked.
The check runs the head the pull request has at that moment, which it prints. Lanes run by the
Queuekeeper you started, not by a `scripts/qk` in the pull request.

A check tests the pull request against `main` as it was. When another pull request merges first,
a pull request that then conflicts is rebased and pushed, and its new head needs a check of its
own before GitHub lets it merge. One that does not conflict keeps its earlier `success`, tested
without the change that just landed; turn on the ruleset's *Require branches to be up to date
before merging* to have each one updated and checked again, or use the merge queue for pull
requests ([The queue for pull requests](#the-queue-for-pull-requests)), which tests each one with
what lands ahead of it. A status belongs to the commit it tested, so a push after
the check started needs a new check. The agents' rule that `qk agents setup` writes tells them
to run it after opening a pull request and after each push
([Tell your agents](#tell-your-agents)), and the launcher's look, below, catches one they miss.

#### The queue for pull requests

With `"integration": "pull-request-queue"` the merge queue takes each pull request that carries
its label, validates it together with the ones landing ahead of it, batches and bisects as it does
for `qk land`, and merges what passes. Nothing else merges it, where a `"pull-request"` project
leaves merging to a person or to its own merge rules.

```json
"integration": "pull-request-queue",
"pullRequests": {"label": "queue"}
```

##### Validation modes

`pullRequests.validation` sets who adds the label, what validates a pull request and what the
rules on `main` must allow. This table is the reference for all three:

| `pullRequests.validation` | Who adds the label | What must pass before merging | How it reaches `main` | What the rules on `main` must allow |
|---|---|---|---|---|
| `"local"`, the default | A person, as approval after review; the [guard](#claude-codes-hooks) keeps agents from adding it | The local gate on your Macs, on the batch merged onto `main`; also `originalChecks` on each pull request's head, when set | The queue pushes the merge commits it tested | The queue's push: where `main` requires pull requests, a bypass for the account the queue pushes with |
| `"hosted"` | The agent, to its own pull request | `originalChecks` on each pull request's head and `candidateChecks` on the exact candidate, both run on GitHub; no local gate | The queue merges a batch pull request through GitHub | Merge commits, with every candidate check and its GitHub App ID required, strict up-to-date checks and no bypass for the merging credential |
| `"combined"` | The agent, to its own pull request | Everything `hosted` requires, plus the local gate on the same exact candidate | As `hosted` | As `hosted`: no bypass |

A bypass belongs to `local` alone. With `hosted` or `combined`, `qk doctor` reports an error and the
queue holds unless `main` enforces every candidate check with no bypass for the merging credential.
The modes are detailed below.

- **The label puts a pull request in the queue.** It is `queue` unless `pullRequests.label` names
  another. The queue picks it up by itself (below), or `qk land --pr NUMBER` queues it at once.
  With `local` validation the label is your approval: add it when you have reviewed the pull
  request. A label works
  where a GitHub review cannot: when agents push with your own account, you are the author, and
  GitHub does not let an author approve their own pull request. `qk land --pr` refuses a pull
  request that is closed, a draft, not based on `main`, or not labeled. Since GitHub records the
  label as yours whoever adds it, the [guard](#claude-codes-hooks) keeps agents from adding it
  where it is your approval.
- **The label approves the commit it was added to.** A push after it is not queued: the pull request's
  `queuekeeper/gate` status says so, and it waits until someone takes the label off and adds it again. An
  earlier commit still in the queue is taken out before anything is merged. Queuekeeper compares
  GitHub's own times for the label and for the last push to the branch, not a commit's dates. If you add
  the label without reloading the page, look at the last commit it then lists: a push made while you
  read is older than the label. When GitHub has no record of the push, as for a fork since deleted or a
  private one `gh` cannot read, the pull request is not queued.
- **Whoever adds the label needs write access.** GitHub's Triage role can add a label but not merge, so
  a label it adds queues nothing. Nor does one a GitHub App or a workflow adds as itself.
- **It lands as a merge.** The queue merges the pull request's head into `main` with a merge
  commit, `Merge pull request #N from OWNER/BRANCH`, and validates that. With `local` validation
  it pushes exactly what it tested; the other modes merge it through a batch pull request (below).
  GitHub marks the pull request merged, since its head is then on `main`. The entry's `landedAs`
  is the merge commit.
- **Merges in its history land as they are.** A pull request whose branch merged `main`, as
  GitHub's *Update branch* does, is queued like any other: its entry names its own commits, and
  the queue's merge brings the rest.
- **A conflict** with `main` or a pull request ahead sends it back, and is never settled by the
  queue: rebase the branch and queue it again. Queuing the same pull request again replaces its
  earlier entry.
- **With `local` validation, the queue's push must be allowed.** A ruleset that requires pull
  requests on `main` would refuse the queue's push too, so give the account the queue pushes with
  a bypass. Give none for `hosted` or `combined`, which refuse it. On a
  repository a person owns, not an organization, GitHub's bypass list names repository roles,
  not people: `{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}` is the
  admin role, which only the owner holds. The queue's push then shows as a bypass in the
  ruleset's insights.
- **`queuekeeper/gate` is the queue's alone.** Here the queue posts it: `pending` while it waits
  and is gated, `success` once it lands. `qk pr check` posts `queuekeeper/check/LANE` instead,
  so that a ruleset requiring `queuekeeper/gate` cannot be satisfied by a check by hand, which
  would let an unlabeled pull request be merged outside the queue. With `hosted` or `combined`,
  require only the candidate checks on `main`, as below.
- **`qk land` without `--pr`** queues no branch in such a project, and says to open a pull
  request instead.

- **The pull request shows where it stands.** The queue posts its head's `queuekeeper/gate`
  status: `pending` while it waits and is gated, `success` once it lands,
  `failure` when it comes back, with why, and `error` when it is taken out or refused before it
  is queued. `gh pr list --label` can lag a label added seconds ago, so a `qk pr queue` run at once
  may not see it yet; the next look does.
- **The pull request is checked again before the queue pushes or merges.** Once a batch passes, the queue asks GitHub
  about each pull request in it. One that was closed, pushed again, made a draft, retargeted
  away from `main`, or had its label taken off while it waited is taken out, with the reason in `removedWhy`, and the rest are gated again
  without it. While `gh` cannot answer, the queue holds and pushes nothing.

- **Require original pull request checks.** A local pull-request queue can also require checks
  run by GitHub Apps on each original pull request, before gating the batch and again before
  publication. Set `pullRequests.originalChecks` in `queuekeeper.json`, for example:

  ```json
  "pullRequests": {
    "originalChecks": [{"name": "CI", "appId": 123}, {"name": "Review", "appId": 456}]
  }
  ```

  Use the actual check-run names and numeric GitHub App IDs from GitHub's check-runs API. The
  queue reads every configured check on the exact queued head. Its GitHub credentials need
  access to read the repository's check runs. Failed checks send the pull request back, with the
  check evidence in `qk queue result ID --json`. Missing or inconclusive checks are retried and
  then hold the queue. After the service recovers, resume the queue. The existing label approval,
  local batch gate and publication procedure continue to apply.

- **Use GitHub-hosted batch validation.** A project whose CI and automated review already
  run on GitHub can use the same queue with `pullRequests.validation` set to `hosted` or
  `combined`. The following `queuekeeper.json` configures a hosted website queue.

  ```json queuekeeper.json
  {
    "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
    "schemaVersion": 1,
    "name": "website",
    "integration": "pull-request-queue",
    "pullRequests": {
      "validation": "hosted",
      "label": "queue",
      "originalChecks": [{"name": "CI", "appId": 123}, {"name": "Review", "appId": 456}],
      "candidateChecks": [{"name": "CI", "appId": 123}]
    }
  }
  ```

  `hosted` needs no local gate lane. `combined` needs one, runs it on the same candidate
  and requires its verified isolation receipts where isolation is configured. A change whose
  required lanes ask for isolation cannot pass with `hosted` alone. After configuring the mode
  on `main`, run `qk agents setup` to update the agent rules.

  Require the candidate CI contexts with their expected GitHub App IDs in active branch
  protection or rulesets for `main`. Enable strict up-to-date checks, enable merge commits,
  and ensure the queue credential cannot bypass the protection. A GitHub-native merge queue
  or required linear history is incompatible. `qk doctor` checks the visible rules and holds
  when it cannot establish these conditions. The credential needs permission to read checks
  and protections, publish branches, create and close pull requests, and merge a passing PR.
  Configure the existing hosted CI to produce check runs on the exact commits published to
  `queuekeeper/batch/*`. Checks reported only on a synthetic GitHub merge commit cannot prove
  the candidate. Automated review belongs in `originalChecks`; candidates require only the
  configured `candidateChecks`.

  Queuekeeper merges the original PRs in order into a temporary branch and opens one batch
  PR for hosted CI. It uses GitHub's merge-commit API with a conditional head revision after
  the required checks pass. If `main` moves or an original changes, the old candidate is
  retired and the remaining entries are validated on a new candidate. A definitive failing
  candidate splits into independently validated older and newer work. Unknown or inconclusive
  checks retry before the queue holds. `qk queue status` shows the wait, and
  `qk queue result ID --json` records `originalChecks`, `candidateChecks` and `batchPullRequest`.
  Removing a label withdraws that PR. After the underlying check service recovers, use
  `qk queue resume` to continue the saved batch. External changes to the candidate or a merge
  whose parents and tree cannot be proven require owner investigation. The queue retains its
  journal and does not report a successful landing.

- **Labeled pull requests are queued by themselves.** Each look of the
  [queue launcher](#keep-the-queue-running), every two minutes, and the worker after each round,
  ask GitHub for open pull requests on `main` that carry the label, and queue each one not yet
  queued at its head, if the label was added after that head was pushed. After a later push, take the
  label off and add it again.
  One refused at a head, such as one holding a merge, is not tried again until it is pushed.
  Without the launcher, run `qk pr queue` for the same look, or `qk land --pr NUMBER`.
- **Taking the label off is how to stop one.** `qk queue remove ID` takes out an entry, but the
  next look queues a labeled pull request again.

### Tell your agents

Agents have to be told to queue their work, or to open a pull request, instead of pushing it.
In the project, run:

```sh
qk agents setup --guard
```

It writes the rule below that fits the project's
[`integration`](#pull-requests-or-the-merge-queue) into `AGENTS.md`, or `CLAUDE.md` when only that
exists (`--file PATH` picks others), and merges [Claude Code's hooks](#claude-codes-hooks) into `.claude/settings.json`,
leaving everything else in both files as it was. With `--guard` it merges the same hooks into `.codex/hooks.json`,
[for Codex](#codexs-hooks), which skips them until a person reviews them there. Without `--guard` it adds only
Claude Code's session-start hook. Commit the files and land them, so that every worktree has them.

- **Running it again** brings the rule up to date with this version of Queuekeeper and with the
  project's `integration`. The rule sits between two marker lines, and the first records a hash
  of what was written: a block someone edited since is left alone, and `--force` replaces it.
- **`qk agents remove`** takes out the block, unless it was edited, and only the hooks setup
  adds. A file left empty is deleted.
- **`qk agents check`** says what is in place, and exits 0 when the project's rule and the
  Claude Code session-start hook both are, and no hook runs its launcher by a relative path. It
  lists Codex's hooks too, but their absence doesn't change its exit status. A block that is
  the other mode's rule makes it exit 1. A block written by another version of Queuekeeper is
  reported but still exits 0, as the session-start hook (below) already tells the project's
  sessions about it. `qk doctor` adds a note, not a warning, when a project with an `AGENTS.md`,
  a `CLAUDE.md` or a `.claude` folder has no rule, or, where Claude Code is used, no session-start
  hook. It says nothing of a missing guard alone, which is your choice.
- **Instructions that contradict the rule** are warned of by both `setup` and `check`, with the
  file and line, and never change an exit status or the file. They look in the instruction files
  the rule is in (`AGENTS.md`, `CLAUDE.md`, or those `--file` names) outside the block, for a
  line that tells agents to run `python3 -m unittest`, `swift test` or `xcodebuild` bare, to push
  to main, a `while` or `until` loop with `sleep`, a run piped through `tail` or `head`, and in a
  pull-request project `gh pr merge`. A line that says `never`, `not`, `avoid` and the like, or
  goes through `qk run` or `qk admit`, is not warned of. Both also read the project's `README.md`
  (any case) at the root, if there is one, with the same checks and the same warnings, but only
  its fenced code blocks and inline code spans, since a README's prose names commands to explain
  them. The rule is never written into it, unless you name it with `--file`, which reads it whole.
- **`--launcher`** names the command the hooks run, `qk` unless you say otherwise, for example
  `--launcher "python3 scripts/qk"`. Claude Code runs a hook wherever the session has `cd`'d to,
  so setup anchors a path relative to the project on `$CLAUDE_PROJECT_DIR`: that example is
  written as `python3 "$CLAUDE_PROJECT_DIR"/scripts/qk`. Running setup again anchors a hook an
  earlier version wrote with a relative path. Codex sets no such variable, so its hook gets
  `python3 "$(git rev-parse --show-toplevel)"/scripts/qk`.

For other agents, add the rule to the instructions they read yourself, adapting the lane names.
A project that lands through the merge queue gets:

```markdown direct-main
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
```

A project with `"integration": "pull-request"` gets:

```markdown pull-request
## Using Queuekeeper

**Pull requests**

- Never push to main or merge a pull request. Commit on your own branch, push it and open a pull request; a person
  reviews and merges it.
- Then run `qk pr check` as a background command, which tests the pull request on the shared Macs and posts the result
  on it, and follow it to its result. Exit 0 means every lane passed, 1 that one failed, and 75 that one gave no
  verdict and needs another check.
- Check again after each push.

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
```

A project with `"integration": "pull-request-queue"` and `local` validation, the default, gets:

```markdown pull-request-queue
## Using Queuekeeper

**Pull requests**

- Never push to main or merge a pull request. Commit on your own branch, push it and open a pull request.
- A person reviews it and labels it for the merge queue, which tests it with the pull requests ahead of it and merges
  it.
- The label approves only what was pushed before it, so say when you push again: a person must review that, take the
  label off and add it again.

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
```

With `hosted` or `combined` [validation](#validation-modes), it gets:

```markdown hosted-pull-request-queue
## Using Queuekeeper

**Pull requests**

- Never push to main or merge a pull request. Commit on your own branch, push it, open a pull request and add the
  project's queue label.
- Queuekeeper waits for the configured checks and validates the combined candidate before merging it automatically.
- The label covers only what was pushed before it: after pushing again, take it off and add it again.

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
```

A project that sets [`simulatorPool`](#the-simulator-pool) gets this group at the end of its rule, whichever that is:

```markdown simulatorPool
**Simulators**

- Take every simulator from this project's pool, also for a quick check by hand:
  `qk admit --here -- qk apple simulator-pool take --device TYPE --runtime RUNTIME` prints its UDID, and
  `qk apple simulator-pool release UDID` gives it back when you are done. `qk apple simulator-tests` takes its own.
- Never create or clone a simulator yourself, and never use one of another project, another session or Xcode's defaults.
- Give the UDID that `take` printed to every tool that drives a simulator, one from an MCP server included, before it
  attaches to a device or picks one itself; never a name or `booted`.
```

A project that sets [`emulatorPool`](../plugins/android/src/queuekeeper_android/README.md#emulator-pool) gets this there,
before the simulators' part if it sets both:

```markdown emulatorPool
**Emulators**

- Take every emulator from this project's pool, also for a quick check by hand:
  `qk admit --here -- qk android emulator-pool take --purpose "WHY"` prints its AVD and adb serial as JSON (`--help` has
  the options for its device and image), and
  `qk android emulator-pool release --serial SERIAL --outcome "RESULT"` stops it and gives it back when you are done.
  `qk android emulator-tests` and `qk android cargo` take their own.
- Never create an AVD or start an emulator yourself, and never use one of another project or another session.
- Name that serial in every `adb` command, as `adb -s SERIAL`, and give it to every other tool that drives an emulator;
  never rely on the only one running.
```

[For agents](#for-agents) has the exit codes and output they can rely on.

### Land a first change

Have your agent commit the configuration and agent instructions on its branch, then:

- **`"direct-main"`:** run `qk land --wait`, follow the entry to its result, and confirm the setup
  reached `origin/main`. This works in a repository created empty too, with no `main` yet: that
  landing creates `main` ([A project's first landing](#a-projects-first-landing)).
- **`"pull-request"` or `"pull-request-queue"`:** push the branch and open a pull request, which a
  person merges as the project merges any. The mode is read from `main`'s `queuekeeper.json`, so
  the queue takes labeled pull requests, and the launcher's look checks pull requests, only once
  the setup is on `main`.

### Add another Mac

Once changes land on one Mac, you can add more:

1. On the new Mac, install Homebrew, turn on Remote Login and add the first Mac's public key to
   `~/.ssh/authorized_keys`.
2. On the first Mac, use a host name or SSH alias that reaches the new Mac without a prompt.
   Review the plan, then install the tools and register the Mac. Setup also
   [keeps the new Mac awake on AC power](#ac-power-between-jobs). It takes its own name
   unless you pass `--name NAME`.

   ```sh
   qk farm setup NAME.local --add --plan
   qk farm setup NAME.local --add
   ```

3. If a check fails, such as the Xcode build match, fix it and repeat the second command.
   Once the Mac joins, check every Mac.

   ```sh
   qk doctor
   ```

From then on each lane runs on whichever Mac has room. [Setting up a Mac](#setting-up-a-mac) has
the full checklist, including Xcode, simulator runtimes, private sources and signing. To use the new
Mac from other networks too, see [A farm Mac on another network](#a-farm-mac-on-another-network).

### Keep the queue running

Queuekeeper prevents idle system sleep on the Mac that grants admission, from the time it takes
the slots until it releases them. This covers headless gates and one-off commands, including on
another Mac. On AC power, Queuekeeper also asks macOS to keep the system awake if it took work
during a brief wake for maintenance. The display can still sleep unless a lane asks to keep it awake.

Keep the queue's worker and the [farm Macs](#setting-up-a-mac) plugged in between jobs.
[Adding a Mac](#ac-power-between-jobs) disables automatic system sleep on AC power on the receiving Mac.
Keep the worker awake separately. A laptop can still sleep on battery or when someone closes the lid. Sleep
suspends a running gate and counts toward its run time. When a run did span a sleep, `qk queue status`,
`qk land --wait`, `qk queue wait` and `qk admissions now` say so ([below](#how-long-the-mac-slept)).

A queue worker starts by itself when you run `qk land` and exits when nothing is waiting. To also
check for waiting work at login and every two minutes, set up the signed queue launcher below. It
also avoids a macOS restriction that can cut a background worker off from the local network
([macOS Local Network privacy](#macos-local-network-privacy)).

#### The signed queue launcher

Set this up once, on the Mac that owns the queues. From the Queuekeeper checkout, build the app
and sign it in your own Terminal with an Apple-issued signing identity:

```sh
app="$PWD/.build/Queuekeeper.app"
mkdir -p "$app/Contents/MacOS"
cp src/python/queuekeeper/_native/queue-launcher/Info.plist "$app/Contents/Info.plist"
python3 scripts/qk admit --here -- /usr/bin/clang -std=c11 -O2 -Wall -Wextra -Werror \
  src/python/queuekeeper/_native/queue-launcher/main.c -o "$app/Contents/MacOS/QueueLauncher"
/usr/bin/codesign --force --sign "Developer ID Application" --timestamp=none "$app"
/usr/bin/codesign --verify --strict "$app"
```

Install it at a stable path and register it with Launch Services. When macOS asks, allow
Queuekeeper Local Network access; if it is later blocked from reaching another Mac, check System
Settings, Privacy & Security, Local Network.

```sh
mkdir -p "$HOME/Applications"
/usr/bin/ditto "$app" "$HOME/Applications/Queuekeeper.app"
app="$HOME/Applications/Queuekeeper.app"
/usr/bin/open -g -a "$app" --args /usr/bin/true
```

Then, for each queue, run this from its main checkout with the Python and `PATH` its worker should
use after login. The worker uses the account's normal Git and SSH credentials.

```sh
draft="$(mktemp)"
qk queue launcher-plist "$app" > "$draft" &&
  label="$(/usr/libexec/PlistBuddy -c 'Print :Label' "$draft")" &&
  mkdir -p "$HOME/Library/LaunchAgents" &&
  install -m 644 "$draft" "$HOME/Library/LaunchAgents/$label.plist" &&
  /bin/launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$label.plist"
rm -f "$draft"
```

A worker whose `PATH` finds `python3` older than 3.14 first, such as Xcode's 3.9, runs its lanes
under a supported `python3` instead: its own interpreter, or a later one on the `PATH`. A `PATH` that
finds a supported one, or one in an activated virtual environment, is left as it is. When none can be had, the queue holds for a session before it
touches an entry, naming the `python3` it found.

`qk land`, `qk queue wait` and `qk queue resume` ask launchd to start the agent, which runs the
same worker at login and on its interval. An empty or held queue returns at once, and the queue's
lock keeps out a second worker. If launchd refuses a start, `worker.log` records why and the
session starts the worker itself.

The agent starts the worker from the queue's own copy of Queuekeeper, which each round moves to
Queuekeeper's landed `main`
([the Queuekeeper a worker runs](developer_guide.md#the-queuekeeper-a-worker-runs)), so an edit
in progress in the shared checkout never reaches it. It chooses at each start. Until the copy
exists, as before a queue's first round, or while the copy has changes or does not import, the
agent starts from the shared checkout instead, and `worker.log` says why whenever that choice
changes. `qk queue launcher-plist` prints on standard error what the agent would start from now,
and `qk queue doctor` adds a note saying the same for the installed agent.

`qk queue doctor` also checks login recovery while a worker runs or the queue is idle. With no
launcher installed, it notes that automatic login recovery is unavailable; setup remains optional.
For an installed launcher it checks the plist's queue, login and interval settings, the executable,
Python and app signature, and whether launchd has registered and enabled the service in this account's GUI
session. A registered service with no running process is normal for an idle queue. An invalid
installation or an unavailable registration is a finding (exit 1), with repair steps. A check that
cannot finish reports the uncertainty. `--json` includes these details in `launcher`; it is null
off macOS. Doctor never bootstraps, starts, resumes or repairs an agent.

An agent installed before this default keeps starting from the shared checkout, and doctor says
so. To move it to the copy, boot it out and remove its plist as
[Removing the launcher](#removing-the-launcher) shows, then install it again with the commands
above. Queuekeeper's own `scripts/qk` runs its checkout. A refreshed copy in another project
uses the installed command's landed copy when available, unless `QUEUEKEEPER_ROOT` names a checkout.

To give the signed agent its own stable Queuekeeper worktree, pass `--toolkit-root PATH` to
`qk queue launcher-plist`. The command checks that the checkout is clean and its commit can import
the worker. The generated agent starts from that path and sets `QUEUEKEEPER_ROOT` so the worker and
its lanes keep using it as Queuekeeper's `main` advances. Keep the worktree clean and at that path.
The option applies to the generated LaunchAgent. A session starting its own worker uses the
Queuekeeper that session loaded, unless that is a shared checkout with uncommitted changes or off
`main`: then the worker starts from its queue's own copy of Queuekeeper when that copy can start it.

#### Removing the launcher

Close the queue, wait until it is idle, then boot the agent out and remove its plist:

```sh
python3 scripts/qk queue close --why "removing the queue's LaunchAgent" --for 2h && {
  until python3 scripts/qk queue status --idle; do sleep 30; done &&
    /bin/launchctl bootout "gui/$(id -u)/$label" &&
    rm "$HOME/Library/LaunchAgents/$label.plist"
  python3 scripts/qk queue reopen
}
```

- **Wait on `--idle`, not plain status.** The bootout ends a running worker and its gate.
  `qk queue status --idle` exits 0 only when nothing is queued, testing or passed and no worker
  runs, or the one that runs only waits to move the shared checkout, and 75 otherwise; plain
  `qk queue status` exits 0 mid-gate. Ending a worker that only waits ends no gate: the next
  worker moves the checkout.
- **Close first**, so no entry arrives between the idle reading and the bootout
  ([Closing a queue for maintenance](#closing-a-queue-for-maintenance)). Reopen afterward whether
  or not the removal worked, if this `close` was the one that closed the queue.
- **A held queue with entries never goes idle.** Resume it, or remove its entries, first.

## Land changes

### How a landing works

An agent commits on any branch and runs `qk land`. That queues the commits the branch has and
`origin/main` lacks. The queue holds them by a Git ref of its own, so the agent's session can end
and its branch can move or be deleted.

```sh
qk land --wait              # queue HEAD and follow it to its result
qk land BRANCH              # queue a branch and return at once
qk queue status             # what is waiting, testing, and what came back and why
qk queue wait ID            # follow an entry already queued
qk queue remove ID          # take an entry out; --why TEXT tells its session why
qk queue front ID           # emergencies only: move an entry already queued to the front
qk queue inbox              # this worktree's or branch's outcomes nobody has confirmed
```

One worker per repository then repeats a round:

1. Fetch `origin/main` and take everything waiting, oldest first, as one batch.
2. Cherry-pick the batch onto `origin/main` in a checkout of its own.
3. Run the project's gate once for the whole batch, on whichever Mac has room.
4. Push exactly the commits it tested, each with its own message and author.

Queue state lives in the repository's Git directory, so every worktree sees the same queue. A
worker that dies loses nothing: what it was testing was never pushed, and the next worker tests
it again. A batch that passed is recorded before its push, so an outage at the remote does not
throw the result away.

A push can also be cut off before its answer comes back, by a timeout, a dropped connection or
the worker's death, after the remote took it. Such an entry is **publication-unverified**: it
stays waiting, and nothing is pushed or gated for it until a fetch of `origin/main` says whether
the push landed. The worker's next round checks. If `main`'s history holds the pushed commit, even
with more landings after it, the entry lands as that commit. If not, the passed batch is pushed
again, or gated again when it is no longer the batch that passed. Don't queue such an entry again.

### Checks before queuing

`qk land` refuses an entry within seconds, with nothing queued, when a round would only send it
back later. `--front` and `--no-gate` skip none of these checks.

- **A branch built on `main`'s history from before a rewrite**, such as one `git filter-repo`
  makes. Such a branch carries old copies of commits `main` has under new IDs, with the same
  dates and messages. Replaying them would put back anything the rewrite removed, so three or
  more such copies refuse it. The refusal gives `git rebase --onto origin/main COPY BRANCH`, where
  COPY is the newest old copy, to move the branch's own commits alone. It also lists any commit
  among the old history that `main` has in no form: one the rewrite changed or dropped, or one of
  yours to cherry-pick onto the result. A branch that still holds commits `main` landed as a
  replay or a cherry-pick is not refused, since a replay gives each commit a new committer date.
- **Conflicts** with `origin/main` or any entry ahead. `qk land` replays the entry the way a round
  would, after every entry ahead, in a scratch worktree. The refusal names the files and your own
  lines in conflict (`PATH:FIRST-LAST`) and the entries ahead that change those files.
  - A conflict with entries ahead only: `qk land --wait` waits for them and tries again by itself
    each time one of those entries lands or comes back. It then queues the commit, waits again for
    the entries the new check names, or exits 1 when the commit conflicts with `origin/main` itself,
    so that you can rebase while other entries still wait. `--limit` covers all these waits together.
    Until then your commit is in no queue. Each line of the wait says `COMMIT is not queued`, and if
    the wait ends first, at its limit, at a held queue or by a signal, the last line says so again
    with the command to run. Nothing lands the commit until you run it.
    Without `--wait`, the refusal gives a `qk queue wait ID ID ...` command to run in
    the background; it exits 0 when they all landed (rebase and land again), 1 when one came back
    (land again), and 75 while the queue is held.
  - A conflict with `origin/main` is refused at once, since only a rebase ends it.
  - Lines several branches each add below one heading of a `CHANGELOG.md` are not a conflict: the
    worker keeps both, the new lines first. A blank line one branch leaves between its list entries
    and the next stays with them. Changes to existing lines, and paragraphs set off by blank lines,
    are still conflicts.
- **Commit messages that close an issue by mistake**, such as "This does not fix #43", which
  GitHub reads as closing issue 43. The refusal names the line and what to write instead.
- **Tests that cannot run**, such as a test module that does not parse, in any queue lane that
  runs `qk unittest`.
- **Preflight findings** ([Preflight lanes](#preflight-lanes)).

A refusal is one line, `COMMIT is not queued: REASON`, with exit status 1. A check that cannot be
made queues the entry anyway and says so; the round checks again. A branch refreshed by merging
`main` is not refused; the queue lands its own commits.

A branch that holds commits `main` already has as equal patches under other IDs, such as a branch
kept after its landing and given one more commit, is not refused either. `qk land` leaves those
commits out, as `git rebase` would, replays the rest onto `origin/main`, and says which it dropped.
A commit that landed only after the queue settled a conflict has another patch, so it stays in and
can still conflict. When the remaining commits conflict with `origin/main`, the refusal names the
landed commits and gives `git rebase --onto origin/main LANDED BRANCH`, where LANDED is the newest
of them, so that only your own conflict is left to settle.

### Add-only JSON objects

A project can let the queue combine independent key additions to a JSON object. Set
`queue.addOnlyJson` in `queuekeeper.json` and land that setting first. Each entry names a literal
repository-relative JSON file and the object keys leading to the selected object. An empty array
selects the root object of the file.

```json
{
  "queue": {
    "addOnlyJson": {
      "scripts/test-classes.json": ["classes"],
      "data/ids.json": []
    }
  }
}
```

Both sides must preserve existing keys and values and leave everything outside the selected object
unchanged. New keys from both sides are kept, and a key with identical new values is kept once.
When two entries add the same key with different values, the conflict names the key, even if the
additions appear on different lines. Git conflicts involving edits, removals or malformed JSON
still need a manual resolution. This setting does not change which gate lanes run.

### Branches after a conflict or a landing

- **The first commit that conflicts is the one to fix.** The queue picks an entry's commits one at
  a time, so a branch whose final tree would apply is still refused when an earlier commit does
  not. If the commits from that one on are yours alone and pushed nowhere, squash or amend them
  so each applies in order. Otherwise wait for the entry ahead to land and rebase onto
  `origin/main`.
- **Start the next change from `origin/main`** once a landing says `landed`. The queue may change
  a commit as it lands it, as when it settles a changelog conflict, so `main` holds it under
  another hash. A branch that goes on after a landing still holds the old commits; rebase it onto
  `origin/main`, using `git rebase --skip` for a commit whose change `main` already has. Never
  merge `main` in.
- **A landed branch is deleted for you** when the queue can prove it landed. `qk land --wait`
  does it for its own branch once the entry lands, and `qk queue reclaim` does it for every branch
  the queue holds a landed entry from ([Cleaning up after a landing](#cleaning-up-after-a-landing)).

### Commits that land under new hashes

The queue cherry-picks a branch's commits onto `origin/main`, so most land under new hashes.
Evidence that names a commit by hash can still point at the old one, such as a recording that
names the commit it was captured from. That hash would stop resolving once the branch is deleted.
So, when an entry lands, the worker keeps each of the branch's commits that landed under a new
hash with a ref, `refs/queuekeeper/landed/OLD`, and pushes those refs to `origin` right after
`main`. A commit that landed under its own hash gets no ref.

The entry's record maps each old commit to its new one. `qk queue result --json` gives the
mapping as `replaced`, a list of `{commit, landedAs, ref}`, and `replacedRefs` says whether
`origin` took the refs: `pushed`, and `error` with Git's answer when it did not. In text,
`qk land --wait`, `qk queue wait`, `qk queue status` and `qk queue result` print one `replaced: OLD -> NEW, kept as REF`
line for each. A failed ref push doesn't undo or fail the landing. It is reported, and the refs
stay in the local repository, so you can push them later with
`git push origin 'refs/queuekeeper/landed/*:refs/queuekeeper/landed/*'`.

There is one ref for each replaced commit, and Queuekeeper never deletes them: its branch deletion
and `qk queue reclaim` touch only branches. A normal clone fetches branches and tags. To recover a
replaced commit from a fresh clone, substitute the full hash cited by the evidence for `OLD`:

```sh
git fetch origin refs/queuekeeper/landed/OLD:refs/queuekeeper/landed/OLD
git show OLD
```

To remove the refs no evidence cites any more:

```sh
git push origin --delete refs/queuekeeper/landed/OLD     # one, on origin
git update-ref -d refs/queuekeeper/landed/OLD            # and here
git for-each-ref --format='%(refname)' refs/queuekeeper/landed/   # list what is kept
```

The queue doesn't merge these commits into `main`'s history.

### Repeated conflicts with entries ahead

For a wide change such as a folder move, use the refusal's file paths and entry IDs to find the
overlap. Split independent edits into smaller landings where possible. If the move has to land as
one change, [give it its own round](#giving-a-wide-change-its-own-round) to hold its paths while
earlier entries settle. An ordinary `qk land --wait` waiting for conflicting entries has yet to
queue your change, so other submissions can still get ahead of it.

If an entry ahead appears to need your fix to pass its gate, read its lane log to confirm the
failure. Land the smallest fix first if you can split it from the overlapping edits, then land
those edits separately. An urgent fix that still conflicts with the entry ahead can take its own
gated round:

```sh
qk land --front --wait --why "repair the lane every waiting entry needs"
```

See [Emergencies](#emergencies) for when to use this option.

### Preflight lanes

Preflight lanes are a project's cheap checks: a spelling check, a linter, a formatter in check
mode. The project names them, in order, in `queue.preflight` on `main`:

```json
"lanes": {
  "spelling": {"command": ["python3", "scripts/check-spelling.py"], "timeout": 120},
  "pyflakes": {"command": ["python3", "-m", "pyflakes", "src/python"]},
  "gate": {"command": ["..."]}
},
"queue": {"preflight": ["spelling", "pyflakes"]}
```

- **Each is one command.** It exits 0 to pass, 1 when it finds something, and anything else when
  it could not run. It prints each finding as `PATH:LINE: message`. It cannot be a lane group,
  a foreground, whole-host or self lane, or the gate. Without a `timeout`, it stops after 300 s.
- **`qk land` runs them** on the entry replayed onto `origin/main`, without admission, and
  refuses the entry on the first finding. A finding `origin/main` has too is not the entry's
  fault, so the entry is queued.
- **The worker runs them first** in every round, without admission, so a few seconds of
  checking never wait behind a gate. One that runs longer than a minute runs again admitted.
- **A `qk unittest` lane here needs `--unadmitted`**, after `unittest`. Without it the command
  waits for admission itself.
- **`qk preflight` runs them now** on your working tree, uncommitted changes included.
  `qk preflight LANE` runs one. It exits 0 when all pass, 1 on a finding, and 3 when one could
  not run.
- **`"queue": {"preflight": []}`, or no `queue.preflight`, runs none.**
- **Only `main`'s list counts.** Removing a lane and what it reads takes two landings
  ([Changes main's copy judges](#changes-mains-copy-judges)).

A lane's command finds the project's main checkout in `QUEUEKEEPER_PROJECT_CHECKOUT` wherever it
runs, so a launcher can find tools that sit beside the project.

Queuekeeper has no spelling check of its own, and runs no lane first because of its name. A
project that wants one brings its own, such as the spelling script above
([vocaro/queuekeeper#69](https://github.com/vocaro/queuekeeper/issues/69)).

### Quick checks

A check that takes seconds should not wait behind a whole-host gate for admission. The worker
runs a *quick check* in its own checkout without admission, as it runs the preflight lanes and
`qk docs check`. A lane is a quick check when it is `"resource": "light"`, a single command, and
has a `timeout` of 60 s or less, and either `queue.quick` on `main` lists it or it is the
project's own `docs` lane:

```json
"lanes": {
  "docs": {"command": ["python3", "scripts/eng", "docs", "check"], "resource": "light", "timeout": 10},
  "links": {"command": ["python3", "scripts/check-links.py"], "resource": "light", "timeout": 30},
  "gate": {"command": ["..."]}
},
"queue": {"quick": ["links"], "unread": {"lanes": ["docs", "links"]}}
```

- **The worker runs it only where a round already would**, such as among a docs-only batch's
  lanes. `queue.quick` changes how a lane runs, not which lanes run.
- **One that runs past a minute runs again admitted**, so a slow check is never a failure.
- **It counts only from `main`**, and only while the entry's own `queuekeeper.json` still lists
  it and its lane still meets the test. A branch that makes the lane heavy has it admitted.
- **Configuration refuses an entry that doesn't meet the test**: a lane that isn't light, a lane
  group or a lane with keys such as `wholeHost` or `foreground`, a `timeout` that is missing or
  over 60 s, and the gate, `provision` or a lane of `queue.lanes`, which always take admission.
- **A `docs` lane needs no listing.** A `docs` lane that doesn't meet the test, such as one with
  no `timeout`, runs admitted unless its command is `qk docs check`.

Gates are never quick checks, however short. The rule and its cost are in the developer guide's
[scheduling rules](developer_guide.md#rules-in-force) (rule 28).

### When a batch fails

The worker tries the cheap explanations before the expensive one:

1. **A flaky test.** Each failed test is rerun alone, up to three times. If every rerun passes
   and no commit in the batch touches the test's module or a file it imports, the batch lands, once
   the lanes the gate had not reached have run and passed, or failed by flaky tests alone: a gate
   stops at its first failed lane, and lanes that already passed do not run again. If one of those
   later lanes fails, the batch is judged by that failure. The flake is recorded in the queue's
   status, in a `Flaky-test:` trailer on the landed commit, and on the issue tracker. That issue
   quotes what the failed test printed and names the log files and the Mac, for anyone who can read the
   tracker. Home folders are written as `~`, and tokens of common shapes are removed, but keep other
   secrets out of what tests print. If the test failed only under one Python version and passed only
   under another, as when the gate and the reruns ran on different Macs, the issue, the trailer and
   the queue's status name the versions and say that the test may depend on them. The entry's
   `flakes` hold them as `pythons`, with `failed` and `passed`. This changes nothing about what lands. A test the
   batch itself adds is never treated as a flake: the entry that adds it is sent back.
   A test that passes alone and then fails alone is recorded as flaky too, but the batch does not
   land by it: it gates again, and bisects only if the same test does that again.
   Filing uses `gh` on the Mac where the worker runs. When `gh auth status` fails there (for example
   over SSH, where the login keychain is locked), the worker gives `gh` the github.com token that
   `git credential fill` yields, as `GH_TOKEN` in `gh`'s own environment only; the token is never logged
   or written. If neither gives `gh` a login, `qk land` warns at its start, and a flake the tracker
   could not take is kept as `trackerError` on the entry's `flakes` and in its `test.flaky` event.
   Git's `osxkeychain` helper cannot read the keychain in an SSH session either, so on such a Mac run
   `gh auth login` in a Terminal, use a credential store that is not the keychain, or set `GH_TOKEN`.
2. **One obvious culprit.** If every failed test points at the same entry, the worker confirms it
   by running those tests on the batch without that entry. If they pass, that entry is sent back
   and the rest gate again at once. When the failed tests point at several entries or none, the
   worker finds the entry by running only those tests on `origin/main` and on parts of the batch,
   under one admission. An entry that fails them on `origin/main` by itself is sent back the same way.
   `qk queue status` says `finding the entry that breaks TEST` meanwhile.
   If a test fails on `origin/main` too, three times out of three, no entry is to blame and none
   could land. The queue holds, sends nothing back, and says which test and commit to look at. Queue a
   fix with `qk land --front`, then run `qk queue resume`: the fix gates first, then the rest. A test
   that `origin/main` fails only sometimes is recorded as flaky, and the batch gates again once before
   the queue holds. An entry that fails by itself is checked against `origin/main` the same way before
   it is sent back.
3. **Bisect.** Otherwise the batch is halved until one entry fails alone. Both halves gate at the
   same time on different Macs, and every entry that passes along the way lands. If the newer half
   is still waiting when the older half finishes with a verdict, it can also use that Mac during
   the same admission wait. An already started run stays where it is.
4. **Entries that fail together.** When both halves pass, no entry fails alone: some of them break
   each other. The worker gates the whole set again, then smaller subsets of it one at a time,
   dropping entries while the rest still fail, until it has the fewest that fail together, and
   gates each of those alone. Each comes back naming the others by entry ID and commit, and the
   rest gate again. An entry that fails alone after all comes back alone, as from a bisect. Two
   entries that fail together cost one extra gate; a larger set at most about two per entry.

Steps 1 and 2 read test names from `qk unittest`, the bundled Python test runner, and are skipped
when more than five tests failed. A lane whose command is `qk unity test` gets step 1 from the
[Unity plugin](../plugins/unity/src/queuekeeper_unity/README.md#flaky-tests), and one whose command
is `qk apple simulator-tests` gets it from the
[Apple plugin](../plugins/apple/src/queuekeeper_apple/README.md#flaky-xcode-tests), for XCTest and
Swift Testing tests alike; neither gets step 2. Any other lane, including an Xcode lane that runs
xcodebuild from a script of its own, gets step 1 only if it declares `failedTests`, and never step 2:

```json
"gate": {
  "command": ["scripts/test.sh"],
  "failedTests": {
    "results": "junit.xml",
    "rerun": ["scripts/test.sh", "--only", "{test}"],
    "paths": ["src/", "tests/", "scripts/test.sh"]
  }
}
```

- `results` is a JUnit XML file the lane writes in the folder `QUEUEKEEPER_RESULTS_DIR` names.
  Each failed `testcase` is a failed test, named `classname.name`.
- `rerun` runs one test alone, with `{test}` replaced by its name.
- `paths` lists the files the tests depend on (a directory ends in `/`). A batch lands on passing
  reruns only if it changes none of them. With none listed, the flakes are recorded and the batch
  is bisected.

A `qk unity test` lane's failed tests are named by the plugin from Unity's `results.xml` and rerun
with `qk unity test --filter TEST`, and a `qk apple simulator-tests` lane's from the records it keeps and
rerun as an exact series of that test alone, so each one's `failedTests` gives `paths` alone, such as
`"failedTests": {"paths": ["lab/Assets/", "lab/Packages/"]}`. Without it, the lane's flakes are
still recorded, and the batch is bisected.

A `qk unittest` gate run with `--fail-fast` stops once a failed test fails again alone, and runs
the recently failed test classes first, so a failing batch usually reaches these steps well before
the end of the suite ([Running tests side by side](#running-tests-side-by-side)). Its
failed tests are rerun and blamed as any run's. If they then all pass alone, the batch does not
land, because the rest of its suite never ran: it gates again, once for those entries, and bisects
if the gate stops that way again.

A gate group with `failFast` that stopped at its first failed member is treated the same way: when
that member's failed tests all pass alone, the batch gates again, once for those entries, and bisects
if the group stops that way again, since its other members never finished
([Lane groups](#lane-groups)).

A gate that `qk unittest` refused with `nothing ran` is not rerun: the worker sends back the one
entry that brings the refusal, or bisects. When the same refusal comes back with no entry to blame,
the queue holds for a session.

A lane that passes but changes the tracked files it tested fails too. After each lane, the worker
compares the checkout with the commit it built, both on this Mac and in another Mac's checkout
that ran the lane. Any edit, staged or not, a deletion, or a moved `HEAD` sends the batch back
like a failure, without reruns. The rejection names the lane and the changed files. The queue
pushes the commit it built, not the tree a lane leaves, so a lane that rewrites sources, such as
a formatter, would otherwise test one tree and land another. Files Git does not track, like
build products and results, don't count. Before sending anything back, the worker runs that lane
once more on `origin/main` without the batch. When `main` changes its own tree too, as a formatter
lane added to `main` that rewrites files `main` already has does, no entry is at fault: the queue
holds for a session, with every entry still waiting, and the hold names the lane and files. Queue a
change that leaves `main` as the lane leaves it, such as the lane's rewrite committed, then resume
the queue.

An entry that is sent back is told the failed tests, whether its commits touch their files, and
the Mac's load during the run. One that fails together with others is told their entry IDs and
commits in its reason and, in `--json`, in `conflictWith` (`[{"id": ..., "sha": ..., "state": ...}]`),
with `failure.category` `fails-together` and `recovery.reasonCode` `entry-fails-together`. A
partner whose `state` is `failed` came back too: rebase onto its commit (each entry's
`refs/queuekeeper/queue/ID` stays until it is removed), fix how the changes combine, and land the
result once; or wait for it to land and rebase onto `origin/main`. A partner whose `state` is
`landed` is already on `main`: rebase onto `origin/main` and fix how the changes combine. When a preflight or docs lane failed, it is also told whether
`origin/main` fails that lane on its own, so the fix may belong on `main`. The entry keeps its ref
until `qk queue remove ID`; fix it, rebase and land it again.

A failure in a test your change cannot reach, which the queue did not excuse as a flake, goes on
that test's issue before you land again, so the flake becomes somebody's to fix.

### While a gate runs

- **Stacked gates.** Entries that arrive during a gate are tested on top of the batch, on a
  different Mac, once the batch's last lane has been admitted. If the batch lands, the stacked gate
  becomes the next round's gate, already under way. Anything else (the batch fails or lands at
  another commit, an entry is removed or put first, `main`'s lanes change, the queue holds) throws
  it away and queues its entries again. Only one runs at a time.
- **While a bisect or failure search runs.** Later entries can gate against `origin/main` in a
  separate checkout. When the final lanes of a pair have both started, the stack can use an
  eligible Mac that can start it immediately, with both occupied Macs excluded.
  A stack still running when the paired checks finish gives way to the next checks.
- **Documentation does not wait for code.** A documentation-only entry lands beside a running
  code gate, in a checkout of its own, as long as it changes none of the gate's paths. Queued
  beside code, documentation lands first, in a round of its own.
- **Removing an entry** (`qk queue remove ID`, or landing its branch again) stops its gate within
  seconds on whichever Mac, frees the admission, and gates the rest again with no verdict counted.
- **A lane stopped part way** (an entry removed, a limit reached, a signal, the worker ending) can leave an
  ignored file half written in the worker's checkout, which the next lane may read back and fail on. Each
  checkout records its stopped lanes in `.build/queuekeeper/stopped-lanes.json` until a whole gate passes
  there. When a lane fails on such a checkout, the queue moves the ignored files written while the stopped
  lanes ran into `.build/queuekeeper/set-aside/` (nothing is deleted; the newest two folders stay) and runs the
  lane once more before blaming any entry. A pass is recorded on the entries as `stoppedLane` and in the log. A
  failure that returns says a lane was stopped there and what was set aside. Queuekeeper's own results and
  logs, and what the lane's provision step wrote, are never moved.
- <a id="how-long-the-mac-slept"></a>**When the Mac sleeps during a run.** The worker reads how long the Mac has slept
  as each round, gate and admission begins. If the Mac slept a minute or more since, the time a gate or round
  has run and the time an admission has held gets what `qk progress` says: `running 2h46m (29m awake: this
  Mac slept 2h17m of it)`. This covers `qk queue status` and `qk land --wait` and `qk queue wait`
  (`has run ...`), and `qk admissions now` (`held ...`), while the run goes on. In `--json`, a gate and the
  round carry `sleptSeconds` beside `asleep`, the reading taken as they began, and a holder carries
  `sleptSeconds` beside `heldSeconds`. A passed batch's `batch.passed` event and an admission's
  `ended` log line carry `sleptSeconds` once the run is over. A run with no sleep, or one under a minute,
  says nothing new. A restart of the Mac, which resets the clock, reads as no sleep.
- **After a failure**, `qk queue status` and `qk land --wait` follow it: the worker reading the
  failure, the failed tests waiting to rerun alone, then each rerun with its log and what its
  admission waits for.

If you submit a landing from a farm Mac while another Mac is landing to the same push destination,
`qk land` and `qk queue add` warn when they can see the other landing. Both queues can continue.
Git still refuses a push that would overwrite the other Mac's landing, so a gate may have to run
again. A Mac that cannot answer the check does not hold the queue.

### No verdict is not a failure

A lane ends as **passed**, **failed** or **unmeasured**. A timeout, a lost connection, a Mac too
busy to admit the lane, a misconfigured Mac, a screen that locked during a UI test, a build plan
that names a Metal Toolchain mount macOS has since replaced (see [The simulator pool](#the-simulator-pool)) and a build
that reports the Metal Toolchain missing are all unmeasured. The worker waits for a Mac to settle (CPU under its busy limit and memory pressure
normal, for up to an hour) and runs the lanes again. A confirmed lock during a command that
requires an unlocked screen ends that command early and records the lock as the reason.

A gate that gives back its admission because the screen locked before it started keeps its
arrival time for the rest of that attempt. Eligible work can pass it while it waits for an unlock.
If that wait expires, exit 75 means the lane ran nothing and counts
toward `queue.noVerdictRuns`. When a screen lock leaves a run unmeasured, the queue retries the
lane with `--unlocked-screen`. The Mac that takes the retry checks its screen before admission
and watches it during the run, even if the lane omitted `unlockedScreen`. Five runs in a row that start unlocked and end
locked send back the batch under a separate limit. While a batch's lane waits for an unlocked
screen, an entry behind it whose lanes need none, and whose commits share no path other than a changelog with the batch or
an older entry, goes first instead of waiting: the gate stops, and the entry takes the next round
alone, the batch gating again once it has landed. An entry whose own lanes need the screen, or that
shares any other path with the batch, still waits for the batch. An overlap only in
`CHANGELOG.md` (including one in a subfolder, case-insensitively) does not hold it back: the
queue still checks the changelog merge during replay and refuses edits it cannot settle. See
[Screen lock](#screen-lock) for how to tell these waits apart.

If a gate repeatedly ends unmeasured, read its lane log for the command's reason. When a
measurement reports that other work interfered, check whether the lane uses shared admission.
Ordinary admission can let another job start during the gate. A whole-host lane keeps other
Queuekeeper jobs off its Mac while it runs. A timing check that needs the Mac to itself should
take exclusive admission for the measurement. See [Choosing the request](#choosing-the-request).

- **Retry placement** follows the lane's usual requirements and the farm's current capacity. The
  worker checks which Macs could take the lane as it waits, so the retry can run on the same Mac
  or another eligible one. A timeout, a missing dispatch result, a signal with an unknown sender,
  or a pass on another Mac leaves the cause of the earlier run open. For a lost dispatch, check
  its [retained journal](#following-a-direct-run-on-another-mac) for a verdict or a recorded stop before
  attributing the loss to a Mac.
- **If a paused Mac loses its connection during a gate**, the queue tries to reconnect immediately
  and waits 15 seconds between attempts. After three consecutive failures to reach the Mac, each
  confirmed by a separate SSH port check on every address, the queue stops waiting for that result.
  The attempt counts toward `queue.noVerdictRuns` and the queue can retry on an eligible Mac. The
  original run may still be running. Any answer, even a refused connection, resets the count. A pause
  alone leaves the gate running. Manual runs keep their usual recovery window.
- **An interrupted remote `qk unittest` lane** returns exit 3 when its supervisor died by
  SIGTERM from an unknown sender and the receiver recorded an interrupted lane. It counts toward
  `queue.noVerdictRuns` and retries with normal placement. A requested stop, an expired
  disconnection limit or a command that returned 143 on its own does not qualify for this retry.
  If the queue sends the entry back, `qk queue result ID --json` reports `gate-no-verdict`.
  `failure.interruption` gives the `stopReason` and the number of `unfinished` tests, or `null`
  for an unknown count. Those tests count as unmeasured. Completed failures and skips stay
  separate. Check the gate log for the interruption before submitting again.
- **Three runs in a row without a verdict** send back the batch with the reason and the gate
  log. The worker records both `qk doctor --check-only` and `qk queue doctor` and continues with the queue.
  With the [notify feature](#the-notify-feature) on, the usual send-back notice tells the owner.
  A project changes the bound on `main` with `"queue": {"noVerdictRuns": N}`. A verdict or a
  change in the batch starts the count again. If no eligible Mac settles within an hour, the
  worker sends back the batch at that point.
- **A simulator's system process that crashed** gets one more run. When a lane's only failures are
  XCTest's `Critical process SpringBoard crashed` or the same for `backboardd`, and that simulator has
  a crash report of the process from during the run, the lane ends unmeasured
  ([the Apple plugin](../plugins/apple/src/queuekeeper_apple/README.md#a-simulators-springboard-or-backboardd-that-crashes)
  reads both). XCTest also blames a simulator for another simulator's crash, so a report of another simulator's
  process from during the run counts too, when this simulator's launchd says the process ran once since boot. The worker waits for the Mac to settle and gates again, outside `noVerdictRuns`. A second
  such crash in the same lane at the same commit, the same changes on the same `main`, does not gate a
  third time: the queue holds for a session, and the hold names the process, both crash reports and
  both logs. Read the reports for why the process crashed, such as the Mac's load or a change that
  crashes it, and resume once that is fixed or ruled out. Each crash is kept in the entry's `systemCrashes`, shown by `qk queue status`
  and `qk queue result --json`, and in the event journal as `gate.system-crash`, so repeats stay
  visible. A crash message without its report, or beside any other failure, stays a failure.
- **A screen that locked during the run** has a separate count. The lane next runs only on an
  unlocked Mac. Five runs in a row that start unlocked and end locked send back the batch.
- **A verified fault of the other Mac** has a separate count too. When the exact remote run's receipt
  attributes its unmeasured result to that Mac's build cache, the run does not count toward
  `noVerdictRuns`, and the lane next runs on this Mac if its settings allow. The worker log says
  `which queue.noVerdictRuns does not count` and how many such runs the batch has had. Five such runs
  of one batch send it back as the host's. A no-verdict run whose cause is not attributed to the host
  still counts.
- **A missing Metal Toolchain** counts toward `noVerdictRuns`, and another Mac may take the next run. If the
  last run allowed also ends so, the queue holds and sends no entry back. The hold names the Mac and
  gives `xcodebuild -downloadComponent MetalToolchain`, which Queuekeeper never runs itself. Run
  `xcrun --no-cache metal --version` on that Mac first: if it works, the component is there.
  [Declare the toolchain](#declared-toolchains) to keep the lane off a Mac without it.
- **A lane whose command could not start** (exit 127), and **a lane Queuekeeper itself could not
  start** in (exit 70, a plugin that did not load), hold the queue at once, since a
  rerun would fail the same way. If the batch's own commits break loading, that entry is found by
  bisecting and sent back instead.
- **Running out of disk space** holds the queue at once. Free space with `qk disk --delete` and
  resume. A gate or whole-host lane checks first: short of space, it reclaims with `qk disk --delete`,
  then goes to another Mac or holds the queue with the reason
  ([Free disk space](#free-disk-space)). Set `disk.startFreeGB` to what the gate writes.
- **An unreachable remote** is retried for about an hour before the queue holds. A push refused
  for its key while fetches succeed is retried too, for up to an hour while GitHub reports Git
  operations as degraded.
- **A fetch that lost a race** with another fetch into the same checkout is retried a few times
  before the queue holds.

### Documentation changes

An entry that changes only documentation skips the code gate. It runs the preflight lanes and
the documentation lanes. It can land beside a running code gate when that gate's result can carry
over the changed paths. A document that names extra checks waits for the running gate to settle.

- **Documentation** is Markdown in the usual places: the root `README.md`, `CONTRIBUTING.md` and
  `CHANGELOG.md`, and `.md` or `.markdown` files under `doc/` and `docs/`.
- **Agent instructions** count too: the root `AGENTS.md` and `CLAUDE.md`, while the documentation
  lane is the default `qk docs check`, which reads every root Markdown file and keeps `AGENTS.md`
  under 32 KiB. A project whose own `docs` lane replaces that check, or whose tests read these
  files, keeps them on the code gate; list them in `queue.unread.exclude` for the latter.
- **Everything else is code**, including configuration, stylesheets, scripts, agent instructions
  outside the root, and images a document shows. One code path makes the whole entry ride the
  code gate, with the documentation lanes run ahead of it so a cheap failure comes back first.
  A documentation lane that only selects tests of the gate's own suite by name, as
  `qk unittest -s tests core.test_guide` does beside a gate of `qk unittest -s tests`, does not run
  apart: the gate runs those tests, also when a [function map](#test-classes-chosen-by-a-function-map)
  narrows it, so they wait for no admission of their own. A send-back for such a test names the lane.
- **`qk land` says which gate an entry will ride**, after the `queued ID` line. For an entry that
  rides the code gate, it names the first path that is not documentation.
- **Land unrelated document changes on their own.** Commit them on a separate branch from
  `origin/main` so they can use the documentation lanes. Keep them in one entry when the document
  describes what the code change does.
- **A docs-only landing is not a full gate** of the pushed commit, and it skips the pre-push hook,
  so put required documentation checks in the documentation lanes.

#### Paths no code lane reads

`queue.unread`, read only from `main`, decides two things with one list: whether a batch may skip
the gate (every path it changes is unread), and whether a passed result still stands when `main`
moves under it (every path `main` gained is unread, untouched by the batch, and names no extra checks).

```json
"queue": {
  "unread": {
    "paths": {"records/": "landing records; no lane reads them",
              "doc/release/": {"why": "only the privacy checks read it", "lanes": ["privacy-docs"]}},
    "exclude": {"doc/guide/input.md": "a code test reads this fixture"},
    "lanes": ["docs"]
  }
}
```

Every key is optional:

- `paths` adds to the Markdown defaults: a file, or a directory ending in `/` (which takes every
  file in it, not only Markdown), with why no code lane reads it. A path one or two small checks
  read can name those lanes instead, and a docs-only batch that changes it runs them too.
- `exclude` names paths code does read, and wins over both.
- `lanes`, by default `["docs"]`, is what a docs-only batch runs in place of the gate. The default
  `docs` lane is `qk docs check`.
- `"defaults": false` drops the Markdown defaults and the root agent instructions. `"unread": false` gates every batch and carries
  nothing over.

List a path only after checking that no lane reads it: a path left out costs a gate run, and a path
wrongly listed lands untested. A test that reads a document needs that document in `exclude`, or
a documentation lane that runs the test. The older `queue.docsOnly` and `queue.carryOver` are
refused, and the error prints the `queue.unread` to give in their place.

When `main` moved only by unread paths, a passed batch is pushed without gating again, after
`qk docs check` and any `queue.carryOverChecks`, commands run in order on the batch rebased onto the
new `main`:

```json
"queue": {
  "carryOverChecks": [
    {"command": ["python3", "tools/check_records.py", "--base", "{base}"], "paths": ["records/"]},
    {"command": ["python3", "scripts/qk", "docs", "check"]}
  ]
}
```

`paths` limits a costly check to moves of those paths, and `{base}` becomes the commit the result
passed on. A check that fails sends the batch through the gate again, with no blame. A path whose
`queue.unread.paths` entry names lanes never carries over, so a check limited to such paths never
runs, and `qk doctor` warns of it: name the check's lane on the path instead, and a batch that
changes the path runs it.

### Gate lanes chosen by changed paths

A project can run only the gate lanes a batch needs, and none when it needs none. Each gate lane,
one of `queue.lanes` or else `gate`, lists `inputs`: the globs of the paths that affect it.

```json
"lanes": {
  "unit": {"command": ["python3", "scripts/qk", "unittest", "-s", "tests"],
           "inputs": ["scripts/qk", "src/python/**", "tests/**", "schemas/*.json"]},
  "app":  {"command": ["xcodebuild", "test", "-scheme", "App"],
           "inputs": ["scripts/qk", "apple/**", "*.xcconfig", "schemas/*.json"]}
},
"queue": {"lanes": ["unit", "app"]}
```

- **A glob matches the whole path** from the repository root. `*` and `?` stay within one
  directory, and `**` spans any number of them. A moved file counts by both its old and new path.
- **A lane runs when a changed path matches one of its `inputs`.** A batch runs its preflight
  and documentation checks, then the gate lanes its paths select, in `queue.lanes` order.
  Each gate lane provisions the checkout it runs in when the project defines `provision`.
  `qk land` and the round's log say which lanes were selected.
- **A gate lane without `inputs` runs for every change.** A project can narrow one lane at a time,
  and nothing skips the gate until every gate lane lists its inputs.
- **A batch that selects no gate lane skips the gate.** It lands as a batch of unread paths does
  ([Documentation changes](#documentation-changes)): on its preflight lanes and `qk docs check`,
  or the lanes `queue.unread.lanes` names. `qk land` says
  `skips the code gate: no gate lane's inputs name PATH`.
- **`queuekeeper.json` and `queuekeeper-workspace.json` affect every lane**, whatever the globs
  say, since they hold the lanes' own commands.
- **`queue.unread` still says what code reads.** A path its `exclude` names, or any path when it is
  `false`, runs every gate lane unless a lane's `inputs` name it.
- **Only `main`'s `inputs` count**, so a change cannot excuse itself from a lane.
- **A landing says what its gate left out.** `qk queue status` shows
  `partial gate: of the gate lanes, the unit lane ran and the app lane did not`, and the entry's
  record and `qk queue result --json` carry `partialGate`: `lanes`, the gate lanes its paths
  selected, `skipped`, the others, and for a lane group `members`, with the group's lanes that
  `ran` and were `skipped`. It is what the paths called for: a bisect's half or a stacked gate may
  have run more. The `entry.landed` event carries it too.
- **A full run on `main` is the backstop.** Once the queue has drained, its worker gates
  `origin/main` whole, every gate lane and every lane of a group, when landings with a partial
  gate have had no whole gate since: five of them, or the oldest four hours old. A later landing
  whose own gate ran every lane covers the ones before it, so a busy project rarely needs the run.
  A pass records `fullRun` on each. A failure first runs the failed lane again on the same
  commit, with any lane after it that the failure kept from running. If that passes, the failure
  was intermittent: the queue records it on those landings and in its events and `qk queue status`,
  naming the lane, its failing check and both logs, and neither searches nor holds. If it fails
  again, the queue runs the failed lane at each of those landings in
  turn, oldest first, and holds the queue, naming the first at which it fails: its paths skipped
  that lane, so a lane's `inputs` leave out a path it reads. When it passes at every one, the
  hold says the failure looks intermittent and names the lane and its check. Land a fix, or the
  corrected `inputs`, and resume the queue. `"queue": {"fullRun": {"landings": 2, "minutes": 60}}` on `main` changes
  when it runs, and `"fullRun": false` turns it off, which leaves `qk doctor`'s list as the only
  guard.
- **`qk doctor` lists what skips.** Its `notes` count the tracked files that no gate lane's
  `inputs` and no `queue.unread` path names, and `affectedPaths.skipping` lists them all. A glob
  that matches no tracked file is a warning, listed in `affectedPaths.unmatched`.

List every path a lane reads: a file left off a lane's `inputs` lands untested by that lane, and
the next batch that runs the lane takes the blame. Where a project keeps a copy of `scripts/qk`,
include it in each lane's inputs. The worker uses the copy to start the lanes. Read
`qk doctor`'s list after each change to the globs.

**A gate that is a lane group** takes `inputs` in one of two ways, never both:

```json
"lanes": {
  "unit": {"command": ["python3", "scripts/qk", "unittest", "-s", "tests"], "inputs": ["scripts/qk", "src/python/**", "tests/**"]},
  "app":  {"command": ["xcodebuild", "test", "-scheme", "App"], "inputs": ["scripts/qk", "apple/**", "*.xcconfig"]},
  "gate": {"parallel": ["unit", "app"], "resource": "heavy"}
}
```

- **On its lanes**, as above: a batch runs the group with only the lanes whose `inputs` a changed
  path matches, under the group's one admission. A lane of the group without `inputs` runs
  whenever the group does, and makes the group run for every change. The round's log says
  `gate: only unit of its lanes`, and the lanes left out show as `NOT SELECTED` in the group's
  output, with `notSelected` in its receipt.
- **On the group itself**: all of its lanes run, or none.
- **A group of which only some lanes ran** does not cover the pre-push hook for
  `queue.hookCoveredBy`, and a bisect's halves, a stacked gate and the pre-push hook run the
  whole group.
- **Carry-over reads the group's lanes.** When `main` moved only by paths of the group's lanes
  that the batch's paths did not choose, the batch's pass still stands.
- **By hand**, `qk run gate -- unit` runs only the lanes named after `--`, as the queue does.

**`queue.hookCoveredBy` skips the pre-push hook only when every lane it names ran**, and whole.
`qk pre-push` selects gate lanes by the same `inputs`.

`queue.affected`, the older way to write the same map from the paths to the lanes, is refused: the
refusal gives the `inputs` that select the same lanes. Under it a path no rule covered ran every gate
lane, where a path no lane's `inputs` name now runs none.

Lane `inputs` also extend carry-over. When `main` moved only by paths that the batch does not
touch, that `inputs` name, and that select none of the gate lanes the batch's own paths selected,
its pass still stands: the lanes it ran do not read what `main` gained, and `main` gated those
paths with their own lanes. The batch is pushed without gating again, after the project's preflight lanes,
`qk docs check` and any `queue.carryOverChecks` pass on the rebased tree. A project with a
`provision` lane carries over only unread paths, since provisioning sets up every gate lane.

### Test classes chosen by a function map

A gate that is one `qk unittest` lane can run only the test classes a batch's changes reach, by a
map of what each class was seen to do. A lane opts in with `testMap`, on `main`:

```json
"gate": {"command": ["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "class"],
         "testMap": true}
```

`"testMap": {"maxCommits": 80}` sets how far behind a map may be. It is off unless the lane gives it,
and only `main`'s setting counts, so a batch cannot narrow its own gate.

- **A whole passing run records the map.** `qk run LANE` adds `--record-map FILE` to the lane's
  command, and `qk unittest --record-map FILE` writes, for each test class, the repository functions
  it entered (by file and qualified name), the files it opened and the folders it listed under the
  checkout, and the repository modules its process loaded. It records the Python processes a test
  starts as well as the test's own, so a class that runs `scripts/qk` in a child is credited with the
  functions the child entered. A run that selects tests, fails or is unmeasured writes none.
- **The map is kept by lane and commit** in `queuekeeper/test-maps/LANE/COMMIT.json.gz` in the
  repository's Git directory, beside the receipts, and the newest four stay. A gate that passes whole on
  another Mac brings its map back with its results.
- **A batch's gate runs the classes its changes reach.** The queue compares the batch with the commit of
  the newest map and runs `qk run LANE -- NAME... --require-imports`. The option fails the gate when any test
  module cannot be imported, chosen or not. The names are:
  - a class that entered a function a changed line is in;
  - every class that imported a module whose top-level code changed (a constant, an import, a class
    body, a decorator, a default argument); a new method or decorated function counts as such a change,
    a new plain function and a comment or blank line do not;
  - a class that opened a changed file or listed the folder of an added or removed one, or, for a file in a
    new folder, the nearest folder above it that was there;
  - a whole test module that is new, changed at its top level or gained a class, and every class whose
    record is incomplete (a child process that could not be traced).
- **Any doubt runs the whole lane**, and the worker's log, `qk queue result` and `wholeGate` in
  `qk queue result --json` say why. For changes that reach every class, they name the files and top-level
  lines that reached the most. The causes of doubt: no map yet, a map more than
  `maxCommits` commits behind (40 by default), a changed path that no class was seen to read, a changed
  `queuekeeper.json`, a file that does not parse, a class the map names that the module no longer
  defines, and a change that reaches no class or all of them. A path `queue.unread` takes is no test's.
- **It lands as a partial gate.** The entry's `partialGate` gains `tests`, with each narrowed lane's
  `selected` and `total` classes, the `map` commit, how many commits it was `behind`, and why the others
  were `left` out; `qk queue status`, `qk queue result --json` and the lane's receipt (`testSelection`)
  say so. [The full run on `main`](#gate-lanes-chosen-by-changed-paths) gates it whole afterwards, as it
  does a gate narrowed by `inputs`, and that run refreshes the map.
- **A bisect gates whole.** A search for the entry that fails runs each probe's lane without the map.

The map sees what runs: a test that reads a file through a program that is not Python (`git`, a shell
command) is invisible to it, and so are copies of the checkout a test makes elsewhere. The full run on
`main` is the backstop for both.

#### Android lanes

With the Android plugin, a lane that runs `qk android emulator-tests` can set `testMap` too
(vocaro/queuekeeper#492). The whole run records, with JaCoCo, the Kotlin and Java functions each test class entered,
and a function is placed by the lines its class file gives it. A change inside a function reaches the classes that
entered it; a change that is not inside one (a signature, a property initializer, a class header, a companion
object's body) reaches every class that entered anything in the file; and a change to `res/`, `AndroidManifest.xml`,
a Gradle, `libs.versions.toml` or ProGuard file, or the input of generated code (`.proto`, Room schemas, KSP) is
read by no class and runs the whole lane. A lane that tests on several emulators records on the first and selects on
all. Recording needs JaCoCo's command line in `QUEUEKEEPER_JACOCO_CLI`; see
[the plugin's guide](../plugins/android/src/queuekeeper_android/README.md#recording-a-function-map). A narrowed gate
runs `qk run LANE -- --skip-class pkg.Class ...` for each class of the map that the batch does not reach, and
`qk android emulator-tests` hands them to the runner as `-e notClass`, joined with any `notClass` of your own
`--argument`. It names the classes to leave out, never the ones to run, so a class the map has never seen runs, and
a class that could not be traced always runs. A package or build file the map cannot place (see above) runs the
whole lane. `--skip-class` takes no `--record-coverage`, and the same fallbacks and partial gate apply as for
`qk unittest`.

For Gradle JVM unit tests, use `qk android gradle-tests` in a lane with `testMap`. It defaults to the configured
Android module and variant's unit-test task; `--task :lib:test` selects a different JVM `Test` task. A whole run
first executes the ordinary suite, then records each discovered class in a separate Gradle invocation using JaCoCo.
Narrowed runs exclude classes using Gradle's test filter, so new classes still run. Resource and build changes run
the whole lane, including for Robolectric. If a class's coverage is missing or cannot be matched to compiled code,
it always runs.

**Swift lanes narrow the same way** (vocaro/queuekeeper#491). A lane whose command is `qk apple xctest` and
that sets `testMap` records by the Apple plugin, with the same keep, limit, fallbacks and partial gate:

- **Recording** builds the package's tests with profiling in a build folder of their own
  (`.build/queuekeeper/recording`, or `--scratch-path`) and runs each test unit in a process of its own, so a
  whole recorded run is slower than an ordinary one and does not share its build. A unit is an XCTest class
  (`xctest`), a Swift Testing suite (`swift test --filter` for the suite's tests), or a Swift Testing function
  outside any suite, which is a unit by itself and is named `Module.function()`. `llvm-cov` then turns each
  unit's profile into the functions it entered, with the lines each spans. Nothing is added to the project's
  tests.
- **A narrowed run skips units, never names the ones to run.** The gate runs `qk run LANE -- --skip-class
  Module.Name ...` for each unit of the map (class, suite or function) that the batch does not reach, so a unit
  the map has never seen, such as a new one, runs.
- **A change is placed by line range.** A line strictly inside the lines of recorded functions reaches the
  classes that entered them. A line outside every function (a stored property's default, a type's layout,
  a conformance, an `import`), a function's first or last line, a deleted file, and a file no class entered
  anything in all widen: the first three to every class that entered anything in the file, the last to the
  whole lane. A blank line or a comment inside a function reaches it; there is no Swift parser.
- **These run the whole lane:** `Package.swift`, `Package.resolved`, `*.xcodeproj`, `*.xcworkspace`,
  `*.xcconfig`, `project.yml`, any `Resources` folder, asset catalogs, storyboards, nibs, property lists,
  entitlements, string catalogs and `.lproj` folders.
- **Simulator lanes:** `qk apple simulator-tests` records an ordinary whole run on its first device, with Xcode code
  coverage enabled and one invocation per enumerated test class or suite. Other devices still run their tests
  whole. A narrowed run adds `--skip-class Target/Class`, which applies `-skip-testing` on all devices.
  A missing profile or unreadable coverage makes its unit opaque. Lanes using shards, repeat, VoiceOver,
  explicit test filters or `--device-test-arg` run whole.
  How much a lane saves once its build is counted is for the project to measure, since narrowing skips tests, not
  the build, and a recording build is a profiled one.

### Reusing a passing local gate

A project can opt in on `main` with `queue.reuseGate`. It maps each eligible gate lane to an
argument list for a short, read-only command that identifies that lane's execution inputs.
For example, for a pure Python lane whose only input outside the tree is the Python installation,
this project uses a script to identify the interpreter and its runtime:

```json
"queue": {"reuseGate": {"gate": ["python3", "tools/gate-inputs.py"]}}
```

The script prints a stable, nonempty description of the relevant inputs and exits zero. It
runs from the project checkout, without a shell, with a ten-second limit. Include the toolchain,
resolved dependencies, generated or ignored files, relevant environment settings, and Git
metadata if the lane uses them. Do not print secrets or perform builds, tests, or writes. A
probe's output is hashed in the receipt. Queuekeeper measures it before and after a local run
and keeps the evidence only if the measurements agree.

`qk land` finds whole local passes in the shared receipt store by the submitted commit. In a
regular batch the worker can reuse a pass on the same Mac when the tested tree, Queuekeeper
revision, lane definition and input digest match, and the recorded counts satisfy the landing
candidate's current rules. A cherry-pick may change the commit ID while leaving the tree identical.
The worker checks each required gate lane and runs any lane it cannot verify. This also applies
to a missing or replaced receipt, unavailable inputs, or a group selected in part. Lanes with
timing rules, host labels, or live screen or device requirements run normally, as do receipts
from a run with sibling pins or a separate policy revision.

Only opt in when you trust the local Queuekeeper runner and the shared Git directory it writes.
The worker runs the other required checks normally. A reused lane does not stand in for the
pre-push hook. If main moves and the batch needs to be prepared again, the worker gates the new
candidate. The queue log and JSON landing result identify each reuse and its source commit.

#### Reusing the lanes of the round before

The same setting covers a round that ends without a verdict. When one lane is unmeasured (exit 3) or
no Mac admits it (exit 75) and no lane failed, the lanes of `queue.reuseGate` that passed in that round
can stand for the next one, so only the rest run again. The lane without a verdict always runs again.

The next round uses such a pass only when all of this holds, and runs the lane otherwise:

- It is the very next round, with the same entries, on the same `main` commit, testing commits with
  the same trees, authors and messages.
- The lane ran whole on this Mac in the queue's own checkout and passed at its first run, and its
  receipt and log are still there and unchanged. A lane that another Mac ran, that a function map or
  a group selection narrowed, or that passed only after a retry the queue can see, runs again.
- Everything asked of a local pass above still matches: the Queuekeeper revision, the lane's
  definition, the output of its command in `queue.reuseGate`, and the test counts.
- The Mac, its macOS build, the toolchain that a platform plugin selects, and every environment
  variable of the lanes are the same. A worker started from another shell can have other variables,
  and then every lane runs.
- The run ended less than 24 hours ago.

A round that failed, was withdrawn, was interrupted or held the queue leaves nothing to reuse, nor does
a bisect, a stacked gate, or an entry landed with `--alone` or `--front`.

Queuekeeper cannot see everything that changes a result. A lane that reads the network, a service, the
time or date, or files outside the checkout is safe to name in `queue.reuseGate` only if its command
there prints what the lane depends on. Leave the lane out if it cannot.

The log says `gate: reused the pass of round ROUND at COMMIT`. `qk queue status` shows that line
while the round runs, and `reusedGates` in `qk queue result ID --json` has the round, commit, log and time
of the run. A third round names the original run, and the 24 hours count from it. A reused pass adds no
timing. As with a local pass, its test counts are kept at the landed commit, so the next run is held to them.

### The pre-push hook

After a gate passes, the worker runs the project's pre-push hook itself, as Git would for a push to
`main`, then pushes. An exit of 3, 69, 75 or 78 gives no verdict. The worker retries the hook
once after the host settles. A definitive hook refusal or an exhausted retry sends back the batch
with the hook log and doctor reports. A hook that waits for admission should return the admission
result so the worker can recognize a retryable outcome.

When a lane of the batch [requires isolation](#requiring-a-clean-vm), a hook that is a file
of the batch, as with a relative `core.hooksPath`, does not run, because it would run the batch's code
on this Mac. The worker says so. Make what such a hook checks a lane. Hooks that Git's settings define
(`hook.NAME.command`) do not run then either. A hook in `.git/hooks`, or in a folder outside the
checkout, still runs, in the batch's checkout: one that calls a script of the checkout, as the one-line
hook below calls `scripts/qk`, still runs the batch's copy of it. With isolated lanes, have such a hook
call only files outside the checkout.

An explicit server rejection of the `main` update also sends back the batch once the worker
accounts for every attempt. A push without a definitive answer stays in publication recovery,
including when a later attempt is rejected. Repository
access problems, such as invalid credentials, keep the passing batch for an operator to resume.

**A hook that only repeats the lanes** can be one line, which runs the right lanes for the paths a
push changes: the docs lanes for documents, `queue.lanes` or `gate` for anything else, narrowed by
the lanes' `inputs` as the queue narrows them, nothing for a push that changes
no path. It reads the checkout's own `queuekeeper.json`, not `main`'s. It exits 0 on a pass, 1 on a
failure and 3 when a lane was unmeasured, which refuses the push. Under the queue's worker it runs nothing, since the lanes just ran.
`QUEUEKEEPER_PREPUSH=skip git push` skips it and says nothing was verified.

```sh
#!/bin/sh
exec python3 scripts/qk pre-push "$@"
```

**A hook of the project's own that the lanes cover** can be skipped by the worker. The project
names, on `main`, each lane that covers it and what of the hook it runs; the lanes must be ones the
queue runs:

```json
"queue": {"lanes": ["gate", "app-gate"],
          "hookCoveredBy": {"gate": "check-all.sh, the hook's first step", "app-gate": "check-app.sh, its second"}}
```

**Keep `core.hooksPath` right.** Git silently runs no hook, or another worktree's, when
`core.hooksPath` is absolute, set per worktree, or names a missing folder. Name the hooks folder in
`queuekeeper.json` and `qk doctor` sets and repairs it:

```json
"gitHooks": "tools/repository/hooks"
```

`qk doctor --hooks` does only that, in about a second, for a session-start hook. It exits 0 when
nothing is left wrong and 1 when a warning remains:

```json
{"type": "command", "command": "python3 scripts/qk doctor --hooks", "timeout": 15}
```

### Changes that build on each other

Queue dependent pieces together, in order, instead of landing and waiting for each in turn:

1. Give each piece its own branch, holding the pieces before it.
2. Run `qk land BRANCH` for each, oldest first, without waiting in between. The branches need
   different names, since landing a branch again replaces its earlier entry.
3. Follow them all with `qk queue wait ID ID ...`, which exits 0 when each has landed.

They usually ride one gate, or a later piece gates stacked on the earlier one on another Mac. Each
commit lands once: where an entry ahead already holds some of a branch's commits, `qk land` and the
queue apply only the rest on top of it, so that a later commit of yours that edits the lines beside
an earlier one is no conflict.

A commit is held only when it is the same commit, by its ID, or when the queue itself replayed it
from a branch refreshed by merging `main`. A commit you cherry-picked or rewrote is another commit,
applied like any other.

`qk land` records which queued entries a branch is built on and says so: `ID holds commits of ...`.
**If one of those entries comes back, the later one comes back too**, and none of its commits land:

- the earlier entry **fails or conflicts** and is sent back, on its own or out of a bisected batch;
- it is **withdrawn** with `qk queue remove`, or a pull request's entry is taken out;
- it is **replaced**, because its branch was landed again, even if the new tip still holds the
  shared commits.

The later entry's reason names the earlier one. To land it, say so again: rebase it onto what you
mean to land, such as the replaced piece's new branch, or run `qk land` on it as it is, which lands
every commit it holds. An entry is built on another only when it has commits beyond that one's. A
piece queued again with a fix does not depend on the later pieces that still hold its old commits.
The record covers entries waiting when you run `qk land`: a branch queued after an earlier piece
came back lands whatever it holds. `qk land --wait`, waiting before it can queue a branch, keeps
the record until it does. `qk land --front` takes the commits of the entries it goes ahead
of with it, but still comes back if one of them does first.

### Changes main's copy judges

Some of what judges an entry comes from `main` or the project's main checkout, not from the entry.
A change to one of these pieces is judged by the old copy, so an entry that changes the piece and
starts relying on the change in the same commit is refused, though it is right. Land it in two
steps: the change to the piece alone first, then, once that is on `main`, what relies on it.
Queuing them together as [changes that build on each other](#changes-that-build-on-each-other)
does not help, since the second is still judged by `main` as it was.

- **Preflight lanes.** `qk land` runs the lanes `main`'s `queue.preflight` lists, as `main` has
  them, on the entry. To remove or replace a preflight lane, or what it reads, land the change to
  `queue.preflight` and the lane first. A refusal by a lane the entry drops or changes says so, and
  `qk land` refuses at once, queuing nothing, an entry that deletes a lane `main` lists, which the
  round would otherwise fail with `No configured lane`. Land the `queue.preflight` change with the
  lane kept, then delete the lane, its script and what it reads in a second landing.
- **Plugins loaded from inside the project**, such as `{"module": "NAME", "path": "src/python"}`.
  A lane in a linked worktree, the queue's checkout included, loads them from the main checkout.
  A rejected entry that changes such a folder is told that main's copy judged it.
- **A pre-push hook outside the queue's checkout.** When `core.hooksPath` is absolute and names
  the main checkout's hooks, the worker runs that copy. Keep what it reads working for one landing
  and drop it in a second. A send-back for its refusal names the folder it ran from.

### Giving a wide change its own round

Use `qk land --alone --wait` for a change whose files keep colliding with other work. It keeps its
place in line and gets a round of its own on the project's usual checks. Queuekeeper checks the
submission against `origin/main`, then integrates it again after older entries settle.

Once that entry is queued, later submissions that change any of its paths wait for it. For a
move, both the old and new paths are held. A plain submission reports the holding entry and
the path. A submission with `--wait` waits for that entry and checks the queue again. Disjoint
submissions can still join the queue.

The paths are held while the entry is queued, testing or awaiting publication. It releases
them when it lands, comes back, or is withdrawn with `qk queue remove ID`. If earlier work
lands changes that conflict with it, Queuekeeper sends it back for a rebase as usual. The
same tip follows the existing entry. Withdraw it before changing its options or replacing it
with a different commit. An entry that uses `--alone` cannot also use the emergency options.

### Emergencies

These are for a fix that cannot wait, never routine, and never for a flaky test.

- `qk land --front` tests an entry next, as a batch of its own, ahead of everything waiting. A
  running gate finishes first. When `origin/main` exists, the submission checks against it alone.
  Once the fix lands, waiting entries that conflict with it come back for a rebase. `--why` is
  optional.
- `qk land --no-gate --why "..."` lands the entry alone, in its turn, with only the preflight lanes
  and the pre-push hook. The reason is required and recorded in a `Landed-without-gate:` trailer,
  and status lists the commit as ungated until a later gate covers it. Tell the owner you used it
  and why.
- With both flags, the entry lands next. It overtakes a round whose gate is still waiting for
  admission; a gate that has started finishes first.

An entry that is already queued can be moved to the front by its ID:

```sh
qk queue front ID --why "repair the lane every waiting entry needs"
```

This does what `qk land --front` does. A gate already running finishes first, and the entry still
gets its full gate, unless it was queued with `--no-gate`. `--why` is optional, but `qk queue status` shows it to the sessions whose entries
now wait longer. It exits 1, and changes nothing, for an entry that is already testing or settled, or
that was queued with `--alone`. Of several entries put first, the one submitted first goes first.

Running the same flags again on an entry already queued updates it, too.

`qk queue status` lists waiting entries in the order the worker takes them: a batch that passed, the
entries being tested, those put first, then the rest, oldest first. One thing can still change that
order: a docs-only entry may go ahead of code in a round on the docs lanes, which the landing
estimates count.

Push to `main` by hand only when `qk land` cannot be used, such as a broken queue, or with the
owner's approval, and report it with its reason. The queue takes a hand push as it comes.

### Closing a queue for maintenance

Maintenance that needs an empty queue, such as moving its state or taking a Mac away, closes the
queue first. Checking that the queue is idle and then acting on it would leave a gap where a new
entry could arrive.

```sh
qk queue close --why "moving the queue's state" --for 2h && {  # refuse new entries for up to 2 hours
  until qk queue status --idle; do sleep 30; done              # let the worker finish what it has
  # ... the maintenance ...
  qk queue reopen
}
```

- **Idle means nothing left to land.** `qk queue status --idle` exits 0 once no entry is queued,
  testing or passed, so no push is pending. A worker may still run then: after its last landing it
  waits to move the shared checkout, `~/Development/queuekeeper`, to `origin/main` until no process
  runs from it, which can be another project's queue worker for as long as its gates take. That
  waiting does not block maintenance, and `qk queue status` says so under it:

  ```text
  worker: running
    waiting for the shared checkout to follow origin/main once nothing runs from it, for 40m41s
      held by the queue worker for example-project, PID 26815, running 84m49s
      this waiting does not block maintenance: no entry waits or tests and no push is pending, so `qk queue status --idle` exits 0
  ```

  Maintenance that itself moves, replaces or edits the shared checkout is the exception: wait
  until `qk queue status` no longer shows that waiting, or the worker's next try may meet the
  maintenance half done. Maintenance on the queue's state or a Mac does not
  touch the checkout and need not wait.

- **A shared checkout left behind is reported.** The worker moves the shared checkout only when
  it is on `main`, clean and holds no commit of its own. When a landing leaves it behind
  `origin/main` for any of these reasons, or for processes running from it, `qk queue status`
  says how many commits behind it is, for how long, over how many landings, and why. For
  uncommitted changes it names the paths and what to do:

  ```text
  the shared checkout /Users/me/Development/project is 7 commits behind origin/main, left as it is for 2843m10s over 6 landings: it has 1 uncommitted changed or untracked path: docs/terms.txt
    next: commit the changes on a branch in a worktree and land them through the queue, or restore them (`git -C … restore -- PATH`, and delete untracked files); then the next landing fast-forwards it, and `git -C … merge --ff-only origin/main` does now
  ```

  `qk queue status --json` carries the same as `sharedCheckout`, with `cause`, `behind`,
  `paths`, `words` and `next`. `qk queue doctor` reports it as a `shared checkout behind` finding
  when a person must settle it, and as a note when it waits only for runs from it to end. Both
  stop once the checkout reaches `origin/main`, whether a landing or a person moved it.
  Session worktrees under the checkout's `.claude/worktrees/` never hold it back, even where
  that folder is not ignored, and the fast-forward leaves them and their files as they are.
  The `git fsmonitor--daemon` that Git starts for a session's worktree holds only directories above
  that worktree open, so it does not hold the checkout back either; a process with a working
  directory, an open file or an argument inside the tree still does.

- **Every project's main checkout follows its landings too.** After each landing, a project's
  queue fast-forwards its main checkout under the same rules, so that the sessions the Claude app
  cuts from that local `main` start current. A project whose `main` sets
  `"queue": {"followLandings": false}` leaves its checkout for a person to move. Then a landing
  that leaves that checkout on `main` and behind `origin/main` is reported by `qk queue status` as
  `the main checkout … is N commits behind origin/main`, with how to move it and how to have it
  followed, and by `qk queue doctor` as a note.

- **A closure has a deadline.** It lasts an hour unless `--for DURATION` says otherwise, for
  example `--for 30m` or `--for 2h`. The longest allowed is 24 hours. When the deadline passes,
  the queue reopens by itself, so a session that crashes or forgets to reopen cannot block every
  landing. The journal records this as `queue.lapsed`.
- **Renew a closure for longer maintenance.** `qk queue close --extend [--for DURATION]` moves
  the deadline to DURATION from now (an hour by default), like a lease renewal. A long
  maintenance script runs it inside its wait loop. `--extend` exits 1 when the queue is not
  closed, including once the closure has lapsed. A second `close` without `--extend` exits 1 and
  leaves the first closure, and its deadline, unchanged.
- **A closed queue refuses new entries** with exit 1:
  `COMMIT is not queued: the queue is closed to new entries by WHO since WHEN (AGE ago): WHY`.
  The refusal then says when the queue reopens by itself. The JSON `recovery` gives the
  deadline as `reopensAt` and suggests `qk queue closed --json`.
- **`qk queue closed` says whether the queue is closed:** by whom, why, how long it has been
  closed, and when it reopens by itself. It exits 0 while the queue is closed and 1 while it is
  open, so `while qk queue closed; do sleep 30; done` waits for the reopening. With `--json` it
  gives `closed`, `closure`, `closedSeconds` and `reopensInSeconds`.
- **Entries already queued still reach their verdict.** Closing is not a hold: `qk queue resume`
  leaves a closed queue closed, and `qk queue reopen` clears no hold.
- **`qk queue status` shows the closure** on its second line, with its deadline. In `--json` it
  is `closed`, which is null while the queue is open. `qk queue doctor` reports a closure as a
  finding and says if the worktree it was closed from is gone. The dashboard shows it under
  attention.
- **Whoever closed the queue reopens it** when the maintenance is done. If that session is gone,
  any session may run `qk queue reopen`. A session whose entry was refused waits for the queue to
  reopen, then lands again.

### Postflight lanes

A project can have the queue run some of its lanes after each landing, such as one that rebuilds a
review copy of its product from the newest `main`. List these postflight lanes in `queue.postflight`
on `main`. They are the counterpart of [preflight lanes](#preflight-lanes) with one difference:
a preflight lane can refuse an entry, but a postflight lane runs after the entry has landed and can
never affect the queue.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-book",
  "plugins": [],
  "queuekeeper": {"minimum": "2.1.0"},
  "lanes": {
    "gate": {"command": ["scripts/test.sh"], "timeout": 1800},
    "latest": {"command": ["python3", "tools/build/build_latest.py"], "timeout": 3600}
  },
  "queue": {"postflight": ["latest"]}
}
```

- **They run at the landed revision.** Once the queue confirms a landing, it reads
  `queue.postflight` from that commit and requests each listed lane. Each attempt runs in its own
  detached worktree at that commit, as `qk run --here LANE` would, admitted on this Mac by its
  `resource`. The runner is detached from the worker. The project's main checkout may be dirty,
  on another branch, in use, or configured with `"followLandings": false`.
- **Keep durable outputs outside the worktree.** Use the existing
  `QUEUEKEEPER_PROJECT_CHECKOUT` environment variable for the path to the project's main checkout
  on this Mac. Read source and build scripts from the postflight worktree. Write durable outputs
  to a project-selected destination, for example a sibling folder of that main checkout. The
  queue removes an empty, clean postflight worktree after its attempt. A worktree with changes
  or generated files is retained, including ignored files. Interrupted worktrees are retained
  for investigation; a recovered attempt uses a fresh worktree.
- **They never hold or fail the queue.** A lane that fails is recorded and shown by
  `qk queue status`, with its actual commit and log. Each attempt has its own log in
  `.git/queuekeeper-queue/logs/postflight-LANE-COMMIT-ATTEMPT.log`. The runner's own lines are
  in `postflight.log` beside it. `qk queue status --json` carries the record as `postflight`,
  with each lane's newest requested revision (`wanted`), `running` attempt, `last` completed
  attempt and, when applicable, `interrupted` attempt. It is `null` when none are configured
  and none ran.
- **Landings faster than the lanes coalesce.** A lane already running finishes at its pinned
  commit, then runs once more at the newest requested commit. Its source and configuration
  stay at the same revision throughout admission and execution.
- **Interrupted work recovers when the worker starts again**, including an idle queue's
  launcher check. To restart pending work yourself, run `qk queue resume`. A stopped attempt
  is recorded and the newest pending revision runs afresh. Ordinary failures wait for another
  landing or an explicit `qk queue postflight-retry LANE`, which retries the latest requested
  unsuccessful revision. A passed revision cannot be retried with this command.
- **Required version:** Queuekeeper 2.1.0 (the release after 2.0.0), including the changes in
  vocaro/queuekeeper#589.

- **The `provision` lane can't be listed**: a lane that needs it runs it first. Each listed lane
  must be configured, and none may be listed twice.

### Entry names

Entry IDs look like `qk7318-issue-123-fix-share-sheet`: `qk`, a random four-digit number, an
`issue-N-` prefix when the branch or commits reference an issue in this repository, and a slug of
the branch name (without an `agent/` or `codex/` prefix) or of the commit subject. A commit's closing
keyword, such as `Closes #123`, takes priority over other mentions, and then an issue named in a
trailer at the end of a commit message, such as `Refs #123`, takes priority over one mentioned in its body.
The trailers are the message's last paragraph and the paragraphs just before it made only of trailer lines,
so `Refs #123` in a paragraph of its own above `Co-Authored-By:` still counts.

### A project's first landing

The commit that adds a project's `queuekeeper.json` lands through the queue like any other, with
`qk land --wait`. The queue normally reads settings from `origin/main`, so that no branch chooses
its own gate; until `main` has a `queuekeeper.json` naming lanes, it reads the entry's for that
landing alone, and says so. After that commit lands, every later entry is gated by `main`'s
settings.

Settings that loosen what the queue checks count only from `main`, even on the first landing:
`queue.hookCoveredBy`, `queue.unread`, `queue.preflight`, `queue.quick`, `queue.fullRun`,
`queue.addOnlyJson` and each lane's `inputs`. Land the configuration through the full checks once. A preflight
lane takes effect after its configuration reaches `main`.

A repository created empty has no `main` at all. Its first `qk land` creates it: the worker gates
the entry's commit alone, on its own `queuekeeper.json` as above, runs the pre-push hook, and
pushes that commit as `main` only while `origin` still has none, so nothing ungated lands and
nothing is rewritten. Until then:

- a commit without a `queuekeeper.json` naming a gate lane is refused, exit 1;
- only one entry waits to create `main`; another is refused naming it, and `qk land --wait`
  waits for it, then lands on the `main` it made;
- `--no-gate` is refused;
- a `main` someone pushes while the gate runs sends the entry back into the queue, which lands it
  on top of that `main`.

### When main's configuration can't be read

A Queuekeeper release can refuse a setting that it only warned about before. A project whose
`main` still has that setting can't have its `queuekeeper.json` read from `origin/main`. Then
`qk land` says that the fault is in `origin/main`'s file, not the entry's, and names the setting.

- **An entry that fixes it lands through the queue.** When the entry's own `queuekeeper.json`
  reads, the queue gates that landing, and the round's batch, by the entry's file, as for a
  project's first landing. It says so. The settings that loosen what the queue checks still count
  only from `main`, so they are left out. `main`'s file is used again from the next landing on.
- **Any other entry is refused**, since its own file is `main`'s, unchanged. Land the fix first.
- **A branch that is behind** is told to rebase instead, when `main`'s file changed after the
  branch left `main` and the branch's own copy from that point still reads. A branch's
  Queuekeeper can predate a key that `main` added since, and rebasing brings in the code that
  knows it.

## Lanes and admission

### Lanes

A lane is a named command in `queuekeeper.json`, with a timeout and a statement of what it needs
from the Mac. `qk run LANE` runs one, for an agent or for the queue.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-app",
  "plugins": [],
  "lanes": {
    "unit":    {"command": ["qk", "unittest", "-s", "tests"], "timeout": 1800},
    "ui":      {"command": ["scripts/ui-tests.sh"], "timeout": 3600, "unlockedScreen": true},
    "measure": {"command": ["scripts/benchmarks.sh"], "resource": "exclusive"},
    "gate":    {"parallel": ["unit", "ui"], "unlockedScreen": true, "budgetMinutes": 20}
  },
  "queue": {"lanes": ["gate"]}
}
```

The most useful settings:

| Setting | What it does |
|---|---|
| `timeout` | Seconds before the lane ends as unmeasured; 2 hours when unset ([Time limits](#time-limits-and-the-gates-budget)) |
| `parallel` | Makes the lane a *group* that runs its members side by side under one admission ([Lane groups](#lane-groups)) |
| `jobs` | How many of a group's members run at once; all of them by default |
| `failFast` | Ends a group at its first failed member ([Lane groups](#lane-groups)) |
| `resource` | `"exclusive"` for timing measurements that need the Mac to themselves; `"self"` for a script that admits its own parts |
| `wholeHost` | The lane starts its own parallel jobs and needs the whole Mac |
| `width` | The lane starts N parallel jobs and needs N of the Mac's slots, not the whole Mac: a number, or `"jobs"` to read it from the lane's own `qk unittest --jobs` or a group's `jobs` ([Choosing the request](#choosing-the-request)) |
| `here` | Why the lane runs only on this Mac, such as a physical device ([Keeping work on this Mac](#keeping-work-on-this-mac)) |
| `unlockedScreen` | Runs only on a Mac whose screen is unlocked ([Screen lock](#screen-lock)) |
| `holdReason` | A foreground lane's reason, in words, for a `timeout` over an hour; without one, admission warns of the long hold on every run |
| `labels` | Runs only on a Mac whose settings give it every label, such as `["unity-license"]` |
| `isolation` | Requires a [clean VM](#requiring-a-clean-vm). Selecting the lane requires a compatible executor (exit 78 if unavailable) |
| `compileFirst` | A build command run before the tests, in the same admission ([Compiling before the tests](#compiling-before-the-tests)) |
| `minimumTests` | Rarely needed: a typed floor beside the [count from history](#test-counts), which already fails a whole run that executes fewer tests than the lane's last pass on main |
| `exactTests` | With `minimumTests`, a whole run must execute exactly that many, for a lane that picks its tests by name |
| `arguments` | `false` refuses `qk run LANE -- ARGUMENTS` for a lane that selects its own tests |
| `budgetMinutes` | Warns when the gate's median time drifts past this target, naming the slowest parts |
| `inputs` | For a gate lane, the globs of the paths that affect it; a change to none of them skips it ([Gate lanes chosen by changed paths](#gate-lanes-chosen-by-changed-paths)) |
| `failedTests` | Lets the queue rerun a non-Python lane's failed tests ([When a batch fails](#when-a-batch-fails)) |
| `stall` | Reports, and optionally stops, a lane that has gone quiet ([Time limits](#time-limits-and-the-gates-budget)) |
| `timing` | Warns while a lane runs past its usual time, and optionally fails it past a threshold ([Time limits](#time-limits-and-the-gates-budget)) |
| `targetMinutes` | How long the lane is meant to take, inside its `timeout`; a run that ends past it warns, naming the lane, its time and its target ([Time limits](#time-limits-and-the-gates-budget)) |
| `unmovedMinutes` | How long the files the lane's admitted work writes may go unchanged before `qk queue doctor` notes its holder as unmoved, in place of the measured or default bound; report only ([Who holds and who waits](#who-holds-and-who-waits)) |
| `testAllowance` | Seconds the lane's own script allows one test, shown in a direct run's clock on another Mac ([Following a direct run](#following-a-direct-run-on-another-mac)) |
| `notice` | What an agent is shown when the lane's timeout, stall bound or timing threshold stops it |
| `testMap` | `true` or `{"maxCommits": N}` on a `qk unittest`, `qk apple xctest` or supported `qk apple simulator-tests` lane: the merge queue's gate runs only the test classes a batch's changes reach by a recorded map of what each class used ([Test classes chosen by a function map](#test-classes-chosen-by-a-function-map)) |
| `disk` | `{"startFreeGB": N}`, the lane's own free-space floor before admission ([Free disk space](#free-disk-space)) |

[`src/python/queuekeeper/queuekeeper.schema.json`](../src/python/queuekeeper/queuekeeper.schema.json) lists every setting.

- **Arguments.** `qk run LANE -- ARGUMENTS` appends arguments to the lane's command, to run some
  of its tests. A lane with `"arguments": false` refuses them at once, with exit 2.
- **Results.** Each lane's command finds an empty folder of its own in `QUEUEKEEPER_RESULTS_DIR`
  for transcripts, result files and failure records. Read the variable rather than naming a path,
  since a group's members each get their own. Whatever is written there comes back from another
  Mac however the run ends, and a whole lane's results are kept by commit beside its receipt.
- **Node's test counts.** `QUEUEKEEPER_NODE_REPORTER` names the reporter that records what
  `node --test` ran ([A Node test lane](#a-node-test-lane)).
- **Where the project is.** A lane's command finds the project's main checkout in
  `QUEUEKEEPER_PROJECT_CHECKOUT` wherever it runs.
- **Queuekeeper's own command.** A command whose first word is the bare word `qk`, such as
  `["qk", "unittest", "-s", "tests"]`, runs Queuekeeper itself. `qk run` starts it as the selected
  Queuekeeper checkout's `bin/qk` with `--project`. That checkout is the one `QUEUEKEEPER_ROOT`
  names, else the one running. The command is made on the Mac that runs the lane, so a lane
  sent to another Mac runs that Mac's checkout. A project's own `scripts/qk` copy does not take
  the bare word. Queuekeeper recognizes its own command by a word named `qk`. That is how it reruns
  a failed test alone and runs `qk run LANE -- NAME`, so a project script that starts
  Queuekeeper for a lane must be named `qk` too, such as `scripts/lane/qk`. A script inside a lane
  can call the installed `qk`: any checkout's `bin/qk` hands over to the checkout that
  `QUEUEKEEPER_ROOT` names, such as the merge queue worker's copy, when that is another checkout.

### Receipts and outcomes

Each run of `qk run LANE` writes its log, `.build/queuekeeper/LANE/run.log`, and a receipt,
`source.json`, beside it: the commit and a hash of any uncommitted changes, the command and
arguments, the exit status and outcome, the Mac, the wait for admission, the Python, the test counts and the
Mac's load while it ran. The load is read from admission to the run's end, never during the wait,
and the summary's `load:` line gives its highest and last one-minute load, the number of readings
and the highest CPU busy share, passed or not. A lane or lane group sent with `qk remote run` keeps
that Mac's receipt under `result.receipt` and ends with a `remote: load on MAC` line saying the
same. Whole-lane runs on a clean commit are also kept by commit in the
repository's Git directory, so any worktree can ask whether that commit already passed a lane.
`qk admit -- COMMAND` writes the same receipt, without a log, to `.build/queuekeeper/admit/`, and
the next admitted command replaces it: copy it when it is evidence.

The next `qk run` of the lane replaces `.build/queuekeeper/LANE`, but not a run that did not pass:
when a run ends failed, unmeasured, stopped or not started, it copies its log, receipt and results
into `.build/queuekeeper/.runs/LANE/TIME-PID/` and says where on a `kept:` line before its
`receipt:` line (the results are hard links where the disk allows). The latest run of the lane is
still in `.build/queuekeeper/LANE`, which the queue, the dashboard and `qk remote` read. A passing
run is not copied. Kept runs stay until the worktree is removed. The paragraph on runs of a lane that overlap, below, says which goes.

When the run's own receipt identifies its Queuekeeper checkout, the summary gives its revision
and the digest of any working changes. The merge queue retains this line in its lane log, so you
can compare it with a previous gate even after the local receipt has been replaced. For a dispatched
run the line comes from the execution Mac's receipt.

The summary's `Python:` line and the receipt's `pythons`, a list of `path` and `version`, name the
Python that `qk unittest` ran the lane's tests on, its `--python` if it has one, or that Queuekeeper
started the lane's `qk` command with. A group has them for each lane, under `lanes.NAME`. A lane whose command finds an
interpreter of its own has neither, since Queuekeeper does not know which it was. `qk unittest` also
prints its Python on the line before its own summary, in a lane or not.

| Outcome | Exit | When |
|---|---|---|
| `passed` | 0 | The command exited 0 and ran enough tests |
| `failed` | the command's; 2 for too few tests | The command failed, or exited 0 with too few tests |
| `failed`, before tests | 4 | The log shows no test started, such as a project that could not be generated; the summary quotes the last error |
| `build-failed` | nonzero | The lane's `compileFirst` step failed; no test ran |
| `unmeasured` | 3 | The command exited 3, a test reported itself unmeasured, the `timeout` stopped it, or the checkout moved to another commit during a run on this Mac ([why](#how-the-code-gets-there)) |
| `not-started` | 127 | The command could not start, such as `python3` given a file the checkout lacks |

A command that cannot measure something, such as a timing check voided by load, exits 3 and says
why in a log line beginning `Unmeasured:`, which the queue quotes in a hold. A run that failed
without naming a test ends its summary with the last lines its command printed.

### Test counts

Queuekeeper reads executed and skipped test counts from XCTest, Swift Testing, unittest, pytest,
`cargo test` and `qk unittest` output in the lane's own log. Skipped tests ran nothing and never
count toward a floor. What a test prints under `qk unittest` counts nothing and marks nothing failed or
unmeasured: `qk unittest` puts it between two `queuekeeper: printed by tests:` lines, and
states there what unittest itself reported, so a test's skip whose reason begins `Unmeasured:` leaves the
run unmeasured with or without `-v`. Under another runner, such as a bare `python3 -m unittest` or
pytest, a printed line is read as that runner's own. For `cargo test`, each test binary's `test result:` line counts,
documentation tests among them: its passed and failed tests are executed, its ignored tests are
skipped, and tests a name filter left out count for neither. `cargo nextest` output is not read.
A Swift Testing skip or cancellation is read from the first line of its reason, so a reason of several lines counts
as one skip and leaves the run unmeasured when it begins `Unmeasured:`. That word on a later line alone does not.
A test runner that writes [lane-result records](developer_guide.md#the-lane-result-record) is read
from them instead for what it ran, whatever its log says of the same tests. Queuekeeper ships a
reporter that writes them for [Node's own test runner](#a-node-test-lane). A record of the lane's
own that is incomplete, unreadable, or holds an unmeasured or a failed test leaves a run that exited
0 unmeasured.
With no number in `queuekeeper.json`:

- **A run that reports a count must run at least one test.** One whose every test skipped fails.
  A lane whose log reports no count, such as a spelling check, is held to nothing.
- **A whole run must run as many tests as the lane's last passing whole run on `main` on the same
  Mac.** A Mac with no such run is held to the newest on any Mac, by the tests it selected (executed
  plus skipped), so tests that skip on only one of the two Macs do not count against it. A run that
  falls short fails with exit 2, naming the count, the Mac, the commit and the receipt to compare
  with. A count that rises needs nothing. When no eligible receipt exists on any Mac, the run has
  no history floor. Runs with arguments skip the history check.
- **A fall that `main` already shows is not held against a run.** A Mac's own last pass can predate
  commits `main` has taken since. When another Mac's whole run passed at one of them, at or below the
  run's base on `main`, that Mac's own newest pass at or below the baseline selected exactly what the
  baseline selected (the same executed plus skipped, both skipped counts recorded), and this run reaches
  the tests that run selected (executed plus skipped), less those this run skipped, the run passes and
  says so. A Mac that selects fewer tests, or has no such pair, excuses nothing. A run that falls below
  that count, or has no such pass to compare with, still fails, and its message names the commits `main`
  took since the pass it was held to. In the merge queue, a lane that is not `qk unittest` and fails so
  holds the queue for a session, sending back no entry, only when the commits `main` took since that pass
  remove test definitions (Python `def test`, Swift `func test`, Kotlin `fun test`, Java `void test` or
  `@Test`) and no entry of the batch does; add `Tests-Removed: LANE` to a commit, as the message says.
  Otherwise, or on any doubt, the entry that removes tests is sent back, or the batch bisected, as before.
- **Devices with selections of their own are each held to their own count.** Where a lane uses
  `qk apple simulator-tests --device-test-arg`, the total and each device's count are compared with the
  same earlier run, so a test that stops running on one device is caught even if another device
  gained one. The message names the device, as in `ios-tests on iPhone-17-Pro executed 99 tests`.
  A `Tests-Removed: LANE` trailer covers every device, so moving a test from one device to another
  needs one. A device taken out of the lane counts as having executed none. Three cases compare the
  total alone: the first run after a lane adopts the option, a run after it drops the option, and a
  lane with `"exactTests": true`, which is held to its typed number and not to history. Adopting the option
  to run fewer tests in all lowers the total, so that commit needs the trailer.
- **A whole lane group checks each member's count independently.** Each member reads its counts
  from passing whole runs of that group on `main`. The same checks apply with `--serial` and
  when an outer gate invokes the group. The group's whole, passing parallel runs supply baselines.
  A run with member-selection arguments or `--serial` leaves those baselines in place.
  A passing whole group with skips can name a private artifact in its receipt's `skipEvidence` field.
  For a group run here, look in `.build/queuekeeper/GROUP/results/`. For a direct dispatch, look
  in its private dispatch directory under `results/`, or under `results/GROUP/` when the group
  ran inside the dispatched lane. A receipt kept by commit names the sibling `keptResults`
  directory containing the artifact.
  Each affected member records its reported count, up to 256 identities and any reasons its
  runner printed. `matches-count` means the number of retained identities equals the reported
  count. `aggregate-only` means the parser found no individual identities, and `partial`
  indicates incomplete, repeated or truncated detail. Repeated identities are recorded once
  because a log can include retries. The artifact is limited to 2 MiB and follows the usual
  results retention rules. The count check uses the receipt's counts.
- **Removing tests on purpose** takes a trailer in any commit of the change, naming each lane whose
  count falls, or `*` for every lane:

  ```text
  Tests-Removed: gate, unit
  ```

  For a group, name the member whose count fell. A lane that runs other lanes, such as a gate that
  runs a group, counts their tests in its own total, and that total needs no trailer of its own when
  the named lanes explain its fall: it fell by no more than they did together. So a commit that
  removes 10 tests from each of three lanes names those three, and the gate passes even though its
  total is lower. The run says so, as in `which the lanes within it explain`. A total that fell
  further fails and says how many tests the named lanes leave unexplained: those were lost in the
  gate's own tests, so find them, or name the gate too if they were removed on purpose.
  `Tests-Removed: gate` alone still covers any fall of the gate's total, but not a fall of a lane
  within it, which is held to its own count. A named lane explains only a fall measured since the
  gate's last passing run, and a device's fall explains only the same device's count in the gate.
  Two cases still want the gate named: a lane within it that did not run because the queue reused
  its earlier pass, and a lane that runs in an isolated environment.

  Git reads it only as a trailer: a line in the message's final paragraph, beside lines such as
  `Co-Authored-By`, with no blank line between them. A `Tests-Removed:` line in an earlier paragraph
  counts for nothing, and the refusal names each commit that has one there and says to move it.

  In the merge queue, a gate that falls short sends back the entry that removes tests without
  this trailer, and the rest of the batch gates again without it.

`minimumTests` is a typed floor for a lane that must not fall below a number even on a Mac with no
pass yet; most lanes need none, since a typed floor drifts. A lane that picks its tests by name sets
`"exactTests": true` beside it, so a whole run must execute exactly that many, and the error names
the count to set. `qk run --expect N LANE` requires exactly N of one run ([Verifying](#verifying)).

A gate that writes each step's output to a separate log leaves no count in its own; print the
steps' output to the lane's output too, or the lane is held to no count.

#### Correcting a group member's baseline

When the owner has reviewed a count discrepancy, a passing whole standalone run of the member
can correct the group's baseline on the Mac that ran it. Use the checkout that kept both
receipts, with an up-to-date `origin/main`. The receipts must be for the same clean published
revision and execution Mac. The standalone command must match the configured group member at
that revision and select the same total, with the difference in execution accounted for by skips.

```sh
qk test-count correct GROUP MEMBER --baseline FULL_SHA --mac EXECUTION_MAC --reason "Reviewed evidence reference" --dry-run
```

Review the displayed counts and receipt paths, then repeat without `--dry-run` to record the
correction. Queuekeeper keeps both original receipts and writes a separate audit record with
their snapshots, hashes and the reason. The next whole gate checks the corrected count for that
member on that Mac. A further shortfall still fails. A newer eligible group receipt takes
precedence through the normal history lookup.

#### A count every pass had too high

When Queuekeeper itself starts counting a skip it used to miss, every pass the lane has kept is too high by the
same number, so the lane's next whole run can fall short though no test was removed. In the merge queue
that sends back entries that did nothing wrong. A Mac whose own last pass is older than another Mac's is excused, as
[above](#test-counts); the Mac with the newest pass, or the only one, is not. This happens to a lane with Swift Testing tests that are skipped
with a reason of several lines, which used to count as executed (vocaro/queuekeeper#674). To settle it, first
upgrade Queuekeeper on every Mac that runs the lane, since a pass by an older one keeps the higher count. Then:

1. In the failed run's log, count the lines such as `➜ Test NAME skipped: "...` whose reason does not end on that
   line. The run must fall short by exactly that many. If it falls short by more, find what else stopped running.
2. Land a commit with a `Tests-Removed: LANE` trailer whose message says that the tests are skipped, not removed.
   One such commit settles every Mac, and each Mac's next whole pass on `main` becomes its baseline. A lane
   with `"exactTests": true` needs its `minimumTests` lowered instead.

[Retiring the baseline](#retiring-an-inflated-baseline) fits only a lane with one or two kept passes: it uncovers
the pass below, which is as much too high.

#### Retiring an inflated baseline

A pass can set a count higher than the lane's selection gives, as when a sharded simulator run
executed a whole bundle that the lane's `-skip-testing` arguments leave out (vocaro/queuekeeper#504).
Every later whole run on that Mac then falls short. Nothing was removed, so a `Tests-Removed`
trailer would say what is not so. Once the owner has reviewed the run, retire it as a baseline:

```sh
qk test-count retire LANE --baseline FULL_SHA --mac EXECUTION_MAC --reason "Reviewed evidence reference" --dry-run
```

Name a group's member as LANE with `--group GROUP`. Run it in the checkout that kept the run, with
an up-to-date `origin/main`, or from elsewhere with `qk --project PATH test-count retire ...`: a bare `qk`
works on the project of the folder it starts in. Only the lane's current baseline on that Mac can be retired. The dry
run shows its counts and the kept run that will be held as the baseline next; repeat without
`--dry-run` to record it. Queuekeeper keeps the run and writes an audit record with a snapshot of
it, its hash and the reason. A retired run is no baseline on any Mac. If the run below is inflated
too, retire it next. With no run below, the next whole pass on `main` sets the count.

#### Lines that `swift test` loses

**Before Swift 6.5, `swift test` can drop about 8 KB of its tests' output and still exit 0**, with no notice.
SwiftPM reads that output 4,096 bytes at a time and discards a read that ends inside a character, such as the
`➜` or `✔` that begins a Swift Testing line. SwiftPM's release branches from 6.0 to 6.4.4 have the defect
([swift-package-manager#10647](https://github.com/swiftlang/swift-package-manager/pull/10647) fixes it in 6.5).
`swift --version` says which one a Mac has. `xcodebuild` and `qk apple simulator-tests` do not read tests' output
through SwiftPM.

A lane that runs `swift test` directly is counted from that output, so there:

- **A lost skip line counts the skipped test as executed.** The run passes with a count one too high, and once
  that is the Mac's baseline, later whole runs fall short by one although nothing was removed. A lost
  `Unmeasured:` cancellation also reads as a pass.
- **A lost run total leaves out every Swift Testing test**, so the run itself falls short. Run it again.

**Use [`qk apple xctest`](#qk-apple-xctest) for these lanes.** It puts back what `swift test` lost. A lane that must call
`swift test` can pass `--event-stream-output-path FILE --event-stream-version 0`, which makes the tests write
every result to FILE without going through SwiftPM. Queuekeeper does not read FILE, so the lane's command has to
print the missing lines itself: the `messages` of `testSkipped`, `testEnded` and `runEnded` events, each after
its mark, as in `➜ Test NAME skipped: "REASON"`. Leave `--quiet` out of a counted lane: with it `swift test`
prints no skip lines at all, and every skipped test counts as executed.

If a wrong count is already the baseline, compare the kept run's log with a later one to confirm that a skip line
is missing, then [retire that baseline](#retiring-an-inflated-baseline) and run the lane again. A
`Tests-Removed` trailer is the wrong remedy, since no test was removed.

### Compiling before the tests

A lane whose tests need a build first names that build in `compileFirst`:

```json
"mac-tests": {
  "command": ["scripts/app.sh", "mac-test-unsigned"],
  "compileFirst": ["xcodebuild", "build-for-testing", "-project", "app/App.xcodeproj", "-scheme", "App",
                   "-destination", "platform=macOS", "-derivedDataPath", ".build/native-tests",
                   "CODE_SIGNING_ALLOWED=NO"],
  "resource": "heavy", "timeout": 3600
}
```

It runs on the lane's Mac, in its one admission and within its `timeout`, before the command;
arguments after `--` go to the command alone. A failed build ends the run as `build-failed`, and a
passing build's output goes to `compile.log` so `run.log` holds only the tests. A `self` lane
cannot have the step, and a group runs its members without theirs. `qk apple xctest` and
`qk apple simulator-tests` compile first already. For `qk admit`, chain the two in one admitted job:
`qk admit -- bash -c 'BUILD && TESTS'`.

### Requiring a clean VM

**Isolated execution requires an explicitly enabled compatible provider.** An ordinary lane
keeps running natively with no new installation. To declare a separate check without changing
what lands, leave it out of `queue.lanes`. Here the queue still runs only `gate`.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-app",
  "plugins": [],
  "lanes": {
    "gate": {"command": ["scripts/unit"], "timeout": 600},
    "install": {
      "command": ["scripts/check-install"], "timeout": 600,
      "isolation": {"kind": "clean-vm", "profile": "cli-v1"}
    }
  },
  "queue": {"lanes": ["gate"]}
}
```

- `kind` is `clean-vm`, the only kind: a fresh disposable clone of a specific approved, powered-off baseline.
- `profile` names the starting conditions. Use up to 63 lowercase ASCII letters and digits, starting
  with a letter, with single hyphens between parts. Queuekeeper never interprets it as a host,
  login, path, URL or command. A project cannot authorize a provider or grant itself privileges.

`qk run install` and `qk remote run --host second-mac install` require a compatible
executor on an eligible physical Mac. When none can satisfy the requirement they exit 78
before lane setup, compilation or tests. To add a requirement just once, use
`qk run --isolation clean-vm:cli-v1 gate`. The same option works on `qk remote run`.
Selecting an isolated lane for landing requires a compatible executor before preflight. The queue uses
the base's requirements even if the branch removes them. It cannot skip a required check
or fall back to a normal login.

The refusal reports which physical Macs match the profile and which cannot take it.
`--here` checks only this Mac, `--offload-only` checks the other Macs, and an explicit
`--host` checks that registered Mac alone. A clean VM's foreground, display and unlocked
screen requirements belong to the guest. Its placement does not require permission
to use the physical Mac's screen.

On the Mac starting the run or queue, the operator can also require isolation for a lane in
`~/Library/Application Support/queuekeeper/isolation.json`, beside `farm.json`. Use the absolute
path of each project's main checkout, which also covers its linked worktrees. For example,

```json
{
  "/Users/alex/Development/my-app": {
    "install": {"kind": "clean-vm", "profile": "cli-v1"}
  }
}
```

Every source that specifies a requirement must agree on both kind and profile. Conflicts
and invalid requests exit 2. Use admitted top-level commands. Split a group into separate
entries in `queue.lanes` before requiring isolation on a member. Groups, `self`, implicit
`provision` setup, preflight, quick checks (including the built-in docs check) and physical
device jobs cannot request it.

A [sandbox](#sandboxing-a-lane) still has its own rules. It limits access during the run and
leaves prior state in place. Lane requirements cannot constrain commands run independently
on the host. An operator can [register environments](#registering-environments) separately.

Start isolated work using the operator-controlled Queuekeeper launcher, with `qk --project PATH run LANE`
when a project launcher belongs to the candidate. A command that already ran on the host cannot be
isolated retroactively. The isolated execution interface stages committed Git trees in a private environment. It includes
the project, the trusted Queuekeeper revision and every declared pinned sibling. It will refuse
uncommitted direct-run changes, missing inputs, unsupported links and command nesting it cannot
cover. The provider runs plugin loading, provisioning, preparation hooks, compilation, the lane's
command and cleanup in that environment. The physical Mac owns admission, allocation, evidence
collection and confirmed disposal. The workload gets a new local admission context and its own
home, with no host admission descriptors, SSH agent, credential configuration or host checkout.

Only bounded lane logs and receipts may return from the environment. There is no project file
write-back. An uncertain end or mismatched evidence cannot give a passing verdict. A separate
host-side agent command, preflight or independently selected native lane remains outside this
boundary. A mixed gate can select native and isolated top-level lanes independently. The Tart command-line provider
supports qualified `network: none` profiles. [Guest desktop lanes](#qualifying-a-guest-desktop)
require separate operator qualification.

Each queued isolated lane runs whole, including failure-focused reruns and bisection. When one fails, the batch
gates once more in a fresh environment, and bisects if it fails again. `queue.reuseGate`
input probes and passing receipts are disabled for that lane. Queuekeeper retains the physical Mac,
profile revision, dispatch and attempt, test counts, and verified cleanup in `qk queue result ID --json`.
A provider or collection failure gives no verdict (exit 3). If a dispatch may still be live, inspect
it on its physical Mac with `qk doctor --isolation` before retrying. The reservation stays charged
until recovery confirms disposal. A provider must return a verified end before the gate can pass.

#### Isolated lanes have no network

**A lane in a clean VM cannot reach the internet, your local network or the Mac it runs on.**
A `git clone`, `npm install`, `pip install` or package download in it fails, and so does a test that calls
a web service. A profile cannot turn the network on: `--network` takes only `none`.

If a check needs the network, do one of these first:

- **Commit what it downloads.** The environment gets the project's committed files, its declared pinned
  siblings and Queuekeeper, and nothing else, so packages in this Mac's caches are not there.
- **Split the lane.** Isolate only the part that needs a clean Mac, and leave the part that uses the network
  in an ordinary lane. A [sandbox](#sandboxing-a-lane) can limit that lane to the hosts you name.
- **Prepare the VM.** Tools that every run needs belong in the
  [approved baseline](#preparing-and-qualifying-a-tart-baseline).

If none of these fits, the VM's operator can [approve a single run](#approving-the-network-for-one-vm-run) to reach
named hosts.

#### Approving the network for one VM run

A lane can name the hosts it needs. Such a lane runs only by hand, and only while an approval made on the VM's
Mac covers it:

```json
"isolation": {"kind": "clean-vm", "profile": "cli-v1", "mode": "fresh-provisioning",
              "network": ["api.example.com:443", "*.cdn.example.com:443"]}
```

Commit the lane, then have the VM's operator approve one run at a terminal on the VM's own Mac:

```sh
qk farm vm network cli-v1 --commit FULL_SHA --lane export \
  --allow api.example.com:443 --allow '*.cdn.example.com:443' --secret KEY=/path/to/key.p8
```

The command shows what it allows and asks for the word `approve`. An agent must not answer it for you, and the
command refuses without a terminal. The approval covers one run of exactly that commit, lane, profile and
list of hosts, with no arguments of its own. It is used up when the run is admitted, whether or not the run
succeeds, and expires after `--hours` (2 unless you say otherwise, at most 24). `qk farm vm network` alone lists the approvals on
that Mac, and `--revoke ID` withdraws one. Then start the lane with `qk run LANE`, or
`qk remote run --host NAME LANE` if several Macs have the profile.

**What the run can reach.** The VM's Ethernet still leads to no network. Its only way out is a proxy on its Mac, which
admits the named hosts and ports and nothing else. A name that leads to a private or local address is refused, so no host
in the list opens the Mac or your local network. Only public IPv4 addresses are used. Before the lane's
files or secrets are sent, Queuekeeper checks from inside the VM that it cannot connect directly and that the proxy
refuses an unnamed host. If either check fails, nothing runs. A run
without an approval ends with exit 78 before a VM is made. The merge queue refuses a lane that names hosts.

**How programs use it.** Programs that use TLS, Xcode among them, need no setting: in the VM a named host resolves to a
relay there, which passes the connection on to that host. Any other name does not exist. Programs that take a proxy
from the environment find it in `HTTPS_PROXY`, `HTTP_PROXY` and `ALL_PROXY`, in both cases of letters, and can also use
plain HTTP through it.

**Secrets.** Each `--secret NAME=FILE` names a file on the VM's Mac that only your account can read (`chmod 600`).
The approval records its path, not its contents. The run finds a copy named `NAME` in the folder that
`QUEUEKEEPER_GUEST_SECRETS` names, in the disposable VM alone, and it goes with the VM. Queuekeeper removes the secret's
text, and any signed web token, from the output and the files it keeps. It cannot recognize a secret that a program
encodes in another way, so have the lane print none. The lane's programs can send a secret to any
host you allow: approve only a commit you have read.

**What is approved.** Approving a run approves whatever its command does at those hosts, an upload included.
Queuekeeper cannot tell an upload from a download. Put an upload in a lane of its own, so that it needs an approval of its own.

The run's log ends with a line that lists the hosts it reached and those it was refused.

**Signing with Xcode.** To show that a team key alone signs an app, have the lane's command record the state of Xcode's accounts and the
keychains before and after `xcodebuild`, whether or not it succeeds:

```sh
defaults read com.apple.dt.Xcode DVTDeveloperAccountManagerAppleIDLists
security list-keychains
security find-identity -v
security find-certificate -a -c Distribution
```

No account is signed in if the first command finds no such key or domain, or prints a list with nothing in it. The other commands
should list only the keychains you expect, no valid identity and no certificate. On a Mac with an account the first
command prints the account's name, so run it in the VM and keep only whether it is empty. Give `xcodebuild` the key with
`-authenticationKeyPath "$QUEUEKEEPER_GUEST_SECRETS/NAME"`. The run keeps the redacted output in its log, but nothing the lane exports.

Run the export and the upload as two lanes. An upload can reach testers by itself when a TestFlight group has automatic
distribution, so check that in App Store Connect before you approve the upload.

#### Where each isolation decision is made

- **A project configures** a lane's `isolation` requirement, described above, and optionally
  `vmPolicy` ([project choices](#project-choices-and-per-attempt-resource-cost)). Native work needs
  neither.
- **A Mac's operator configures**, outside any project, its
  [registrations](#registering-environments) and [resource budget](#resource-budgets-for-isolated-lanes),
  and then [Tart](#setting-up-tart-on-a-vm-host) and its [approved baselines](#preparing-and-qualifying-a-tart-baseline).
- **Queuekeeper selects the provider** for the lane's kind on the physical Mac, before any project
  code loads ([trusted providers](developer_guide.md#trusted-providers)).

#### Tested isolation setups

These setups have run on real Macs, all with Tart 2.43.0 and macOS 27.3 in the VM:

- **Command-line lanes** with `"mode": "fresh-provisioning"`, started on the VM's own Mac, sent from another Mac, and
  as part of a merge queue gate.
- **Desktop lanes** in the `ui` mode, with TextEdit as the app.

Expect a minute or two between a Mac having room for the lane and the tests starting. Admission first reads the
original VM's whole disk once, then the VM is copied and started, which takes about 30 seconds.

These have not been tried on real Macs, so qualify one on your own equipment before you rely on it: strict mode, an
earlier macOS in the VM, a copy of Tart that Queuekeeper installed, two VMs at once, and removing a profile.
The `books` and `picker` desktop modes are unsupported and refuse every run.

### Resource budgets for isolated lanes

To make a verified registration eligible for placement, the operator also declares its
resource cost on the receiving Mac. Keep `environment-limits.json` beside
`environments.json`. For example, on a Mac with enough memory and disk for these profiles:

```json
{
  "vmCount": 2,
  "memoryGiB": 16,
  "diskMarginGiB": 20,
  "profiles": {
    "tart:books-ui-v1": {"slots": 2, "memoryGiB": 8, "diskGiB": 40},
    "tart:cli-v1": {"slots": 1, "memoryGiB": 6, "diskGiB": 40}
  }
}
```

`vmCount` limits all simultaneous VM reservations on the Mac, across profiles. `memoryGiB` is the part of physical
memory reserved for isolated work, bounded by installed memory. Leave enough memory
for macOS and ordinary lanes. `diskMarginGiB` is the free-space margin on the Mac's data
volume. Each profile declares positive whole-number costs in admission slots and GiB.
The disk budget is conservative and keeps the full declared cost charged until the
environment's end is confirmed. These budgets apply to environments stored on that
volume.

All jobs use the same physical Mac's admission slots. An isolated lane must hold at
least its profile's width, or its lane's own width if wider. Whole-host and exclusive
admission still exclude other admitted work. The parent must also have room in the
profile pool, VM count, memory and disk budgets. A reservation keeps its recorded
resource costs even if the operator changes the profile's budget while it is held.
No software is installed by placing or surveying an environment.

`qk doctor` and lane placement read these capabilities and diagnose missing or
incompatible profiles, old inventory, paused parents, unreached hosts and temporary
resource shortages. Compatible Macs are ranked by the existing CPU headroom rule.
Once execution is supported, temporary shortages can wait for admission and end
with exit 75 at its limit. A missing capability gives exit 78. A ready registration also needs an available compatible execution provider. Without one,
no project workload runs.

### Sandboxing a lane

A lane can run its command under macOS's Seatbelt sandbox (`sandbox-exec`), so tests an agent
wrote cannot write outside the checkout or reach the network freely:

```json
"unit": {"command": ["python3", "-m", "pytest"], "sandbox": true},
"integration": {"command": ["scripts/integration.sh"],
                "sandbox": {"write": ["~/.gradle"], "network": ["localhost", "*:443"]}}
```

The command and its `compileFirst` may write only to:

- the checkout the lane runs in, and its git directory (a linked worktree keeps that outside the checkout)
- the run's directory under `.build/queuekeeper/`
- `/private/tmp`, `/private/var/tmp`, `$TMPDIR`, the user's temporary and cache folders, `~/Library/Caches`
  and `~/.cache`
- the null and terminal devices
- the folders in `write`: absolute, `~/...`, or relative to the checkout

The command cannot change the checkout's Git settings (`.git/config`) or hooks, nor those of its
submodules and other worktrees, since later Git commands outside the sandbox would follow them. So Git
commands that write settings fail there or leave them unset: `git config`, `git remote add`,
`git submodule init` or `update --init`, `git push -u`, and the tracking of a new branch. Set submodules up in an unsandboxed
`provision` lane. Queuekeeper's own bytecode cache and its `python3` link
lie in those folders but stay closed too, since later runs load them outside the sandbox.

**The sandbox guards against mistakes, not against hostile code.** It limits file writes and the network,
not what a command may ask other macOS services to do for it. For code you do not trust,
[require a VM](#requiring-a-clean-vm).

Reading is not limited, except that the login password `qk keychain keep-unlocked` keeps cannot be
read. The network is off unless `network` says otherwise. Unix sockets inside the
lane's own writable folders still work, so a test's server and client can talk. `network` takes
`localhost`, `localhost:PORT`, `HOST:PORT`, `*.DOMAIN:PORT`, `*:PORT` (any host on that port, with name
lookups), `*` (no limit), or a unix socket's absolute path.

Seatbelt can tell only localhost from other hosts, so a lane that names hosts, such as
`"network": ["github.com:443", "*.githubusercontent.com:443"]`, reaches them through a filtering proxy.
`qk run` runs the proxy on localhost, in its own process and outside the sandbox, for the length of the
run. The proxy admits a `CONNECT` (HTTPS) or plain HTTP request only to a host and port the lane names.
`*.DOMAIN` means any name under the domain, not the domain itself. The profile lets the command reach
only the proxy's port, so a host the lane does not name cannot be reached, by name or by address. The
command is given the proxy in `HTTPS_PROXY`, `HTTP_PROXY` and `ALL_PROXY`, in both cases, with
`NO_PROXY` set to localhost. curl, git, Python's urllib and requests, pip and npm read these
variables. A client that ignores them, such as Node's built-in `fetch`, Gradle without its
`-Dhttps.proxyHost` settings, or SwiftPM, reaches nothing. A lane cannot name hosts and also `*` or
`*:PORT`, which would let a connection past the proxy. The receipt's `sandbox.proxy` gives the proxy's
address. A connection the proxy refused is listed with the run's refusals, as `proxy-connect HOST:PORT`.

The profile is made when the lane starts on the Mac that runs it, after admission has placed it, so a
lane sent to another Mac gets that Mac's paths. It is kept as `sandbox.sb` in the run's directory
(`sandbox-NAME.sb` for each member of a group), and the receipt's `sandbox` lists what it allows.
Before the command starts, Queuekeeper checks that the profile applies on that Mac. If it does not,
the lane ends `not-started`, not failed. A refused write fails the command's own call with
`Operation not permitted`, which says neither path nor address. So while a sandboxed lane runs,
Queuekeeper reads the kernel's refusals of it from macOS's log, and the summary of a run that did not
pass lists them, for example:

```text
  sandbox refused: file-write-create /Users/me/.npmrc (node)
  sandbox refused: network-outbound remote:*:80 (curl)
```

Add the path to `write` or the endpoint to `network` and run it again. The receipt's `sandbox.refused`
holds up to 50. The kernel does not report every refusal: a write a process makes as it starts can go
unreported. A failed run whose log says `Operation not permitted`, with no refusal reported, says that
one may have been refused. `qk doctor` warns of each Mac, this one and the farm's, where `sandbox-exec`
is missing or applies no profile, when a lane has a sandbox.

Admission and [process supervision](#process-supervision) work as for any lane. `qk run` holds the
admission outside the sandbox, and `sandbox-exec` replaces itself with the command, so its time limit
and stop reach the same processes. A group's members each have their own `sandbox` (a group cannot
have one).

macOS cannot apply a sandbox inside another. A lane run inside a sandboxed lane runs under the outer
sandbox, and its receipt says `{"inside": "OUTER"}`. For the same reason:

- **A `self` lane** cannot have a sandbox: its script admits its parts, which may run on other Macs.
- **Xcode and SwiftPM** apply sandboxes of their own (xcodebuild to script phases, SwiftPM to manifests
  and plugins), and they write to `~/Library/Developer`. With the Apple plugin, a lane with `idioms`, or
  whose command or `compileFirst` runs `xcodebuild`, `xcrun`, `swift`, `simctl`, `devicectl`,
  `simulator-tests` or `xctest`, is refused a sandbox when the configuration is read. Run these lanes
  unsandboxed. A script that runs one of them inside a sandboxed lane fails when it starts it
  (`sandbox_apply: Operation not permitted`), and the run's summary says which tool applied its own
  sandbox.
- **Device lanes** reach phones over the network and usbmuxd's or adb's sockets, and write device
  reservations outside the checkout. With the mobile plugin, a lane with `devices` or a `devices pass`
  command is refused a sandbox. With the Android plugin, so is one whose command or `compileFirst` runs
  `adb`, `emulator`, `avdmanager`, `emulator-tests` or `emulator-pool`. Run them unsandboxed.
- **Gradle** is not refused. It runs given `"write": ["~/.gradle"]` and `"network": ["localhost"]` for
  its daemon, plus the ports it downloads from unless it runs `--offline`. Pass `--no-daemon`, so that
  no daemon started under the lane's sandbox serves another build.

### Lane groups

A lane whose `parallel` names other lanes runs them at once under one admission:

```json
"lanes": {
  "mac-tests": {"command": ["swift", "test"], "resource": "heavy"},
  "ios-tests": {"command": ["qk", "apple", "simulator-tests", "--scheme", "Package-Tests",
                            "--runtime", "iOS-27-0", "--device", "iPhone-17-Pro", "--"], "resource": "heavy"},
  "tests": {"parallel": ["mac-tests", "ios-tests"], "resource": "heavy"}
}
```

- Each member is judged as `qk run MEMBER` would judge it, and writes its log and receipt to
  `.build/queuekeeper/GROUP/lanes/`. A failed member's last 40 lines print under its result; the
  others still run to their end, unless the group says `failFast`.
- **`"failFast": true`** ends the group at its first failed member. The members still running are
  stopped as their timeout would stop them, with SIGTERM and then SIGKILL, and the rest never start.
  Each is reported `CUT SHORT`, with the outcome `cut short` and no status in its receipt; the group
  fails, and its receipt names the failed member in `stoppedAt` and the others in `cutShort`. A gate
  cut short this way never lands as flaky ([When a batch fails](#when-a-batch-fails)). Leave it off
  for a group whose members need more than SIGTERM to stop cleanly, such as one holding a device.
- A member that fails fails the group. A member that did not run, or ended unmeasured, leaves the
  group without a verdict rather than failed.
- When `jobs` is fewer than the members selected to run, Queuekeeper schedules them by their median
  passing times on the Mac running the group, longest first. Members without a timing baseline get
  early slots in case they turn out to be long. They keep their `parallel` order, as do members with
  equal medians. Serial runs and selections that fit in one wave use `parallel` order. The group's
  receipt records the scheduling order in `startOrder`. Members already given a slot can begin
  concurrently, and `failFast` can leave members in that order unstarted.
- **`qk run GROUP -- MEMBER...`** runs only the members named, under the group's admission. The
  others are reported `NOT SELECTED`, with the outcome `not selected` in their receipts and their
  names in the group's `notSelected`; they count for nothing in the group's status. The merge
  queue runs a gate group this way for the members whose `inputs` a batch changes
  ([Gate lanes chosen by changed paths](#gate-lanes-chosen-by-changed-paths)). Such a run is not a
  run of the whole lane: it is kept as no commit's pass and adds nothing to the timing history.
- The group needs a `resource` at least as heavy as its heaviest member. A lane that takes the
  screen cannot join a group, and a group cannot name another group.
- A group takes no arguments: filter one member instead (`qk run ios-tests -- -only-testing:T/C`).
- A group with a `"model": true` member needs `"model": true` itself; with two such members it
  also needs `"jobs": 1`.
- A heavy group goes to another Mac whole unless it or a member says `here`. A gate script that runs
  a group as one of its steps uses `qk run --here GROUP`, so the results stay with the gate.
- `qk run --serial GROUP` runs the members one after another on this Mac, each to its end even
  under `failFast`, as a reference for a failure seen only side by side; `qk remote run --serial GROUP` does so on another Mac. Neither
  counts as a pass of the group.

Members that share a build folder cannot run side by side: two `swift test` runs in one `.build`
wait on its lock, and two `xcodebuild` runs need separate `-derivedDataPath`s.

### Running tests side by side

| Runner | Side by side | One at a time |
| --- | --- | --- |
| `qk unittest` | `qk unittest -s tests -j N`: a process per module, four by default | `-j 1` |
| XCTest in a Swift package | `qk apple xctest -j N`: classes packed into xctest processes | `swift test` |
| Simulators | `qk apple simulator-tests --device T --device T`: devices at once | `--jobs 1` |
| xcodebuild | `-parallel-testing-enabled YES -parallel-testing-worker-count N` | `-parallel-testing-enabled NO` |
| Swift Testing | Concurrent in one process by default | `swift test --no-parallel`, or `.serialized` |
| pytest | pytest-xdist: `-n N --dist loadgroup` | `-n 0` |

Keep tests that share state out of each other's way, with a serial group or a serialized suite for
the few that must share, rather than turning parallelism off. Don't use `swift test --parallel`:
it reports skipped XCTest tests as passed and prints no total to count.

#### `qk unittest`

`qk unittest` discovers a suite as unittest does and runs each module in its own process.

- **Selecting.** Name modules, classes or tests after the options
  (`qk unittest -s tests integration.test_merge_queue_landing.Landing`), or filter with `-k PATTERN`, an
  fnmatch pattern or substring on the test ID. `-p PATTERN` limits discovery by file name, and
  repeats. A name or pattern that selects nothing exits 5 and runs nothing.
- **Modules that cannot be imported.** Discovery imports every module, whatever is named. When each NAME
  is a discovered module or package, or in one, a module that no NAME is in and that cannot be imported, as
  where a Mac lacks a package it needs, is noted with its error and does not fail the run. It fails the run when
  a NAME is in it or is a package that holds it, and in a run of the whole suite. It also fails a run by `-k` alone,
  or by another NAME, such as a module that a `load_tests` loads from its file, since it may have held
  matching tests. `--require-imports` fails the run for any module that cannot be imported.
- **Splitting.** `--split class` or `--split test` runs each class or test in a process of its own;
  `--batch-size N` caps the tests per class process. A module that sets `shard_by = "class"` (or
  `"test"`) splits that finely anyway, and one that sets `serial_group = "NAME"` runs in one
  process with the rest of its group, in turn. The slowest process bounds the run, so split a
  module that dominates.
- **Python.** Tests run on the Python that runs `qk` unless `--python PATH` names another, 3.12 or
  later, which then discovers the suite and runs every test process with its own packages. It needs no
  Queuekeeper, and every option works on it. PATH is a path, relative to the directory the run starts in,
  or a command on the `PATH`. One that is missing, too old or no Python ends the run with exit 127 before
  any test module loads. The run prints the interpreter's version and path before its summary, and the
  merge queue's reruns of a failed test keep the option.

  A relative path also works on another Mac, but the interpreter must be there: Queuekeeper doesn't send
  a `.venv` that Git ignores. For a project that uv manages, let `uv run` make the environment on the Mac
  that runs the tests, as a lane's `command`:

  ```json
  ["uv", "run", "--locked", "qk", "unittest", "--python", ".venv/bin/python", "-s", "tests"]
  ```

  By hand, put `qk admit --` before the same words, so that admission chooses the Mac before uv runs.
- **Counting.** Each process's output prints whole under a line naming it. A process that ran fewer
  tests than discovery found for it fails.
- **Progress.** The first line names a folder under `.build/queuekeeper/runs/` that `qk progress`
  reads ([Long runs](#long-runs)).
- **Unfinished runs.** A process past `--timeout` is unmeasured. A stopped run still prints its
  summary, lists the unfinished tests, and gives the command that runs only them, also saved in
  `unittest/unreached.txt` in the lane's results.
- **Failing fast.** `--fail-fast` reruns a failed process's failed tests alone at once and, if one
  fails again, stops the run and prints the tests left out with the command that runs only them. A
  failure that passes alone lets the run go on. Such a run starts with the test classes that failed
  in the repository's `--fail-fast` runs of the last 14 days, the latest first, since a failure
  tends to come back where one just was. Queuekeeper's own gate runs this way.
- **Checking the checkout.** `--check-clean` fails with exit 1 and lists the tracked and nonignored
  untracked paths that discovery or tests changed. Existing edits that stay the same and files
  Git ignores are allowed. Projects using this check ignore Queuekeeper's `.build/queuekeeper/`
  work files. Queuekeeper enables this check in its own gate.
- **Recording.** `--record-map FILE` makes a whole run record which repository functions and files each
  class used, and writes them to FILE when it passes ([Test classes chosen by a function
  map](#test-classes-chosen-by-a-function-map)).
- **Admission.** A standalone `qk unittest` checks its options before taking admission, which
  works as it does for `qk admit`. `--unadmitted` is only for testing a runner itself.
- **Bytecode.** The run's processes, and any Python they start, keep their bytecode in a temporary cache that is
  deleted when the run ends. `PYTHONDONTWRITEBYTECODE` and `PYTHONPYCACHEPREFIX` in the environment do not reach them.

#### `qk apple xctest`

`qk apple xctest` builds a Swift package's tests once, lists them, and packs the XCTest classes into
`-j` processes, longest first by the last run's times. Each process runs one test at a time and
reports its skips; the Swift Testing tests run once beside them.

- `-C PACKAGE`, repeated, tests several packages, which share the processes.
- `-c release`, `--scratch-path PATH` and `--swift-option OPTION` go to every swift command.
- `--filter REGEX`, repeated, selects by `Module.Class/test`, as `swift test --filter` does.
- `--split-swift-testing` puts Swift Testing suites into the shards too, one test at a time, for
  suites that interfere when run together (such as main-actor suites sharing a window or fonts).
- `--skip-build` reuses the last build.
- `--skip-class Module.Name`, repeated, leaves a unit out: an XCTest class, a Swift Testing suite, or a Swift
  Testing function outside any suite as `Module.function()`. A name that is none of them leaves nothing out.
  The merge queue passes these for a lane that sets `testMap` ([Test classes chosen by a function
  map](#test-classes-chosen-by-a-function-map)).
- `--record-map DIR` builds with profiling, runs each unit (class, suite or function outside a suite) in a
  process of its own and leaves each unit's profile and a `manifest.json` in `DIR`; `qk run` adds it to a whole run of a `testMap` lane.

A process that fails, or runs other than the tests it was given, fails the run. A skip whose reason
begins `Unmeasured:` leaves a passing run unmeasured (exit 3). A filter that selects nothing exits 5.

Swift Testing prints a case of a parameterized test that `Test.cancel` canceled as passed, and its
test too; only its event stream records the cancellation. `qk apple xctest` reads each Swift Testing
process's event stream and prints, after its output, a line for each test with a canceled case,
`➜ Test NAME was cancelled after S seconds in K of its N test cases: "REASON"`, with a line for each
case under it. The test counts once as skipped, however many of its cases were canceled, and as
unmeasured when a case's reason begins `Unmeasured:`. Use `qk apple xctest` for Swift package lanes
that rely on parameterized cancellations. A lane that runs `swift test` directly only has its
console output for counting, which reports those cases as passed.

Swift Testing's tests run in `swift test`, whose output [can lose lines](#lines-that-swift-test-loses) before
Swift 6.5. `qk apple xctest` compares it with the event stream and prints each lost skip, cancellation, failure and run
total under a line that says so, so the counts and the verdict are those of a complete log. XCTest classes run
without SwiftPM and lose nothing.

#### `qk apple simulator-tests`

`qk apple simulator-tests` builds a scheme's tests once and runs them on every named device at once:

```sh
qk apple simulator-tests --scheme SCHEME --runtime iOS-27-0 \
  --device iPhone-17-Pro --device iPad-Air-13-inch-M4 --build-jobs 4 -- -only-testing:TARGET/CLASS
```

- Each device is a member of the project's simulator pool, reserved, reset from its kind's warmed
  template (`--erase` erases it; `--keep-state` keeps it as it was), and released however the run
  ends.
- Devices boot while the build runs. Each then runs the same build with its own log, result bundle
  and derived data.
- Arguments after `--` go to every device's test run. A lane that runs `qk apple simulator-tests` ends
  its command with `--`, so `qk run LANE -- -only-testing:T/C` lands there.
  If a filter omits the parentheses of an unambiguous Swift Testing method and matches nothing,
  the failed run uses Xcode's test listing to print the shell-quoted selector to retry.
- `--device-test-arg TYPE=ARGUMENT` selects tests for one device
  ([A selection for one device](#a-selection-for-one-device)).
- `-C DIRECTORY`, `--xcode-project` or `--workspace` say where the scheme is. `--setting NAME=VALUE`
  adds a build setting. `--build-only` builds and tests nothing, to warm a build a later run reuses.
- Repeat `--xcodebuild-arg=ARG` to pass options and their values to Xcode before `build-for-testing`.
  Each occurrence passes one argument. For a path with spaces, use
  `--xcodebuild-arg=-clonedSourcePackagesDirPath --xcodebuild-arg='Shared packages'`.
  Use `--xcodebuild-arg=` to pass an empty value.
- Counts come from each device's result bundle. A passing Swift Testing test with canceled
  parameterized cases counts once as skipped, or as unmeasured if a case's reason begins
  `Unmeasured:`. A device that ran no test or reported only ordinary skips fails. Read or copy
  the bundles before the next run with the same `--logs` folder.
- One run at a time uses a `--derived-data` and `--logs` folder; another waits and prints `WAIT:`.
- `--record-map DIR` builds with Xcode coverage enabled and records the first device's classes or suites
  separately in `DIR`; `--skip-class Target/Unit` (repeatable) leaves units out on every device. The merge queue
  supplies these options for supported simulator lanes with `testMap`.
- `--jobs N` tests N devices at a time. `--workers N` turns on xcodebuild's parallel testing on
  each device; leave it off until a suite has been shown to pass with it. `--shards N` instead
  splits each device's tests across N pool members, packed by the last run's times.
  The build uses the first reserved member as its destination. As each member is taken it
  can boot while the others reset, up to the same limit of N members per job. Once the build
  and any one member are ready, that member lists the tests for all shards. Tests start only
  after all reservations succeed, each shard waiting for its own boot and the shared listing.
  A listing with less than half the tests listed by the last passing run of the same selection
  in this logs folder is unmeasured (exit 3) and is left unpacked. A new `Tests-Removed` trailer
  naming the configured lane or `*` permits an intentional drop. A changed selection, such as
  a different scheme or test filter, learns its own reference.
  When every `-only-testing:` names a method, each distinct method must appear exactly once in
  the nonempty listing, with no other tests. A mismatch leaves the run unmeasured (exit 3) before
  any shard runs, even if the listing has enough tests to fill all shards. The lane's summary
  quotes the reason on an `Unmeasured:` line and names a missing method when there is one.
  Queuekeeper keeps suites together when that fills the shards. Otherwise it spreads the named
  methods across members, using at most one member per method. For example, two methods from
  the same suite with `--shards 3` run on two members of each device and the third runs nothing.
  For a whole run or a filter naming a class, suite or bundle, a listing shorter than the shard
  count or an empty shard still makes the run unmeasured. A `-only-testing:` selector
  that no listing could match, one that is empty, has an empty part between slashes or has unbalanced
  parentheses, is refused as a usage error (exit 2) before any build, when `--shards` is given. A selector must
  match the identifier `xcodebuild test-without-building -enumerate-tests` lists, such as
  `TARGET/Suite/method()` for a Swift Testing test. A parameterized test is listed once, with its
  parameter labels and not its cases: Xcode 27.2 (27B52) lists `@Test(arguments: [1, 2, 3]) func parameterized(_ n: Int)`
  as `TARGET/Suite/parameterized(_:)`, and `-only-testing:TARGET/Suite/parameterized(_:)` runs all three cases.
  This was checked with a macOS destination and the flat JSON enumeration `qk` uses, not on an iOS simulator.
  A sharded run logs each shard's boot start and readiness in seconds from the start of the
  first take. The same `TIMING` line gives the time it then spent waiting for the build, the
  listing and any remaining reservations, in that order. A shard ready after the listing
  can have zero listing wait even when another shard waited a long time.
  Later `TIMING` lines give each shard's result bundle read, the wait for the enumeration
  process after the shards finish, and each member's release. Release timings
  distinguish the shutdown command from other work, including state confirmation and updating
  the reservation record. Shards read their bundles in parallel, so those times can overlap.
- `simctl boot` has a 120 s limit. `--boot-timeout` sets the separate limit for `simctl bootstatus -b`
  (600 s by default). A device that reaches either limit is unmeasured. A nonzero exit from simctl
  fails that device. The result names the command, its seconds and the device's state just after it,
  and points to its boot log, which keeps simctl's error text.
- `--test-timeout` (2 h) and `--test-allowance` bound the run and each test
  ([Time limits](#time-limits-and-the-gates-budget)).
- Two simulators at once can hold memory pressure at warning for the whole run, which stops
  admission from opening extra slots, so keep memory-ceiling measurements out of such a run.

##### A selection for one device

`--device-test-arg TYPE=ARGUMENT` gives one device type a `-only-testing:TEST` or
`-skip-testing:TEST` of its own, so devices can run different tests from one build and in one run.
Repeat it for each argument:

```sh
qk apple simulator-tests --scheme SCHEME --runtime iOS-27-0 \
  --device iPhone-17-Pro --device iPad-Air-13-inch-M4 \
  --device-test-arg iPad-Air-13-inch-M4=-skip-testing:TARGET/PhoneLayoutTests \
  --device-test-arg iPad-Air-13-inch-M4=-skip-testing:TARGET/ModelTests \
  -- -skip-testing:TARGET/SlowTests
```

Here the iPhone skips `SlowTests`, and the iPad skips all three classes. TYPE is spelled as in
`--device`. In a lane the option can also follow the `--`, and there is no limit on how many a lane
gives but the system's limit on a command line.

A device's own arguments combine with the shared ones after `--` like this:

| The device has its own | What it runs |
|---|---|
| `-skip-testing` only | The shared selection, less the shared skips and its own |
| `-only-testing`, with or without `-skip-testing` | Its own `-only-testing` tests in place of the shared ones, less the shared skips and its own |
| nothing | The shared selection, as without the option |

A skip wins over a selection, whichever of the two is shared. A device's own `-only-testing`
replaces the shared ones because `xcodebuild` runs every test that any of them names: added to
them, it could never narrow what the device runs.

A type that is no `--device` of the run, an argument other than those two and a malformed test name
are refused with exit 2 before any build. A device whose selection matches no test fails, whatever
the others do.

| With | What happens |
|---|---|
| `--shards N` | Each distinct selection is listed, checked and packed by itself, so a device's own selection needs enough classes, suites or named methods for its shards |
| `--workers`, `--voiceover` | Each device runs its own selection |
| `--skip-class` | Leaves the unit out on every device, beside each device's own arguments |
| `--repeat N` | Each run of the series uses each device's own selection |
| `--repeat N --only TEST`, with or without `--exact` | Replaces the shared selection. A device with a selection of its own runs the part of `TEST` that selection has; one that has none of it leaves the series, which says so. The command is refused when no device is left |
| `--build-only` | The arguments are checked, and the run says that they change nothing in a build |
| `--record-map` | Refused, since a map records one selection. A lane with the option does not record a `testMap` and its gates run whole |

The run prints a `SELECTION` line for each device with arguments of its own and a `RAN` line with
each device's counts, and `qk run`'s summary adds a `by part:` line. Each device's JSON in
`simulator-tests/` lists its own arguments as `deviceTestArguments` beside the tests it ran, and the
receipt's `tests` holds each device's counts under `parts`. The
[test-count check](#test-counts) holds each device to its own count.

##### Results and measurements

Each run keeps per-test outcomes, seconds and issue messages in `simulator-tests/` of the lane's
results. The per-device or per-shard JSON records messages in each test's `issues` list, including
any source location the result bundle gives. The kept log also includes Swift Testing's issue
comments when Xcode prints them. For known issues the bundle can give just the
`withKnownIssue` scope's message. A `--voiceover` lane also keeps each device's transcript there, as
`KIND.transcript.txt`, so it comes back from another Mac. The device's full log and result bundle
stay in the logs folder of the Mac that ran it, and the next run there overwrites them.

When a run is stopped or reaches its time limit, Xcode records the test it was in as failed, with
`Testing was canceled`. The summary lists such a test as `not finished:`, not `failed:`, and the JSON
gives it as `unmeasured`. A test that recorded a failure of its own before the stop is still failed.

To collect measurements from a simulator test, give it a local output directory through an
Xcode test-runner variable:

```sh
measure_dir="$(mktemp -d)"
TEST_RUNNER_MEASURE_DIR="$measure_dir" qk run --here ios-tests
```

In the test, read `MEASURE_DIR` from `ProcessInfo.processInfo.environment` and write the measurements
there. Xcode strips `TEST_RUNNER_` before passing the name to the test process. Use a separate
filename for each test and simulator if they write concurrently. A lane configured with
`qk apple simulator-tests --forward-env PREFIX` also passes variables that start with `PREFIX` to
its tests, with their original names.

A script that runs `xcodebuild test` itself keeps the same record by calling, once per run, pass or fail:

```sh
qk apple results keep --log "$log" --bundle "$bundle" --name "$device" --status "$status"
```

It prints each test's outcome and seconds, exits 3 when the bundle cannot be read, and exits 1 when
NAME is already in this run's results. `--activity-timing-prefix PREFIX` also keeps XCTest
activities titled `PREFIX N s`. Keep a system trace in the results when a test reports a long wait,
since the next run on that Mac replaces the logs.

Use `qk apple results history LANE TEST` to see one exact test ID across that lane's retained Xcode
results, and its flake history. Use the ID printed by `qk apple results keep`, the `identifierURL` in the
kept JSON when Xcode supplied one, or its `TARGET/SUITE/METHOD`, the name the merge queue gives a
flaky Xcode test. The URL distinguishes tests with the same printed ID. When a printed ID matches
different recorded identities, the totals list each URL and any observations without a URL
separately. Each observation names its commit and result file, so results from different
shards or simulators can be distinguished.
These observations come from every whole run kept at each commit and reflect the results still on
disk. A rerun at the same commit keeps the earlier run's results, with its receipt, as a numbered
attempt beside the latest run's, `COMMIT/LANE.attempts/N/`, so a gate that failed and then passed
at one commit shows both, and each line names its attempt when a commit has more than one.
Results kept before attempts were kept show only the latest run at their commit.
[Pruning](#what-may-be-deleted) removes passing runs' results and keeps failed ones, so after it
the totals and failure shares below overstate how often a test fails. The history says how many
of the lane's runs it can no longer count because their kept results are gone (a receipt, which
pruning keeps, names results that are not there); it does not estimate their outcomes.

The flake history follows the totals. For each identity it gives the share of measured runs (passed
or failed) that failed, and the share of commits at which one result file, the same device or shard,
both failed and passed the test across attempts: the same code giving both outcomes. A device that
fails where another passes is not counted, since that can be a real difference between them. Last, it
counts the flakes the merge queue proved for the test in any lane, each a test that failed a gate and
then passed alone, with their commits: the `Flaky-test:` trailers on `origin/main` and the
queue's `test.flaky` events, which also hold the flakes of batches that did not land, for as long as
the [event journal](#the-event-journal) keeps them.

#### A pytest lane

Run pytest with `-rs --no-fold-skipped`, so each skip's reason, including an `Unmeasured:` one, is
printed per test:

```json
"python-tests": {"command": [".venv/bin/python", "-m", "pytest", "-n", "4", "--dist", "loadgroup",
                             "-p", "no:cacheprovider", "-rs", "--no-fold-skipped"],
                 "resource": "heavy"}
```

The count is pytest's last summary line: passed, failed, skipped, xfailed and xpassed tests ran;
deselected tests and errors did not. A plugin that adds a word to that line, such as
pytest-rerunfailures' `rerun`, leaves a line Queuekeeper cannot read.

#### A Node test lane

Queuekeeper does not read what Node's own test runner, `node --test`, prints. It ships a reporter that
writes a [lane-result record](developer_guide.md#the-lane-result-record) instead, and gives every
lane's command the reporter's `file:` URL in `QUEUEKEEPER_NODE_REPORTER`. Run it beside the reporter
whose output you want in the log:

```json
"node-tests": {"command": ["sh", "-c", "exec node --test --test-reporter=spec --test-reporter-destination=stdout --test-reporter=\"$QUEUEKEEPER_NODE_REPORTER\" --test-reporter-destination=stderr \"$@\"", "node-tests"],
               "resource": "heavy"}
```

The variable names the copy on the Mac that runs the lane, so a project never writes the path. The
final `"node-tests"` is the shell's own name, so that what follows `qk run node-tests --`, such as
`--test-name-pattern=NAME`, reaches Node. Options must come before the names of test files.

To keep the command in `package.json`, pass the same options in `NODE_OPTIONS`. A test that starts
`node --test` itself must then clear the variable, or its tests are counted too:

```json
"node-tests": {"command": ["sh", "-c", "export NODE_OPTIONS=\"--test-reporter=spec --test-reporter-destination=stdout --test-reporter=$QUEUEKEEPER_NODE_REPORTER --test-reporter-destination=stderr\"; exec npm test"],
               "resource": "heavy"}
```

The counts are Node's totals for the whole run. A cancelled test counts as failed, and a skipped or
todo one as skipped. Suites are not counted, and Node counts a file that defines no test as one test.
Failed tests are named with the suites that hold them. A run that is stopped partway, or that gives no
summary, is unmeasured and never passes.

The lane's log is then not read for counts, so what a test prints cannot change them. Give another test
runner, such as pytest, a lane of its own. A lane that runs `node --test` more than once counts every run.

The reporter needs Node 22.10 or newer: older versions report no summary, so the lane is unmeasured.
It is tested with Node 24 and 26.

### Repeating a lane's tests

One passing run does not show that a test that failed under load is fixed. Run it as a series:

```sh
qk run tests --repeat 10 --erase --only ExampleTests/QuickLookTests
```

The mobile plugin adds `--repeat`, and the Apple plugin `--erase`, `--template` and `--only`. `--repeat N`
runs the lane's `qk apple simulator-tests` tests N times on one build, each on a pool member taken afresh. `--erase` erases the member before each run, and `--template` copies its kind's warmed
template instead. `--only TEST`, repeated, replaces the lane's own selection; a wrapper script must
pass its arguments on for this to work. The series holds one admission with N times the lane's
`timeout`. Each run prints its outcome, member, counts, seconds and load; `series.json` in the
lane's results keeps them all. One failed run fails the series. A series is not a pass of the lane.

### Time limits and the gate's budget

Every run has two limits, so a hang ends instead of holding a slot:

- **Each test** has one, so a hung test fails by itself. `qk apple simulator-tests` gives XCTest a
  per-test allowance (`--test-allowance`, 600 s). A script that runs `xcodebuild test` itself
  passes `-test-timeouts-enabled YES` and an allowance too, and declares it in the lane's
  `testAllowance` so that a run's clock can show it. A Swift Testing suite gives its tests a
  `.timeLimit`.
- **Each command** has one: a lane's `timeout`, `qk admit --time-limit`,
  `qk apple simulator-tests --test-timeout`, or `--timeout` for each process of `qk unittest` and
  `qk apple xctest`. A lane or `qk admit` command that sets none stops after 2 hours, and a
  `qk unittest` or `qk apple xctest` process after 30 minutes. At its limit the command and its whole
  process group are stopped, and the run is unmeasured, never passed.

`qk doctor` lists the lanes that rely on the default. Size each lane's `timeout` by this rule:

1. Double the slowest of the last 20 passing whole runs on any Mac, runs under load included.
2. Round up to a whole minute under 10 minutes, otherwise to the next 5 minutes; use at least 60 s.
3. Keep a timeout while it is from 2 to 3 times the slowest current run, and set it again by the rule
   outside that. The rounding keeps a new timeout under 3 times for any run over a minute.

Doctor warns when a declared timeout is less than twice, or more than three times, the longest of the
last 20 passing whole runs on a Mac, and the second warning gives the rule's value. A timeout at or
below the rule's own value, such as the 60 s minimum for a run of a few seconds, is never too long. A timeout that is
too long lets a hung run hold its Mac for hours. Each Mac needs at least five passing runs since the
lane's history was last marked stale. The warning names the slowest Mac with enough history. Complete
passes under load count toward the timeout. A passing single-lane run also warns in its summary
when the command used more than half its declared limit. These warnings leave the verdict as it is.

**Deliberately delayed diagnostics.** Set `QUEUEKEEPER_TIMEOUT_CALIBRATION_EXCLUDE` to a reason
for a diagnostic that deliberately changes how long a lane takes. Every lane in that command
keeps the reason as `timeoutCalibrationExcluded` in its receipt. The setting travels with a
dispatch, including when the command calls a configured lane inside an admitted harness:

```sh
QUEUEKEEPER_TIMEOUT_CALIBRATION_EXCLUDE='Paused the test worker on purpose' \
  qk remote admit --host worker -- ./scripts/run-diagnostic
```

Use the same prefix with `qk admit` or `qk run`. These runs keep their measured duration, verdict
and ordinary timing history. Timeout advice skips these runs in the run summary and in doctor's
sample count and longest-pass calculation. A normal run under load still counts.

To exclude an earlier pass, run `qk timing runs LANE --json` for the project on the Mac that
ran it. Match the commit and duration to the run's receipt and the time to when it finished.
Use the exact `time` value in epoch seconds from that row:

```sh
qk timing exclude LANE --at EPOCH_SECONDS --reason 'Paused the test worker on purpose'
```

The command requires exactly one retained match on that Mac for that project and lane. It
appends the reason to the timing history and leaves the original record and receipt intact.
To do this on another Mac from this Mac, run the project's launcher with those `timing`
arguments through `qk remote admit --host HOST --`.

**Quiet lanes.** An admitted leaf lane with at least five comparable released holds on its Mac
stops by default when it has made no progress (no log output, no CPU, no new or ended process) for
1.5 times the longest of its latest twenty holds. A member with too little history of its own
can use its group's holds: each member's quiet interval fits inside the whole group hold.
With fewer holds, or unreadable history, it
reports only, after fifteen minutes (or its `unmovedMinutes`). A self lane's polling wrapper has
no default monitor; the admitted lanes doing its work are watched instead. This applies to
`qk run`, a pre-push hook's lanes and the merge queue, on the Mac that runs the lane.

Queuekeeper's own supervision is not the lane's progress. A runner below the lane that is waiting on a
command and polling it, such as `qk apple simulator-tests`, counts only when it uses more than 15% of a core
for each command it is waiting on, at most 50% in all; polling takes less, and work of its own, such as
reading a large result, takes more. Every other process counts however little CPU it uses, and so does
a runner that cannot register that it is supervising, so these stalls are missed rather than work
stopped. A test that runs in a simulator or on a device is not one of the lane's processes: while it
prints nothing and `xcodebuild` waits on it, the lane is quiet, so set a lane's bound above its longest
silent test.

The same holds in an emulator, although the emulator is one of the lane's processes. While
`qk android emulator-tests` runs a lane's tests, what the instrumentation reports, in `KIND.log`, is the lane's
progress, and the CPU of the emulator that runs them, and of everything it started, is not: an emulator
uses CPU whether or not a test is stuck. A test that reports nothing for longer than the lane's bound is
stopped, since the instrumentation reports only as each test starts and ends. Booting an emulator,
installing and building count as they did. With several emulators in one lane, the lane is quiet only
when every process still counted is, and no running kind or shard has reported. A stopped lane releases its
emulators before it ends, which can take up to two minutes.

The progress record's `lastProgress` says what last counted: when, the log if it changed (a test
report file, such as an emulator's `KIND.log`, as well as the lane's own), the processes that used CPU,
began or ended, and `testsEnded`, the report files that stopped being watched. While tests run that way,
the record names those files as `testReports` and the processes left out as `idleProcesses`. Before a stall stops a lane, the Apple plugin saves a `sample`
of each `xcodebuild` in the lane, as `NAME.xcodebuild-PID.sample.txt` in the lane's results folder. The
stop waits at most 15 seconds for it, then looks again: output, a process that began or ended, or CPU
used after the sample calls the stop off and starts a new quiet interval.

The current and longest quiet interval go beside the log in `run.progress.json` (a group's
`lanes/NAME.progress.json`), and the lane receipt keeps them under `stall`, so they also come back
from another Mac. An explicit `stall` keeps its existing `results/progress.json` path.
The record's `pausedQuiet` is a trial reading of the same samples that pauses over a gap instead of
starting again. Nothing acts on it.
A `compileFirst` step keeps its observations in `compile.progress.json` and in the lane receipt.
`qk queue status` and `qk admissions now` show live observations. A quiet report names possible blockers outside the current process
tree: processes still in its groups or holding its pipes. Missing pipe evidence is named too;
sharing a pipe alone never authorizes stopping another process. Missing CPU or log observations,
sleep and delayed samples reset the quiet interval. The bound is measured in consecutive observable
seconds. Process-table calls on macOS can stall during process creation or simulator startup, and
measurements on loaded Macs have found observation gaps lasting minutes. A stop may come later
than its bound, and recurring gaps can prevent a confirmed quiet stop altogether. The lane's
ordinary timeout still applies. See [#75](https://github.com/vocaro/queuekeeper/issues/75) for the
qualification and [#596](https://github.com/vocaro/queuekeeper/issues/596) for improving continuity.

A project's `stall` setting overrides this default. `"stall": {"seconds": 600, "action": "report"}`
turns stopping off for that lane, even with history. To declare a different measured stopping bound:

```json
"stall": {"seconds": 600, "action": "stop", "reason": "Healthy runs were quiet at most 240 s"}
```

A stopped lane is unmeasured (exit 3). A hook or script that turns every nonzero exit into 1 must
keep 3 first. `"primaryControl": true` leaves out the CPU of a polling controller, such as
pytest-xdist's main process, so its polling cannot hide stuck workers.

**The gate's budget.** `budgetMinutes` on `gate` is a target for its own work, measured from
admission to the end, not the wait for admission. When the median of the last 10 passing runs on an
unloaded Mac (at least 3) passes the budget, `qk land` and `qk doctor` warn after each landing,
naming the slowest parts and, beside them, the median wait. Runs on a Mac at or above its busy
limit are left out, except whole-host gates, which can reach the limit on their own. The reading
covers all CPU work on the Mac, including work outside admission. When the warning appears, look
for an open budget proposal on the project's issue tracker. If none exists, open one naming which
check could move to `release.lanes`. Add a reading to an existing proposal only if it adds
materially different evidence, such as a much higher median or fewer runs left out for load. The
owner approves a move or a higher budget.

`qk doctor` also warns of a `gate` with no budget and, in a project that loads a mobile platform's plugin, of a
`gate` that takes a physical device.

**Release lanes and when they are due.** `release.lanes` names the checks that run on the release
commit instead of on every landing. So that a regression is found while there are few commits to search,
`qk land`, after its result, and `qk doctor` warn when a release lane is due: since that lane's own last
pass on `main`,

- more than `release.maxCommits` commits changed code (50 when left out);
- or more than `release.maxDays` days have passed (14 when left out);
- or a commit changed a file that can alter everything the lane checks. The Apple plugin names
  `Package.resolved`, `Info.plist` and `*.entitlements`, and `release.dueAtOnce` adds and excludes paths;
- or the lane has no pass on `main` at all.

The warning names each lane that is due and why, and the commands to run on `main`'s tip. It stops
nothing. A commit counts when it changes a file that a code lane reads (see `queue.unread`) and that is not
a test's. A pass counts when the whole lane passed at exactly a commit of `main` with no uncommitted
changes, on any Mac if this repository keeps its receipt, or in any of its worktrees here.

`release.limits` gives a lane its own limits, such as a slow device lane that can run less often:

```json
"release": {"lanes": ["unit-device", "voiceover"], "maxCommits": 50, "maxDays": 14,
            "limits": {"voiceover": {"maxCommits": 150, "maxDays": 30}}}
```

Each limit is a positive integer, and `limits` may name only lanes in `release.lanes`. A limit that a lane
leaves out is the shared one, and otherwise the default.

`false` turns the warning off, as far as you choose:

- as `maxCommits` or `maxDays`, it removes that one limit, for every lane or, in `limits`, for one;
- as a lane's entry in `limits`, that lane is never called due, for any reason, though it stays a release lane;
- as `limits` itself, no lane is.

`release.dueAtOnce` says which files make every lane due when they change. A path is a file, or a folder
ending in `/`, and each has its reason. `paths` adds to the plugin's files, and may name a test's or a
document. `exclude` wins over both, and an excluded file's change still counts as a code commit:

```json
"release": {"lanes": ["unit-device", "full-matrix"], "maxDays": false, "limits": {"full-matrix": false},
            "dueAtOnce": {"paths": {"project.yml": "changes every target's build settings"},
                          "exclude": {"scripts/probes/": "probe apps, not the product"}}}
```

**Running past its usual time.** Each passing whole run of a lane adds its own time, from its
command's start to its end without the wait for admission, to the Mac's timing history. A lane's
baseline is the range it usually takes: from the median to the 90th percentile (p90) of its last 20
passing runs on that Mac, once there are at least 5. While a lane runs, it warns once when it
passes the high end of that range, saying how far over it is:

```text
queuekeeper timing: warning: gate is taking longer than usual (usually 10m–12m, 2m over)
```

Every estimate is said to the nearest whole minute, a tie rounding down (`10m30s` is `10m`), and a
range whose ends round to the same minute is said once: `11m40s–12m05s` is `12m`, and the warning
reads `(usually 12m, 2m over)`. An estimate under 30 seconds is `<1m`, and an hour or more reads
`1h 5m`. "Over" is said only once the lane is a whole minute past the range. Times that are measured,
such as a run's elapsed time, keep their seconds, as do the `--json` fields.

When the lane starts work with a baseline, the queue shows what it usually takes (`usually 12m over 20 passing runs on that Mac`) on
the Mac running it. These times describe past lane work and exclude waits for admission. A group
shows the timings of its members with history, since the group has no baseline of its own.

For a single lane running on this Mac, the queue subtracts its elapsed work from the ends of its
usual range to show a rough range of work left. After the low end it shows the time left to
the high end, and at the high end the estimate ends. `qk queue status --json` includes the range as
`remainingWorkSeconds` with `low` and `high` bounds. The range uses recent passing runs and is
independent of current load. Remaining work for groups and remote lanes is unknown.

**When an entry will land.** While a worker runs, `qk queue status` gives each waiting entry a
landing range, and `--json` gives it as the entry's `landingEstimate`: `low` and `high` in seconds
from now, `rounds`, and `basis`, which names each round counted. The range adds the running round's
time left to the rounds ahead of the entry, its own included, batched as the worker batches them: a
passed batch is pushed first, a `--front` entry and a `--no-gate` or `--alone` entry each go alone,
docs-only entries go ahead of code on the docs lanes, and the rest ride one batch. Each round counts
from the p25 to the p90 of the last 20 passing rounds of the same workload on the same Mac, given
at least 5. The low end is therefore a time about three rounds in four do not beat, so it can be called the earliest
landing; it was once the median, which half of the rounds beat. A workload is the lanes a round runs, the group members its paths select and those
lanes' definitions in `queuekeeper.json`, so a changed gate command starts its history again, as
`qk timing stale` does for the lanes it marks. A round not yet on its last lane's Mac takes the
widest range of the Macs with history. Past waits for admission are in those times; current load
is not weighed apart. Rounds ahead are assumed to pass. When the history cannot say, the entry's
estimate is `unknown` with the reason, such as too few comparable rounds, a round past its p90, a
bisect, a failed gate being weighed, a stacked gate, a hold or no worker:

```text
queued   20261124-101500-1a2b3c4d  Add the parser
         lands in roughly 14m to 21m (about 10:30 to 10:37), after 2 rounds: the running round has run 6m02s, against 12 passing rounds on this Mac; a code round of 1 entry, by whichever Mac takes it: 12 passing rounds on this Mac
```

Each estimate the queue shows is also written to the journal, as an `entry.estimated` event, when an entry's
estimate is first shown and again when it becomes known or unknown, its reason or round count changes, or the time
its low or high end names moves by more than 5 minutes or a fifth of its span, whichever is larger; a steady
estimate that only counts down writes nothing. `qk queue estimates` compares those estimates with the landings the
journal holds, judging each entry that landed by the first range it was shown: the share that landed before the low
end, inside the range and after the high end, and the entries whose first estimate was unknown, by reason.
`--since WHEN` leaves out entries first estimated before WHEN, and `--json` gives each entry's row.

```sh
qk queue estimates
qk queue estimates --since 2026-12-09 --json
```

Writing the journal never changes or stops the queue or the command that shows the estimate.

The warning goes to the lane's log and to `qk run`'s output, which the queue's gate log keeps.
`qk queue status` and `qk land --wait` (or `qk queue wait`) show it beside the running gate as
`timing: warning: ...`, including for a gate on another Mac. Their JSON results include it under
the gate's `timing`, and `qk queue result --json` lists it with any notice in `timing`. A warning
only informs; the lane goes on.

A lane can also fail when it runs too far past its baseline:

```json
"gate": {"command": ["..."], "timeout": 3600, "timing": {"fail": "+25%", "minSamples": 10}}
```

`fail` is relative to the p90: a percentage (`+25%`) or a time (`+90s`, `+2m`, `+1h`). It applies
only once the baseline has `minSamples` runs (10 by default, at least 5). Past it, the lane is
stopped as a stall is, and fails (exit 1) rather than going unmeasured: a lane that became that
much slower is the change's to explain. A busy Mac can push a run past it too, so leave room.
`"warn": false` turns the warning off and keeps a `fail` threshold.

A lane group has no `timing` of its own. Each lane in it is timed against its own baseline as it
runs in the group, with its own `timing`, and a passing lane adds to its own history. A lane past
its threshold fails the group. The group's live record holds each lane's warning.

**A lane's target.** The baseline is the lane's own history, so a lane that has always been slow, or
that slows a little with each change, sets nothing off. `targetMinutes` states how long a lane is
meant to take, inside its `timeout`, on any lane with a command, such as a member of the gate's
group or a lane in `release.lanes`:

```json
"unit": {"command": ["..."], "timeout": 1800, "targetMinutes": 8}
```

A lane that `queue.preflight` lists and that gives no `timeout` runs under the 5-minute preflight
limit, so config refuses a `targetMinutes` of that lane past 5, naming the limit and that
`queue.preflight` sets it; give the lane a `timeout` of its own to hold a longer target.

Each whole run that ends by itself, passing or failing, past its target warns once, naming the
lane, its time and its target:

```text
queuekeeper timing: warning: unit took 9m12s, past its target of 8m00s (targetMinutes 8)
```

The warning goes where the baseline's goes: the lane's log, `qk run`'s output, the run's receipt
(`timing.targetSeconds` and `timing.pastTarget`), the live record that `qk queue status` and
`qk land --wait` show while the gate runs, and `timing` in `qk queue result --json` and
`qk land --wait --json`. A run inside its target says nothing, and a target never fails or stops a
lane. A run that its timeout, stall bound or timing threshold stopped shows that limit's notice
instead. A lane in a group is judged against its own target; a group takes no target of its own.
The target may be fractional, and a target past the lane's `timeout`, or past the 2-hour default
when the lane gives none, is refused. `qk doctor` does not judge targets. The gate's
`budgetMinutes` stays apart: it judges the median of the gate's recent landings, while a target
judges each run of its lane.

**What a stopped lane tells an agent.** When a lane's `timeout`, stall bound or timing threshold
stops it, it prints a notice to its log and its output:

```text
queuekeeper notice: gate reached its timeout: do not raise the limit just to make the gate pass: ...
```

By default the notice says not to raise the limit just to make the gate pass, but to find what made
the lane slower. A lane's `notice` replaces it, and a stall's own `"notice"` replaces it for
a stall. A lane in a group that its own limit stops shows its own notice. Raising a limit is the owner's call.

**After a deliberate change to a lane's work.** When a change makes a lane do more on purpose, mark
its timing history stale so that earlier, shorter runs stop setting off warnings, thresholds and the
gate's budget:

```sh
python3 scripts/qk timing stale gate --reason "UI tests moved into the gate"
```

Use `--all` in place of lane names to mark every lane. The baseline then waits for 5 new passing
runs, the fail threshold for `minSamples`, and the gate's budget median leaves out gate runs that
settled before the mark. A run sent to another Mac carries the mark there. The mark is kept on the
Mac where you ran the command, which is also where the queue's worker runs. `qk timing show` (or
`--json`) lists each lane's baseline, fail threshold and latest stale mark. The [dashboard](#the-dashboard)'s Trends tab
draws them over each lane's recent passing runs.

**Sizing a timeout from every Mac.** Doctor judges a lane's `timeout` against the slowest of the farm's
Macs, so `qk timing show --all-macs` lists each lane's baseline and longest eligible run on this Mac and on
each Mac of the farm that takes work, and `qk timing runs LANE --all-macs` lists each Mac's retained passing
runs as doctor reads them: those before the lane's stale mark (this Mac's mark applies to every Mac), those
excluded from timeout advice, and those older than the newest 20 are marked, and a line says what doctor
judges from each Mac, or that it has fewer than 5 eligible runs. `--host NAME` reads one Mac, this one or a
farm Mac. The other Macs' histories are asked for as `qk doctor` asks for them, over its connection to each
Mac; one that cannot be reached, or whose Queuekeeper does not report its history, is named with the reason
and the others are still shown. With `--json` each Mac is an entry in `macs`.

A lane run on this Mac with `qk run` records its command's own time, without its wait for admission, as
`workSeconds` in its receipt, and as `result.phases.work` in the copy kept by commit under
`.git/queuekeeper/remote/COMMIT/LANE.json`, where a run dispatched to another Mac has it. A passing whole
run adds to the timing history whatever its lane, so a lane that has had no baseline can still be sized
with `qk timing runs LANE`.

### Waits in script tests

Use `queuekeeper.waiting.wait_until` with a progress probe for work whose duration varies, such
as a build or a simulator run. Set the stall bound for the longest expected gap between signs of
progress. For a command that normally finishes in seconds and only needs protection from a hang,
use a timeout such as `timeout=waiting.stretched(30)`. Process probes that call `ps` can add
substantial overhead on a busy Mac.

A project that cannot import Queuekeeper, such as one whose code may depend only on the
standard library, can stretch a hang guard itself by the one-minute load per core:

```python
import os

timeout = 30 * max(1, os.getloadavg()[0] / os.cpu_count())
```

`waiting.stretched` uses the highest one-minute load its process read in the last two minutes
rather than the one just read, because a saturated Mac's load can fall by hundreds within seconds.
It also doubts a peak under one per core while the CPU is 95% or more busy, and then stretches the
bound 24 times; the standard-library version does neither. The reading used, with that peak, is what a
run's evidence records. VoiceOver foreground stages also check CPU saturation at modest loads,
resample during an operation, and account for successful stage durations measured on the same Mac,
with each stretch capped at 24 times.
Keep `# wall-clock: REASON` for bounds that are the behavior under test or a cleanup's grace
period, not for hang guards.

In a purchase preparation test, the
fake lane normally took about 2 seconds. The same admitted runs alternated a `ps`-based
progress wait with `subprocess.run(..., timeout=30)`.

| Mac and one-minute load | Progress wait | Subprocess timeout |
|---|---:|---:|
| Workstation, about 40 | 7.7 s | 9.9 s |
| Workstation, rising to about 195 | 98.4 s | 16.2 s |
| Build host, about 400 falling to 275 | 93 s | 12.9 s |

A separate `ps -A` listing took 5 seconds on the workstation at a load of 180, so repeated
process listings may have contributed to the slowdown. The 93 s and 98.4 s measurements cover
whole runs. The test switched to a stretched subprocess timeout.
See [#92](https://github.com/vocaro/queuekeeper/issues/92) for the measurements.

`qk doctor` flags fixed waits in Python tests and their fixture source, in every file that Git
tracks or would add (a new file it does not ignore), including a literal `timeout` default of
20 seconds or more passed directly to a recognized wait.
Its advice names both `waiting.stretched` and the standard-library factor above.
Use `# wall-clock: REASON` on a bound that measures the behavior under test or specifies a
cleanup grace period.

### Every test has a lane

Give every test a lane that selects it: the landing gate, a lane in `release.lanes`, or a
named on-demand lane whose runbook or issue says when to run it. Give any test with no lane
a lane or remove it. Label a retained qualification or measurement as a record and leave it
out of the project's test coverage.

`qk doctor` reports `testLanes`: whether every Python test module that Git tracks or would add, and with
the Apple plugin every XCTest class and Swift Testing suite, is selected by some lane. It reads
`qk unittest` and `python3 -m unittest discover` commands and their filters, and the Apple plugin
reads `swift test`, `qk apple xctest`, `xcodebuild test` and `qk apple simulator-tests`. Without that plugin,
Swift tests are not counted. Its result is `every-test-has-a-lane`, `tests-without-a-lane` (listed under
`noLane`), `could-not-tell` (some lane runs a script it cannot read) or `no-tests-found`. Only the
first is a pass, and none changes a gate.

For a lane it cannot read, say what it selects; and name test paths kept only as records:

```json
"testLanes": {
  "selects": {"ui": ["UITests/"], "spelling": []},
  "skip": {"Tests/Archive/": "old fixtures kept as records"}
}
```

With the Apple plugin, `qk doctor` also warns of a lane that runs one selection on both an iPhone
and an iPad simulator, since tests that do not depend on the idiom then run twice. A lane in
`release.lanes`, a lane per idiom, or a lane whose `idioms` says why its whole selection depends on
the idiom gives no warning.

It warns too of lanes that run one selection once per appearance or content size, where only a
view's snapshot tests should multiply: a lane whose command names two values of either, or two lanes
whose commands differ only in them. It reads `--appearance`, `--content-size`,
`--content-size-category`, `--dynamic-type`, `-AppleInterfaceStyle`,
`-UIPreferredContentSizeCategoryName` and `xcrun simctl ui DEVICE appearance|content_size VALUE`,
also inside a `bash -c` line. Run the other tests once, or say in the lane's `dimensions` why its
whole selection depends on them, such as that it selects only snapshot tests. A lane in
`release.lanes`, or lanes whose selections differ, such as a deliberately narrow second appearance,
give no warning. Like the idiom check, it reads only the lane's own words: a script that sets the
simulator's appearance itself is not seen.

And it warns of a UI test target whose direct `waitForExistence` or `waitForNonExistence` calls are
spread over more than one file. XCTest first checks such a wait a second after it starts, so each
wait for an element already on screen costs a second. Put the waits in one helper file of the
target that checks the condition first (`exists || waitForExistence(timeout:)`). A wait that keeps
XCTest's, inside a measured window or watching for a change, says so with `// xctest-wait: REASON`
on its line or the line before. A UI test file is a tracked Swift file that imports XCTest and uses
`XCUIApplication` or `XCUIElement`, outside `evidence/`; its target is its nearest folder whose name
ends in `Tests`. These are warnings, which change no gate.

### Admission

Ten agents that each start a build at once make every build slow and every timing meaningless.
So every lane, and every command run through `qk admit -- COMMAND`, first asks a Mac for a
*slot*, in one first-come, first-served queue per Mac. A private pool of your own, such as
`mkdir` locks in a scratch folder, is a second queue that ignores load and that exclusive work
cannot exclude, so don't build one.

```sh
qk run LANE                      # a configured lane
qk run test -- --filter SUITE    # arguments after -- are appended to the lane's command
qk admit -- xcodebuild test -scheme SCHEME -destination "platform=iOS Simulator,id=UDID"
```

`qk admit` reports nothing and takes no subcommand: `qk admit status` is refused with exit 2 before any
request is made, as is a bare first word that names a `qk` subcommand and no executable on `PATH`. Use
`qk admissions now` to see what holds a slot, and `qk admit -- status` to run a command of that name.
`qk admit` runs the command in the current directory with its output on the terminal, records a
receipt in `.build/queuekeeper/admit/`, and may run it on another Mac unless you add `--here`.
The command's standard output is the same bytes wherever it runs: when another Mac runs it, that
Mac's own status lines and the command's standard error come back on your standard error, so
`qk admit -- COMMAND > FILE` captures only what the command wrote to standard output. The dispatch's
`output.log` keeps both, in the order they arrived.
Use `--label NAME` for a command requiring a host capability recorded in its Mac settings, or a toolchain that
`queuekeeper.json` declares, whose `paths` then come first on the command's `PATH`. Repeat
the option to require several labels. The Mac checks those labels before it starts the command.
Without one, a bare `python3` is the first on the `PATH` of the Mac that runs the command. When it lacks a module that
the project's own checks import, look for the environment they use
([Selecting a project's Python environment](#selecting-a-projects-python-environment)) before installing anything.
The project's top-level `"labels"` apply to every `qk admit` as well, and `--label` adds to them.
`--timeout SECONDS` bounds the wait for admission (5,400 s by default). With `qk admit --here`,
the command gets its full `--time-limit SECONDS` (2 hours by default) once it starts. If local
admission times out, `qk admit` exits 75 without running the command. It reports the wait and its
blocker on stderr, and the Mac's admission log records the request as `timed-out`. Add `--json`
to put one result on stdout and route the command's output to stderr. For an exhausted admission
wait this result includes `outcome: "timed-out"`, `commandRan: false`, `timeoutSeconds`, and a
`reason` naming the blocker. The `exitStatus` is 75, the same as the command's exit status. A
command that actually runs and returns 75 has no admission timeout outcome. For a
[bounded device run](#bounded-runs-on-a-device) that is already underway, waiting for admission
still reduces the time left in the device reservation.

Queuekeeper's own runners, `qk unittest`, `qk apple xctest`, `qk apple simulator-tests` and `qk unity test`,
take admission by themselves when started alone and reuse it when a lane or `qk admit` started
them. Any other command, such as a bare `swift test`, takes no slot unless run with `qk admit`.

Don't wait for a quiet Mac before starting work, and don't poll `uptime`, `top` or the load
average: on a busy Mac the load stays in the hundreds, so such a loop never fires. Admission waits
for a slot and chooses the Mac.

#### Choosing the request

| Request | How | For |
|---|---|---|
| One slot | `qk admit`, or a lane with `"resource": "heavy"` or none | Builds, tests, setup |
| Model | `qk admit --model`, or `"model": true` with `"resource": "heavy"` | On-device generation, MLX, Core ML that uses the GPU: one slot plus the Mac's single model lock |
| Wide | `"width": N` on the lane or its group | A gate that runs N processes side by side and needs less than the whole Mac |
| Whole host | `"wholeHost": true` on the lane or its group | A gate that runs the project's suites side by side and needs the whole Mac |
| Exclusive | `qk admit --exclusive`, or `"resource": "exclusive"` | A timed or whole-machine measurement only |
| Self | `"resource": "self"` | A script that admits each of its own parts |

- **A lane declares its width.** Admission counts a gate that starts N processes itself as one job, so
  a Mac can be overpacked with several of them. `"width": N` makes admission count it as N slots:
  it waits until N are free, takes them (the guaranteed slots first, then slots beyond them), and
  one-slot work uses the rest of the slots beside it, up to `slotsMax`. On a Mac with `slots` 3 and
  `slotsMax` 7, a width of 5 leaves two slots to one-slot work; `wholeHost` leaves none. `"width": "jobs"` reads N from the lane's own `qk unittest --jobs` (`-j`; the
  runner's default of 4 when it has none) or from a group's `jobs` (else its lane count). A lane
  never takes its width silently from `--jobs`: say `"width": "jobs"`. A width that reaches
  every slot of the Mac the lane runs on (`slotsMax`), or goes past them, is `wholeHost` on that
  Mac: while the lane waits, it keeps its place in that Mac's queue as a `wholeHost` lane does, and
  its output says `holds a place in NAME's queue while it waits`. `wholeHost` stays as the whole Mac,
  and a lane says one or the other. To move a gate off
  `wholeHost`, run it a few times and read the `queuekeeper width:` line, which says `width N would do,
  in place of wholeHost: set "width": N on the lane`; then set `"width": N` in place of `"wholeHost": true`.
  Queuekeeper counts the width you declare and trusts it: it does not read the gate's load to decide what
  fits beside it, because a gate's load dips between its phases. A width too narrow lets a Mac be overpacked;
  the line and `qk queue doctor` say so. A waiting wide lane keeps the guaranteed slots from later work as
  a whole-host lane does, so it cannot starve. Placement offers it to a Mac with its N slots free; it
  takes no waiting place on other Macs, as a whole-host lane does. Every Mac that may run it needs a Queuekeeper that
  knows `width`: an older one refuses the project's configuration as unknown. `qk admissions now`
  names a wide holder or waiter with its slots, and `qk admissions log --wait-breakdown` counts wide
  requests as their own kind, between whole-host and one-slot.
- **Queuekeeper measures how wide a lane really is, and tells you; it never changes the width.** Each
  passing whole run of an admitted lane is measured over its process tree: the cores it used on average
  (CPU time over the wall time of its command), the cores it used at its peak (the 95th percentile of
  once-a-second samples of the tree, processes that ended between samples included), and the most memory
  the tree held. The run is kept with this Mac's timing history. Runs recorded before samples included
  ended processes read their peaks low, so they suggest nothing; the line returns after five new ones. Runs shorter than 30 seconds measure nothing, and a run that shared the Mac with other
  work, which was using 15 points or more of it beside the lane, is kept but not counted, since a starved
  run measures low. From the newest 10 counted runs since the lane's last `qk timing stale` mark, once
  there are 5, `qk run` ends with one line, such as `queuekeeper width: gate: declared 8, used 2.9 avg /
  5.4 p95 over the last 10 runs; width 6 would do`: the p95 is the highest of those runs' own, and the
  width rounds up it or the average, whichever is higher. It says when memory, not the CPU, sets the width: the memory the runs held against
  the share of the Mac's memory their slots are. `qk queue result` shows the line among a gate's timing
  lines, the run's receipt has a `footprint` object, and `qk queue doctor` adds a note when a declared
  width, or `wholeHost`, is well off what the lane used (at least half as wide again and two slots wider
  than needed, or a quarter narrower and a slot short), saying what would do in place of `wholeHost`.
  A lane sent to another Mac is measured on that Mac, and its history is that Mac's.
- **Only the timed part is exclusive.** Build and set up with `qk admit --here`, then run the
  timed part alone with `qk admit --here --exclusive`. Both need `--here` so they run on the same
  Mac. An exclusive request inside a one-slot admission is refused, so a lane that needs both is a
  `self` lane. A lane group can neither be `self` nor run a `self` lane.
- **A step that waits for a person is not exclusive.** Nobody can say how long an answer takes, and
  while exclusive work runs, no other work starts on that Mac. Run a step that needs someone, such
  as one that stops at a password or permission prompt, outside exclusive admission. If it can't be
  separated from exclusive work, make sure the person is there first, and give the command a short
  limit of its own: `qk admit --exclusive --time-limit SECONDS -- COMMAND`. The limit counts from
  when the command starts, not from when it asks for admission. At the limit Queuekeeper stops the
  command, releases the Mac and exits 3 (unmeasured); without `--time-limit` that takes 2 hours.
  Then ask the person, and take the Mac again once they answer.
- **A gate suite is never exclusive.** `qk admit --exclusive` refuses a command that is word for
  word a lane's `command` or `compileFirst`; run it with `qk run LANE`.
- **A check that voids itself on a busy Mac doesn't belong in a shared gate.** Admission judges
  only when a run starts. Give such a check its own exclusive lane, listed in `queue.lanes` after
  the gate, or admit it from a `self` lane with `--exclusive`.
- **Exclusive work settles first.** It holds every slot and the model, then waits up to five
  minutes for the CPU to read under 25% busy, and starts anyway at that bound. Its command then
  finds what admission read in `QUEUEKEEPER_HOST_BUSY`, `QUEUEKEEPER_HOST_LOAD`,
  `QUEUEKEEPER_HOST_SETTLED_SECONDS` and `QUEUEKEEPER_HOST_QUIET` (1 when the Mac read quiet). A
  check that requires a quiet start can report an unmeasured result (exit 3) when
  `QUEUEKEEPER_HOST_QUIET` is `0`. This is a reading at startup. Work that starts outside
  Queuekeeper can still interfere during the measurement.
- **A model run that is timed** or compared with a baseline stays exclusive. Core ML pinned off
  the GPU (`.cpuAndNeuralEngine`, `.cpuOnly`) needs no model lock.
- **`qk doctor` warns** of a `self` lane whose command never calls `qk admit`.

Admission counts a lane as one job however many processes it starts, so bound its own
parallelism: `xcodebuild` takes a task per core unless given `-jobs N`, and a debug `swift test
--jobs N` is bounded. A release `swift test -c release` is not, whatever flags it gets. A script
that runs several jobs at once leaves at least one guaranteed slot for others.

#### A Mac's limits

Each Mac admits by its own limits:

- **Three guaranteed slots** open while the CPU's busy share is under the Mac's `busyLimit`.
- **More slots**, up to `slotsMax` (half the cores), open one at a time under the same limit,
  while memory pressure is normal and 30 seconds (`settleSeconds`) after the last one was taken.
- **At or over the limit** a Mac admits only its first job, so load that never asks can delay
  admitted work but never stop all of it.
- **A whole-host lane** runs alone: it starts once every slot up to `slotsMax` is free, the
  guaranteed ones and those beyond them, and nothing else is admitted on that Mac while it runs.
  While it waits, it keeps every slot from later work, so they drain toward it. A wide lane is no
  whole-host lane: it takes its width and shares the rest of the Mac.
- **Backfill.** While a whole-host lane waits, a later one-slot `qk run` lane may still take a slot
  it keeps, when its usual time on that Mac (the p90 of its passing runs there) and a margin, the
  larger of a minute and a quarter of that time, end before every held slot is expected free.
  Each holder is expected to free its slot at its admission plus its own lane's p90 there. A request
  with no such history, such as `qk admit -- COMMAND`, or beside a holder whose end can't be said,
  waits behind the lane. A backfilled run that holds its slot past its usual time can delay the lane
  by as much: `qk admissions log` counts such overruns.
- **Passing queued exclusive work.** Exclusive work that waits for the Mac to empty holds later
  requests back, but not while it waits for something old. A later one-slot request may start ahead of
  it while work admitted before the exclusive request asked still runs and has held its slot for 10
  minutes or more. The usual limits still apply, and the request waits as before behind a whole-host
  or wide lane queued ahead of it. The exclusive work keeps its place and still runs alone. It may
  start later, by as much as the longest run that passed it, so give long work a `--time-limit` that
  fits it. Once the last run from before the exclusive request has ended, nothing more passes. The
  request that passed has `passedExclusive` in its `admitted` line in the Mac's admission log,
  `admissions.jsonl`: each exclusive request it passed and the running work that allowed it.
- **Nothing is preempted.** Work admitted while the Mac was quiet may grow heavy later.

The busy share is the CPU's time outside idle over about the last 15 seconds. `busyLimit` is 90%
by default; setup (`python3 tools/install-checkout.py`) writes 70% for the Mac it runs on, never
changes a value already set, and `--check` prints the limit in force. `qk farm add` leaves the
receiving Mac's admission limits alone.

A Mac's limits live in `~/Library/Application Support/queuekeeper/admission-limits.json` on that
Mac, with the keys `slots`, `slotsMax`, `busyLimit` (a percentage) and `settleSeconds`. Each is a
number or `{"perCore": F}`, and a key left out keeps its default, as in
`{"slots": 4, "busyLimit": 85}`. A file admission can't read, or one with an unknown key, refuses
all work on that Mac with an error naming the file. To load a Mac more, raise `slotsMax` and
`busyLimit`, not `slots`: every guaranteed slot added makes a whole-host gate wait longer there.

- `qk admissions limits` prints this Mac's limits and where each comes from.
- `qk admissions usage` prints every Mac's limits, its reading now, and its share of time at each
  count of admitted jobs and under a whole-host lane.

An environment variable named for a limit, such as `HEAVY_BUSY_LIMIT`, overrides the file for one
process. On the shared queue, set it for every session or none.

Tests of admission can use a private slot directory with `HEAVY_SLOT_DIR`. The private queue still
measures the Mac's real CPU busy share. Once one slot is held, a busy Mac can keep a second job
waiting even when the private queue has a free guaranteed slot. To keep host CPU load from
blocking that slot, set `HEAVY_BUSY_LIMIT=101` in the test fixture's environment, or put
`{"busyLimit": 101}` in the private directory's `admission-limits.json`. The CPU busy share can
reach 100%, so it stays below that test limit.

#### Waiting

A wait is expected. A waiting request prints `heavy: waiting (Ns): REASON` when it starts and every
five minutes after, naming the limit that refused it, the limit's value and where it was set, and
the request it waits behind. Behind queued exclusive work it also names the running work that the
exclusive work waits for, the longest running first, with when each was admitted and when it is
usually done:

```text
it waits behind exclusive work queued ahead of it: ExampleApp bench, which needs every slot and waits for: make docs (since 12:56, end unknown: no lane history); ExampleLibrary check (since 13:40, usually done by 13:52)
```

Times are the Mac's local time. "Usually done by" is the admission time plus the p90 of the lane's
passing runs on that Mac. The end is unknown for work with no lane history, such as
`qk admit -- COMMAND`, for a lane with too few passing runs there, and for one past its usual time.
At most three are named, then "and N more".

When work takes the whole Mac, the reason says what asked for it: in parentheses after the name of
work that is ahead or running, and at the end when the request itself needs every slot:

```text
it waits behind exclusive work holding the host: ExampleApp bench (asked for with `--exclusive`, and it also takes the Mac's foreground)
a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=3) free, and 1 is busy; its configured width of 8 reaches the Mac's slot limit
```

| Words | `slotSource` | Asked for by |
|---|---|---|
| ``asked for with `--exclusive` `` | `exclusiveOption` | `qk admit --exclusive` or `qk remote admit --exclusive` |
| `its lane is configured as exclusive` | `exclusiveLane` | `"resource": "exclusive"` on the lane |
| `its lane is configured as whole-host` | `wholeHostLane` | `"wholeHost": true` on the lane or its group |
| `its configured width of N reaches the Mac's slot limit` | `laneWidth` | `"width": N` on the lane or its group, on a Mac whose `slotsMax` is N or less |
| `its VM's width of N reaches the Mac's slot limit` | `environmentWidth` | The slots an isolated lane's VM profile costs, on such a Mac |
| `setting up a VM takes the whole Mac` | `vmSetup` | Queuekeeper's own VM baseline setup |

The Mac's foreground is separate: it is one run's use of the screen, keyboard and speech, and takes no
slot. A foreground job needs only the slots its request asks for, so a one-slot one runs beside a background
gate that leaves a slot free. Work that asked for both says both. No parentheses means that the record
names no source, as one from an older Queuekeeper does: the message says what is held, and the reason is
unknown.

The kinds of reason are:

| Kind | Waiting for |
|---|---|
| `slots` | A free slot, or every slot for a whole-host lane or exclusive work |
| `settle` | The CPU to show the last job admitted, within `settleSeconds` |
| `cpu` | The CPU's busy share to fall under `busyLimit` |
| `memory` | Memory pressure to return to normal |
| `model` | The run holding the model lock |
| `exclusive`, `wholeHost` | Exclusive or whole-host work queued ahead or running, or a wide lane's guaranteed slots kept for it; a one-slot request that may not backfill says why |
| `stranded`, `guard` | An entry no running admission vouches for (see [Stuck admission entries](#stuck-admission-entries)) |

**When somebody asks you to keep a Mac free**, submit your work as usual, and do not hold a landing back by
hand: admission and placement decide where and when it runs. Whoever needs a farm Mac free pauses it with
`qk farm pause NAME --reason WHY`, which the queue respects.

A VM setup or a guest keeps a record of the slots it reserved in the Mac's `environments.json`. If its
process dies, the record still counts as held slots, or as the model, though nothing runs in them. A
request refused for such a record names it, and says whether the process that supervised it still runs:

```text
all 3 guaranteed slots are busy and so is every slot up to HEAVY_SLOTS_MAX=7 (...); baseline setup (books-ui) retains its host reservation; its supervisor is gone: run `qk farm vm setup books-ui --host here --recover-setup --plan` on studio
```

- For a guest it says `environment attempt ID (PROFILE) is STATE; its reservation remains charged`,
  and the command is `qk doctor --isolation --host here ... --repair`.
- `its supervisor still runs` means that the setup or guest is still at work, so there is nothing to
  recover. If the supervisor cannot be checked, the message says that it is unknown. Neither comes
  with a command. The check can be up to a minute old.
- `the environment journal of MAC, environments.json, cannot be read (WHY), so every slot and the
  model are counted as held` means that no record can be named. Run `qk doctor` on that Mac.

The request's line in that Mac's `admissions.jsonl` lists the same records in `environmentRecords`, and
its `wait.blockers` counts these refusals as `environmentRecord`, apart from slots that running work
holds.

Arrival order holds across kinds: an older one-slot request runs before a later whole-host or
exclusive one. One-slot work may start ahead of older whole-host or exclusive work only as
[backfill or by passing](#a-macs-limits). A lane offered to other Macs keeps its place here meanwhile. A lane run's label in
these messages is its project and lane, such as `ExampleLibrary gate`; a `qk admit` request's is its
command line.

For exceptional work such as a phone install whose prompt you are watching, run
`qk admit --front --here -- COMMAND`. To move a request already waiting on this Mac to the front,
copy its **request** id from `qk admissions now --here` and run `qk admissions front REQUEST` here.
The last promotion goes first. Running work finishes normally and all capacity and device checks
still apply. Priority applies to the local wait only. Without `--here`, another Mac can still take
the command. Use priority only when the user asks for it, since repeated promotions can delay
ordinary work indefinitely. Other requests keep their arrival order.

To give up a request still waiting on this Mac, get its request id from `qk admissions now --here`
(`request` in the JSON), then run `qk admissions withdraw REQUEST` from the same agent or shell
session. The request stops on its next admission check and exits 75. If its slot was granted first,
Queuekeeper reports that the request was already admitted and lets the command continue.
An accepted withdrawal is also recorded independently of the transient queue entry, bound to
its request, place and process incarnation. Rebuilding that entry cannot undo acceptance.
Receipts remain while their process lives; cleanup removes only those whose process is proved ended.

The command applies while the request is waiting for a slot here and while its place is kept here
between waits and offers to other Macs; the request id is the same throughout. A farm-only
`--offload-wait` lane also publishes a request on its sender, without holding back local work,
and can be withdrawn between offers. A withdrawal
accepted before the next offer ends the request, and nothing runs. While the
request is offered to another Mac, `qk admissions now` marks the request as offered. Use the same
request ID to withdraw the active dispatch. While the next offer is still being prepared, the
withdrawal is accepted here and that offer is never sent. `qk remote admit --exclusive`, which is offered
repeatedly before it queues on the other Mac, has such a request here too. A merge-queue gate uses its own
lifecycle.

A run this session sent to another Mac, whether explicitly with `qk remote admit` or `qk remote run`
or as a farm offer, is withdrawn until that Mac admits it by the dispatch id the dispatcher prints (`remote: until
HOST admits it, qk admissions withdraw ID withdraws it`), also run from the same agent or shell
session. This Mac asks the other Mac over ssh, using the dispatch's own journal or live control there, and the run
there withdraws its request under its admission lock: if the request was waiting it ends, nothing
runs, and the dispatch finishes with exit 75; if it was admitted first, the command says so, exits 1
and leaves the run alone. A run that still waits for that Mac's screen, with no request in the queue yet, is
withdrawn the same way. So is one that waits for a checkout there, or whose checkout is being prepared: a step
already under way, such as placing a commit, is finished, nothing after it starts, and the checkout is free again.

A dispatch ID goes on naming its request when that dispatch ends with nothing run and the request goes on:
after a declined offer, or when a paused Mac hands the run back and it moves to another. The command then
withdraws the request wherever it waits, in this Mac's queue, between two offers or in a later dispatch. If the
request is moving from one to the next, the command follows it for up to 30 seconds. If it still cannot
withdraw the request, it exits 1, says that the request has not been withdrawn and names the ID to repeat. A
request in no queue, such as one waiting here for the screen or for disk space, is such a case. An ID
printed by an older Queuekeeper's dispatcher stops working once its offer is declined: use the request ID instead.

A run sent by an older Queuekeeper cannot be withdrawn before it reaches the queue, and an offer sent by one may
not be withdrawable at all; the command then says so. It exits 1 and changes nothing when the id is unknown, belongs to another
session, or when the other Mac cannot be reached
or runs an older Queuekeeper that does not take the dispatch-bound request; the request may then still
be admitted there. For a declining farm offer, acceptance ends the whole request with exit 75, without another offer or
a local admission. If the offer is lost while a withdrawal is unresolved, the sender returns an
unmeasured result instead of trying another Mac, unless it recovers a matching withdrawal receipt.
A confirmed busy decline without an accepted withdrawal still permits fallback. Older receiving
toolkits may refuse this protocol. A device-leased dispatch also supports withdrawal while waiting
in admission. Acceptance ends it with exit 75, records the outcome in the device reservation,
and prevents a notification-triggered rerun. The session keeps its reservation until it releases it.
A lost reply leaves the withdrawal command's outcome unknown. If the dispatcher also loses the
run's result, it checks for a withdrawal receipt for that exact dispatch. A matching receipt
ends the dispatch with exit 75. Without one the run is unmeasured (exit 3).
Repeat the withdrawal by dispatch ID in its original session to recover the receiving admission’s
durable receipt, even after the dispatcher and its journal have ended. Receipts
are kept for at least seven days. If the run has ended there and no receipt is found, no withdrawal
was accepted, or the Queuekeeper it ran with keeps no receipts: follow the dispatcher to its result,
since repeating the command cannot help. A run that ends while its withdrawal is being asked is
reported as ended at once.

When the wait times out, the request fails with nothing run and no lock reclaimed, naming the
reason, the Mac and what held it. When no Mac admits the work, the message gives another Mac's
reason and this Mac's.

Exclusive work admitted with a time limit of its own, `qk admit --exclusive --time-limit SECONDS`,
records when that limit ends. So does a lane that sets its `timeout`, such as a whole-host gate run
by `qk run`. A request waiting behind either is told at once when the holder is expected to keep
the host past its own deadline. For a whole single lane with enough recent passing runs on that Mac,
the expectation is the p90 of those runs counted from the lane's admission, not its limit: a gate
that usually takes 15 minutes with a 3-hour `timeout` says nothing to a request that waits 30
minutes, and says it only to one whose deadline falls before the p90. When it does, the line says
the holder usually holds the host until about that time, after the request's deadline, calls the
limit the worst case, and gives a `--timeout` long enough to outlast the usual time. It also shows
how long the holder has been admitted and the usual range it is judged by. A holder with no such
history, or one that has already run past its p90, is judged by its stated limit: the line names
when the limit ends, the request's deadline and a `--timeout` that outlasts the limit. Pass that
`--timeout`, or run the work on another Mac. Either way the request still waits until its own
deadline, since the holder may finish well before, and the line only says what it will do: keep
waiting. The timeout's failure repeats it. A holder whose limit ends before the deadline gets no
such line. So does a holder with no limit of its own: the 2-hour default, for a command or a lane,
is not a stated limit.

#### Who holds and who waits

```sh
qk admissions now [--json] [--here]            # every Mac now: holders, waiters, reasons
qk admissions log [--since WHEN] [--until WHEN]    # summarize this Mac's admission log
qk admissions log --wait-breakdown [--since WHEN] [--there LOG]  # waits by blocker and gates blocked by backfill
qk admissions waits [--since WHEN] [--kind screen]   # how often and how long lanes waited
```

`qk admissions now` asks every Mac at once and changes nothing. For each holder it shows the
slots, kind, hold time, CPU, and where the work comes from: repository, branch, worktree, agent
session and Mac; a lane the merge queue's worker started says `from the merge queue, round R (entries A, B)`
before these, with no session, and the JSON origin's `queue` field says the same; for each waiter, its wait and reason.
A holder or waiter that takes the whole Mac names what asked for it, as in ``exclusive (asked for with `--exclusive`)``
([the sources](#waiting)), or says `source unknown` when its record names none. Work that asked for the Mac's
foreground says `with the foreground`, whatever slots it takes. In JSON, each has `slotSource`, `askedWidth`
(the width, for work that takes the whole Mac by one) and `foreground` (true or false). Each is null when the record does
not say, and `slotSource` is also null for work that takes less than the whole Mac. `foreground` is about the request
itself: a device reservation a session made by hand is in `qk devices status`. The local reading and all
remote readings share a 10-second window. A Mac that misses it appears as `unknown`, never idle.
That includes the local Mac even with `--here`. Readings stay in farm order. Queuekeeper allows up to two more
seconds to check why a remote Mac did not answer and whether a paused Mac is offline. When that check
finishes, the reason says whether the Mac's ssh port still took a connection. A Mac
that did is there, but too busy or on too slow a link to answer in time, and one that did not is
likely off or away from the network. Paused Macs stay in the report with their recorded reason, session and time
(`paused` and `pause` in JSON), including their holders and waiters while they drain. A paused Mac that is
away is shown as `offline`, which is no failure; any other Mac that can't be read makes the command exit 1
([Taking a farm Mac offline](#taking-a-farm-mac-offline)). A holder whose process has ended is shown as ended; admission frees
it at its next attempt. A live whole-host queue place held while its lane waits elsewhere names
the sending Mac in the waiting list and as `heldFor` in JSON.

Admission origins in `qk admissions now --json` include `requester` (`merge-queue` or `session`).
The admission journal retains the same origin on lifecycle events, including the queue round
for worker lanes and the coding session for hand runs. Remote work retains the sender’s origin;
older records can omit it. Dashboard admission details show the requester and queue round.

Each running holder also says when it last made progress. A lane with `stall` reports its own
quiet interval ([Quiet lanes](#time-limits-and-the-gates-budget)). For every other holder,
`qk admissions now` reads when the files its work writes last changed, since it was admitted:
lane logs and `qk unittest` progress folders below the directory it was admitted in, and the
progress folder of a runner admitted for a bare command. The line names the kind of file that
changed last, or says that nothing has changed since admission. JSON gives the same as the
holder's `activity`: `quietSeconds` and `source`. This reads file times only. Work that computes
or waits without writing looks quiet, and another run in the same directory makes it look
active. A holder admitted by an older version names no directory, so its progress isn't observed.
`qk queue doctor` adds a note, never a finding, for a holder whose files haven't changed for
longer than its lane's own past holds on that Mac allow: one and a half times the longest of
the lane's latest 20 admissions that ended normally, once at least 5 are logged. A lane with
fewer, or whose measure is under 15 minutes, is judged by the default of 15 minutes, the time a
running gate may go without movement. The note names the bound that applied and where it came
from: measured from how many past holds, or the default and why. JSON gives the measure as the
holder's `quietBound`: `holds`, `longestSeconds`, `needed` and `seconds`, which is null when
too few holds are logged. A lane that is quiet for long stretches when healthy, or one too new to
measure, can state its own bound in minutes, which applies ahead of both, longer or shorter:

```json
"ui-tests": {"command": ["scripts/test-ios.sh"], "unmovedMinutes": 90}
```

Its admission records the bound, and anything its command admits records it too, so JSON gives
it as the holder's `unmovedSeconds`, and the note says the bound is the one its lane declares.
Nothing here stops a holder.

A fresh, verified JSON waiter can include `lane`, the configured name of a whole single lane
fixed to this Mac by `--here` or the lane's `here` setting. The field is optional. Groups,
filtered runs, raw commands, dispatches and older records have no lane field. It identifies the
lane within its configuration. A wait comparison needs matching workload evidence for each
timed run. The timing history records project and lane names and may record a revision. The
kept receipt at that revision describes only the latest retained run, so it cannot identify
the workload behind earlier timing samples. The wait comparison is unknown.

`qk admissions log` counts what asked for the whole Mac in each group, with requests from older versions as
`unrecorded`, and how many asked for the foreground. A group with no recorded source shows no count.

`qk admissions log --wait-breakdown` groups requests into whole-host, one-slot, and exclusive work.
It estimates time by blocker in proportion to each request's refused attempts. Whole-host requests
record whether the CPU was under its limit when all guaranteed slots were required and at least one
was busy. Older records can leave a withdrawal's scope or a blocker's details unrecorded.
The report counts how many requests with refusals in each group have a complete blocker breakdown.
It also shows nearest-rank p50 and p95 waits for admitted requests. The mean and maximum for all
requests include withdrawals. A wait that is offered to other Macs between its turns here is logged
in slices of about 30 seconds. The report joins slices by the gate's reservation ID where recorded,
otherwise by process, label, scope and timing. Whole-host work is also listed under each label, indented, so a project's
gate waits are read apart from another's. Without `--wait-breakdown`, each slice counts as a request.
A whole-host request that waits for slots beyond the guaranteed ones counts behind "slots beyond the
guaranteed ones busy". Each group that backfilled says how many of its requests ran beside a waiting
whole-host lane, how many overran their usual time and by how much in all; with or without
`--wait-breakdown`, an overrun is the time a backfilled run held its slot past its usual time.

**Backfill refusals.** With `--wait-breakdown`, a request counts once under each cause that
refused it. Only attempts blocked by a waiting whole-host reservation contribute to those counts
and estimated waits. An exclusive job holding the Mac takes precedence. The report distinguishes
a missing timing lane or too few passes on the request from the same problems on a running job.
It also counts holders already past their estimate and requests whose usual time plus margin
would exceed the time available. Older records can leave the holder's reason unknown.

**Gates blocked by backfill alone.** The report counts affected gates on this Mac and gives the
total and maximum time per gate. Each second counts once per gate while only its backfilled jobs
hold slots, even when several overlap. A gate can be blocked for 58 seconds with zero overrun
if the original holder finishes 58 seconds before the backfill. This measures slot occupancy.
Other admission checks and polling make the exact time the gate would have saved uncertain.

The interval ends when the last blocking slot frees, the gate withdraws or a Mac admits it.
For a missing gate outcome the live report asks the other farm Macs. To use saved logs instead,
give the measured Mac's log as an argument and repeat `--there LOG` for the other Macs' logs.
Only the measured Mac contributes slots and request counts. An ambiguous match or missing
endpoint counts as unknown. Cross-Mac durations assume the Macs' clocks are synchronized.

Each Mac's `checkpoints` list shows checkpoint runs recorded by compatible workflows, including those still
preparing their first lane or waiting for a slot. An unavailable reading is unknown. A held slot
also names its checkpoint when the report can match the slot to the checkpoint's dedicated
worktree, including a lane sent to another Mac when both Macs answer. The list is a snapshot.
It cannot keep a second checkpoint from starting; a
[checkpoint hold](#one-checkpoint-of-a-project-at-a-time) does.

`qk admissions log` summarizes each kind and label over a period: requests admitted and withdrawn,
their waits and what they waited behind, the loads seen and how admissions ended. Each Mac keeps
its own log in `~/Library/Application Support/queuekeeper/admissions.jsonl`; to read another
Mac's, pass a copy, the oldest file first:

```sh
qk admissions <(ssh worker \
  'cd "Library/Application Support/queuekeeper" && cat $(ls -r admissions.?.jsonl) admissions.jsonl')
```

`qk admissions waits` covers the waits the admission log cannot see, for an unlocked screen,
another Mac's foreground, disk space or an offer, as well as for admission. Each Mac keeps the waits
that ended on it; the command reads this Mac's and asks the farm's other Macs, and gives each Mac's
count, total and longest wait of each kind, then each project's lane. The period defaults to the
last 24 hours.

#### Load admission cannot see

Admission reads a Mac before it admits and cannot count work that never asks:

- code navigation through `sourcekit-lsp`, which builds the worktree at full parallelism (agents
  navigate with `grep` instead);
- booting a fresh simulator, Xcode's indexing and an open Xcode's own builds;
- a long measurement that holds a checkout's SwiftPM build lock, which a `swift test` in that
  checkout then waits behind silently.

Never stop another session's process merely because it is busy.

#### Trial runs

To try Queuekeeper without touching the live system, set `QUEUEKEEPER_TRIAL` to a folder's full
path and run in a throwaway clone. Every `qk` command, and everything it starts, keeps its state
there: admission, the farm, the device record, kept app builds and pinned checkouts. A trial's
farm has no Mac, `qk doctor` fixes nothing, and the queue pushes to the clone's own `origin`.

### Process supervision

Each lane, `qk admit` command and runner runs in its own process group and session, with a time
limit, and Queuekeeper follows every process it starts.

- **When the command ends**, anything it left running has 60 seconds to end before it is stopped
  (SIGTERM, then SIGKILL 10 seconds later). Leftover Xcode helpers, such as `DTServiceHub`, are
  stopped at once. The command's own exit status still counts.
- **A lane's `timeout`** stops the command the same way. The run is unmeasured (exit 3), never
  green.
- **A stop.** SIGTERM, SIGINT and SIGHUP stop the command and everything it started, with SIGKILL
  10 seconds later. A stop while still waiting for admission leaves nothing behind. A
  `qk apple simulator-tests --voiceover` run has up to 120 seconds instead, to switch VoiceOver off and
  release its simulators, and the run ends as soon as it has.
- **Uncertain runs.** After a failure, stop or timeout, Queuekeeper looks for anything still
  running in the command's process groups and sessions. If something survives, the run is marked
  uncertain and its slots stay held until that is settled, so leftover load is never hidden. A
  passing command is not checked, so a daemon it starts on purpose holds nothing.

#### Deadlines and stopping commands

Keep three deadlines apart: your tool's wait for output, a connection or launch timeout, and the
test's own deadline. A tool that returns before the command ends has observed nothing about the
command:

- **Follow an admitted command to its result.** When your tool's wait expires, the command is
  usually still running: resume it or read its log and `qk progress`, and don't start a duplicate.
  Wait for a confirmed result before starting dependent tests or pushes.
- **Never stop an admitted command's task to retry or end it early.** An agent tool's stop often
  sends SIGKILL a second or so after SIGTERM, before Queuekeeper has stopped what the command
  started; the run is then left uncertain, holding its slots, and its command may run on
  unsupervised. To end a run early, stop the command's own processes and let Queuekeeper follow
  them to a result.
- **Do not wrap `qk admit` or `qk land` in a shell `timeout`.** It counts the wait for a slot too, so it can
  stop the command before its work starts. Bound the wait with `qk admit --timeout SECONDS` or
  `qk land --wait --limit SECONDS`, and the work of `qk admit --here` with `--time-limit SECONDS`.
- **On a shared Mac, never pick a process to stop by its name**, as `pkill` and `killall` do: it may be another
  session's. Stop only a process you started, by its PID. The one exception is a fix in this guide that
  names the process, such as [a stuck CoreDeviceService](#a-stuck-coredeviceservice).
- **Start long admitted commands in the background**, so a foreground timeout never cuts them off.
- **Before ending a session or a subagent**, let its admitted commands finish. Stop only commands
  still waiting for admission, which hold nothing. Archiving or deleting a Claude Code session,
  quitting the Claude desktop app, ending a Codex session, or archiving a Codex Desktop thread
  stops its commands.

The [developer guide](developer_guide.md#how-agents-tools-stop-commands) says what each tool's
actions do.

#### Stuck admission entries

An admission whose owner has ended, or can't be confirmed running, holds nothing: admission stops
what is left of it and frees its slots at its next attempt. An entry left *uncertain* by a stop is
recovered automatically once its owner has ended and nothing it ran still runs, checked every
minute. Until then it counts as the slots it held, and other work admitted beside it says so.

```sh
qk admissions recover                       # list dead or uncertain entries
qk admissions recover PID                   # recover one, by owner PID or identity
qk admissions recover --host worker PID # one on another Mac
qk admissions remove PID --why "WHAT YOU CHECKED"
```

`qk admissions recover` changes an entry only when it can prove the owner and everything it ran
have ended; otherwise it exits 1 naming each process still running. Stop or wait for those, then
run it again. If the connection to another Mac drops, list there again before acting.

An entry recovery can't prove finished, such as one with no record of its commands, is for a
person: check with `ps` that nothing its owner started still runs, then remove it with
`qk admissions remove`, which checks what it can first and records your `--why`. `qk queue status`
and `qk queue doctor` say when a gate is stuck behind such an entry.

## The build farm

The build farm is the Mac you work on plus any other Mac you can reach over SSH.

### Pausing the whole farm

Run `qk pause` on the Mac that lists the farm. Give a reason with `qk pause --why "network repair"`.
Run `qk resume` on that same Mac when ready. Neither command needs a project.

The pause covers every repository in this account on this Mac and every registered Mac, including
a Mac already paused separately. Each Mac confirms its change and lists the PIDs holding admissions.
Running jobs finish. New entries are refused, including replacements. Workers wait between rounds.
Waiting requests keep their place and new heavy work waits, including local tests and work sent by SSH.
An immediate probe can still report busy. Use `qk admissions now` to see what is draining and
`qk queue status` or `qk farm list` to see the pause. It lasts until resumed.

A partial change exits 1 and names the Macs that did not confirm. Retry the same command or run
`qk resume` from the initiating Mac. It remembers even Macs whose replies were lost. Resume releases
the other Macs before this one. An independent pause from another Mac, downtime, manual pauses,
queue closures and holds keep their own rules. Repeating either command is safe.

Use a Queuekeeper version with these commands on every Mac and in each project's worker before
relying on the pause. An older worker already running keeps the rules of its loaded version.

### Adding and removing Macs

```sh
qk farm setup DESTINATION --add [--name NAME]  # prepare and check a Mac before adding it
qk farm add DESTINATION [--name NAME]   # configure AC sleep and add a Mac without tool checks
qk farm pause here                      # let running work finish on this Mac
qk farm resume here                     # take new work here again
qk farm list                            # the Macs, in the order work is offered to them
qk farm rename NAME NEW
qk farm pause NAME [--reason TEXT]      # offer it no work until `qk farm resume NAME`
qk farm pause NAME --wait               # and wait until nothing is left running there
qk farm remove NAME                     # take it out for good
qk farm foreground NAME [--off]         # allow lanes that take its screen, or not
qk farm device-record [NAME|here]       # which Mac's device record reserves physical devices
```

To free CPU on the Mac you work on, run `qk farm pause here`. It stops new heavy
admissions for your account across projects, including local tests. Running commands
finish and work can still go to other Macs. Local requests can reach their wait limit.
Queue workers and checks that need no admission can still run. Use `qk admissions now --here`
to see what is running. The pause lasts until `qk farm resume here`, even after a restart.
`qk farm list` shows the pause (`localPause` is true in JSON while paused).
Use the local commands without options.

The list lives in `~/Library/Application Support/queuekeeper/farm.json` on the Mac that sends
work. Nothing else names a Mac: no SSH alias or environment variable is read in its place. A farm
with no Mac that takes work runs every lane on this Mac.

- `qk farm add` reaches the Mac first and asks for its hardware UUID and local host name. The
  UUID tells Macs apart, so this Mac, or a Mac already listed under another name, is refused.
  Both ways of adding a Mac [configure and verify AC sleep](#ac-power-between-jobs) before registration.
- A Mac's history follows its hardware, not its name, so renaming it is safe.
- A paused Mac stays listed, is offered nothing, and finishes what it is running. To shut one down, see
  [Taking a farm Mac offline](#taking-a-farm-mac-offline).
- Work that already waits for a Mac when it is paused does not start there. It moves to another Mac that can
  run it, this one included, or keeps waiting for one that is busy. A lane sent to wait in the paused Mac's own
  queue, or for a checkout there, is taken back within about 10 seconds of the Mac's answer, unless that Mac has
  admitted it by then.
  Foreground work that still waits for the paused Mac's screen leaves that line within about half a minute. It goes
  only to another Mac that takes foreground work, never to this one, and joins the end of the line there.
  When no other Mac can run the work, it ends without running and says which Mac is paused: exit 75, or exit 78
  when the other Macs' settings decline it, which a merge queue holds for. `qk remote run` and `qk remote admit`
  come back with exit 75 instead of moving.
- A run that carries device reservations (`qk remote run --device`) ends its wait on a paused Mac the same way,
  with exit 75, and is not moved: another Mac may not reach the device by a way its owner declared. The session
  keeps the reservation throughout, so nobody else can take the device meanwhile. Send the run again without
  `--host` to use another Mac that reaches a declared device, or release the device.
- Work sent by name to a Mac that was already paused is left there, as whoever sent it chose that Mac.
- A pause stops every project's work there, so say why with `--reason`. `qk farm pause` records the
  reason, the time and the session that paused the Mac (`QUEUEKEEPER_DEVICE_OWNER`, else the agent's
  session, as `qk devices` does); a command in your own terminal records no session.
  `qk farm list`, `qk queue placement` and `qk doctor` show them, and say when they were not
  recorded, as for a pause an older Queuekeeper made. `qk farm resume` clears the record.
- Pausing a Mac that is already paused exits 0 and keeps the first pause's record, saying so, so
  that the session to ask stays named. The same owner's new `--reason` replaces its earlier one.
  Pauses are not counted: one `qk farm resume` ends the pause for every session.
- Removal is refused while work this Mac sent is still running there. Pause it meanwhile. Its
  [AC sleep setting](#ac-power-between-jobs) stays in place, its checkouts stay on it until
  you delete them, and earlier records of it are kept. The Mac that keeps
  the device record is not removed until another keeps it.

Messages and receipts name a farm Mac by its name in `qk farm list`. Older records may call
another Mac the *build host*; they still count.

### A farm Mac on another network

A farm Mac can stay at home while the Mac that sends work travels. The setup in [Add another
Mac](#add-another-mac) names it by its `.local` name, which resolves only on one network. To use it
from elsewhere, join both Macs with a VPN and point its ssh alias at its VPN address. The commands
below are for Tailscale, the VPN this was tried with.

Set it all up and [test it](#test-it-before-you-leave) while you can still walk to the farm Mac.

#### Give it a VPN address

1. On the farm Mac, run a VPN service that starts at boot, not when someone logs in. Of
   [Tailscale's macOS variants](https://tailscale.com/docs/concepts/macos-variants), only the
   open-source `tailscaled` runs before login:

   ```sh
   brew install --formula tailscale
   sudo brew services start tailscale
   sudo tailscale up
   tailscale ip -4
   ```

2. On the farm Mac's VPN entry, turn off [key
   expiry](https://tailscale.com/docs/features/access-control/key-expiry). Otherwise its key expires,
   after 180 days by default, and it is cut off until it signs in again.
3. On the sending Mac, install the VPN and set it to launch at login. If the Tailscale app's sign-in
   button does nothing, run `/Applications/Tailscale.app/Contents/MacOS/Tailscale login`, then
   restart the app.
4. In the sending Mac's `~/.ssh/config`, change the alias's `HostName` to the VPN address. Keep
   `HostKeyAlias`, or add it with the old `.local` name, so that ssh still knows the host key:

   ```
   Host ALIAS
       HostName VPN_ADDRESS
       HostKeyAlias NAME.local
       AddressFamily inet
   ```

   The alias stays the same, so there is nothing to add again with `qk farm`. If you added the Mac
   by `NAME.local` itself, that is the `Host` line. The address also works while both Macs are at
   home.
5. Turn on two-factor sign-in for the account that manages the VPN, which can add machines to it.

Queuekeeper passes its own `BatchMode`, `ConnectTimeout` (10 seconds), `ServerAliveInterval` (30
seconds) and `ServerAliveCountMax` (4) to ssh, and these override your `~/.ssh/config`. Other
settings there, such as `HostName`, `User` and `HostKeyAlias`, apply. It also gives the ssh port
only 3 seconds to answer before it runs a lane [on this Mac
instead](#unreachable-and-misconfigured-macs).

Homebrew's service has costs. `sudo brew services` leaves parts of the formula's folder owned by
root, so a later `brew upgrade` or reinstall needs you to remove them with `sudo rm`. The service
also runs as root from a folder that other administrator accounts can write to. Tailscale's
[`tailscaled install-system-daemon`](https://github.com/tailscale/tailscale/wiki/Tailscaled-on-macOS)
copies the program out of Homebrew; it has not been tried with this setup. **Do not upgrade the VPN
on the farm Mac from far away:** a failed upgrade can cut your only connection.

#### Keep it running

- **Sleep.** [Setup keeps the Mac awake on AC power](#ac-power-between-jobs). Keep it plugged in
  and leave a laptop's lid open.
- **Power failures.** `sudo pmset -a autorestart 1` asks a Mac that supports it to start again when
  power returns.
- **Updates.** A macOS update installed automatically restarts the Mac while you are away. Decide
  whether to allow that, given what follows.
- **FileVault.** With it on, a restarted Mac waits with its disk locked, and the VPN on it has not
  started, so you cannot reach it from another network. It also [rules out automatic
  login](https://support.apple.com/en-us/102316). macOS 26 and later can unlock the disk over SSH
  from the Mac's own network (`man apple_ssh_and_filevault`). Turning FileVault off gives up its
  protection of the disk if the Mac is stolen; that choice is yours.

#### After a restart

With FileVault off, expect the VPN service and Remote Login to start with no one logged in. A
desktop login is a separate thing:

- Automatic login logs in one account. If it is not the account Queuekeeper connects as, that
  account has no desktop until someone logs in to it, at the Mac or over Screen Sharing.
- Lanes that take the foreground or need an [unlocked screen](#screen-lock) cannot run there until
  then. Turn on Screen Sharing on the farm Mac so that you can log in from away.
- Signing needs the [keychain unlocked](#keychains-on-another-mac) again.

#### Test it before you leave

Move the sending Mac to another network, such as a phone's hotspot, and check the following. The
Tailscale app's command line, `tailscale` below, is at
`/Applications/Tailscale.app/Contents/MacOS/Tailscale`.

```sh
ssh ALIAS true
tailscale ping VPN_ADDRESS      # "via DERP" or "via peer-relay" means relayed
qk admissions now
qk remote run LANE --host NAME
```

A [relayed connection](https://tailscale.com/docs/reference/connection-types), as when a network
blocks UDP, is slower. Then restart the farm Mac and, without touching it, run `ssh ALIAS true`
again. Connect with Screen Sharing over the VPN, log in to whatever your lanes need, and check the
same commands once more.

#### When you cannot reach it

Lanes run on the sending Mac meanwhile. A run already sent goes on there, and the sending Mac collects its
result when it reaches that Mac again, unless the run uses a [reserved device](#devices-and-another-mac): that one
stops, so run it again. An [install that setup started](#when-the-connection-drops-during-setup) goes on too.

- On the sending Mac, check that the VPN is connected, and `tailscale status` for the farm Mac.
- If the farm Mac shows as offline or its key expired, someone has to look at it: it may be off,
  asleep, waiting to be unlocked, or signed out of the VPN.
- From its own network, `ssh ACCOUNT@NAME.local` reaches it without the VPN.
- To stop offering it work, run `qk farm pause NAME --reason TEXT`. While it is paused and away it is shown
  as [offline](#taking-a-farm-mac-offline), not as a failure.

#### Devices

`network` reach depends on the local network, so expect that a Mac does not reach a device on
another network, VPN or not. A device that stays with the farm Mac is still reached by that Mac, and
a lane that needs it can be sent there, with your reservation, by `qk remote run --device KEY --host
NAME LANE`. A device you carry with you is out of the farm Mac's reach. [Declare](#declared-devices)
it `--absent offline` if being reached by no Mac should not be an error.

### Taking a farm Mac offline

To shut a farm Mac down or take it away, pause it, wait for its work to end, and resume it once it is back.
For a restart, use [`qk farm restart`](#restarting-a-farm-mac) instead.

```sh
qk farm pause NAME --reason "moving it" --wait
# shut the Mac down; later, once it is back:
qk admissions now
qk farm resume NAME
```

**Pause and wait.** `--wait` pauses the Mac, or keeps the pause it has, then returns once nothing is left
running or waiting there. It judges that as `qk farm restart NAME --plan` does, so admitted work counts
whoever sent it, and work run outside admission does not. It names what is left and for how long it has run,
and never stops, withdraws or shortens any of it. `--limit SECONDS` changes the wait from 30 minutes, and
`--json` prints the result as JSON.

| Exit | Meaning |
|---|---|
| 0 | Drained: nothing is left running or waiting there |
| 75 | Not seen to drain by the limit: still busy, or out of reach. It stays paused; run the command again to go on waiting |
| 1 | Waiting longer cannot help: the Mac was resumed or removed during the wait, or all that is left is entries whose processes have ended or that are uncertain. Each is named with its `qk admissions recover` command |
| 2 | Refused, with nothing changed, as for a Mac the farm does not list |

**Waiting work** moves to another Mac that can run it, or ends without running; [Adding and removing
Macs](#adding-and-removing-macs) says which. Work sent there by name can still start during a pause, so do
not send any.

**Device reservations** hold the wait: those in the Mac's own record, and every reservation of a physical
device in this Mac's record if it keeps the farm's, since the device may be in use from there. The session
named has to release it. While the Mac is away, a device that only it reaches is reached by no Mac:
`qk doctor` warns that its reach is not known if it is [declared](#declared-devices) `--absent error`, and a
run that needs it waits. Declare it `--absent offline` first if that is expected. If the Mac keeps the
farm's device record, no physical device can be reserved until it is back.

**While it is away** the Mac is `offline` in `qk admissions now`, which still exits 0, and in
`qk farm list --environments`. The dashboard, which shows a paused Mac only if it has registered VMs, says
`Offline · paused`. `qk farm list`, `qk doctor` and `qk queue placement` do not contact a paused Mac and go
on calling it paused. A Mac is offline when it is paused, nothing answers on its ssh port, and no run this
Mac sent there is still being followed. In every other case a Mac that cannot be read is `unknown` and the
exit status is 1: one that is not paused, one that answers but fails, and one that went away with work this
Mac sent.

If a paused Mac goes away during a [queue gate](#no-verdict-is-not-a-failure), the queue can stop following the run
after three failed reconnects with silent SSH port checks. An `offline` reading afterward does not confirm
that the original run ended.

Queuekeeper cannot see why a paused Mac is away, so a paused Mac that crashes or loses its network also
reads as offline. It takes no work meanwhile, and a run that was lost with it says so itself, but look at
the Mac if you expected it to stay up. A Mac reached through an SSH proxy is never called offline, as its
port cannot be tried.

**When it is back**, log in and unlock its screen if your lanes need that ([After a
restart](#after-a-restart)). `qk admissions now` should read it again, still paused. Then run
`qk farm resume NAME`, `qk doctor --check-only` to compare its tools with this Mac's, and `qk queue status`
and `qk queue doctor` in the projects that use it. Work does not return to it until you resume it.

### Scheduling downtime

**Set downtime once with `here` on the receiving Mac.** That covers the whole farm. During
downtime the Mac reports itself as paused when senders check its capacity. It also checks the
schedule before admitting work, even if the request was already waiting.

From any sender, use the Mac’s farm name with `--remote` to manage that same `here` schedule.
Queuekeeper connects over SSH and runs the receiving Mac’s copy of Queuekeeper. The Mac must
be reachable. For example, run these on a sender that knows the Mac as `studio`.

```sh
qk farm downtime studio add class --remote --days fri --start 09:00 --end 17:00 --zone America/New_York
qk farm downtime studio list --remote
qk farm downtime studio remove class --remote
```

If you plan to shut the Mac down or take it off the network, you can also set a rule on a sender
using the receiving Mac’s farm name without `--remote`. That sender skips the Mac before trying to contact it for
work. You can also start the sender’s rule earlier to give its jobs time to finish. Each sender
keeps its own rules.

```sh
qk farm downtime here add office --days mon,tue,wed,thu,fri --start 09:00 --end 17:00 --zone America/New_York
qk farm downtime here add trip --start 2027-01-05T00:00 --end 2027-01-12T00:00 --zone Europe/London
qk farm downtime here list
qk farm downtime here remove office
```

For a recorded physical device use its key on the Mac that keeps the device record.
Its schedule follows its device identifier.

```sh
qk devices downtime iPad add class --days fri --start 00:00 --end 00:00 --zone America/New_York
qk devices downtime iPad add meeting --start 2027-01-06T10:00 --end 2027-01-06T11:00 --zone UTC
qk devices downtime iPad list
qk devices downtime iPad remove class
```

Give each rule a name and optionally a `--reason`. Times follow the named zone’s clock. Weekly
rules start on the listed days and end the next day when the end is earlier or equal.
The first minute counts and the ending minute is free unless another rule covers it.
Queuekeeper checks the time when choosing work or making a reservation. Running jobs finish
and existing reservations keep their terms. For a firm deadline start downtime early enough
for work to finish and check `qk admissions now` and `qk devices status`. A manual pause
still needs a manual resume. A schedule ends automatically even if the Mac slept through it.

### Restarting a farm Mac

To shut a Mac down for longer than a restart, see [Taking a farm Mac offline](#taking-a-farm-mac-offline).

Run these commands as the operator from the sending Mac. First review the read-only receiver
preflight. It reports the current boot, console account, FileVault and automatic-login settings,
and whether the receiver can drain.

```sh
qk farm restart NAME --plan
qk farm restart NAME --apply --reason "maintenance"
qk farm restart NAME --verify
```

Use the same Queuekeeper revision with these commands on both Macs. The receiver is the clean
shared Queuekeeper checkout at `~/Development/queuekeeper` (or the configured absolute
`QUEUEKEEPER_CHECKOUTS_DIR`); check its revision before the first request. The SSH host key must
already be trusted and the registered hardware UUID must match on every call. The sender itself
cannot be the target. Do not run unrelated work or older pinned toolkits directly on the receiver
during this maintenance window.

The apply pauses new farm offers and waits up to 30 minutes for existing work and reservations
to drain. Pool simulators and emulators reserved on the sending Mac do not hold it back; physical
devices do. Use `--wait SECONDS` to change the wait. It takes the receiving host's actual slot,
model, admission, environment and device locks before recording a maintenance window. The
attended window lasts three minutes. Wait until the command prints that the receiver is drained
and fenced; then at its console choose Restart from the Apple menu, without forcing apps to quit.
If an app refuses, dismiss the restart prompt. Once the Mac returns, log into the SSH account
shown in the preflight, even if the Mac automatically logs into another account. Unlock its
screen. The verification checks the boot change, console login, foreground, SSH login keychain
and startup load. For a re-login instead of a reboot, supply `--logout` when starting the
operation and log into the original account again.

The owner can explicitly authorize a graceful macOS System Events request by adding
`--automatic` to `--apply`. No password, sudo, FileVault unlock or system setting is changed.
Automatic reboot requires FileVault to be reported off and the intended account on the console.
If macOS refuses the request, would require an approval, or the connection disappears, the
operation and pause remain recorded. After confirming any pending restart prompt was dismissed
and the Mac did not restart, reopen an attended window with
`qk farm restart NAME --apply --retry-attended`. A repeated ordinary apply does not issue
the restart a second time. A completed boot is verified with `--verify`. A blocked or interrupted
verification can be retried. Verification uses the receiving Mac's existing owner-configured
`qk keychain keep-unlocked` mechanism, when present, for that SSH session before observing the
login keychain. It changes no keychain settings. Without a configured unlock, the actual SSH
session still has to report its login keychain unlocked. Checking a particular signing identity
is a separate `qk keychain check --identity ID`.

If abandoning an operation, the owner first confirms that no macOS restart/logout prompt or
request is outstanding, then uses `qk farm restart NAME --cancel`. Cancellation retains the
pause. The original pause of an already-paused Mac also survives successful verification.
Only an unchanged pause created by this operation is resumed. Inspect `qk queue status` and
`qk queue doctor` afterwards; use `qk queue resume` if a queue merely needs its worker started,
and follow the queue's own recovery guidance for any independent hold.

#### Restarting to recover an interrupted VM setup

First review `qk farm vm setup PROFILE --host NAME --recover-setup --plan`: applying it
stops what the interrupted setup left running and releases the Mac without a restart. Use the restart below only
if that says that a process could not be stopped. If it requires a changed boot even though its supervised
admission has been recovered, the outstanding baseline journal can reserve every slot and
the model lock. An ordinary restart cannot acquire admission in that situation. Review the
specific recovery restart instead.

```sh
qk farm restart NAME --recover-setup PROFILE --plan
qk farm restart NAME --recover-setup PROFILE --apply
```

The receiving Mac must prove the original admission's supervised recovery census, a single
matching baseline setup, no active environment leases or attempts, and the actual stopped
managed candidate and offline staging identity. Every other admission and device reservation
must be drained, and the actual slot locks must be available. The durable setup charge, candidate
and staging remain intact. Re-login cannot fence this state. After the new boot and login,
while the Mac is still paused, review and apply the normal baseline recovery:

```sh
qk farm vm setup PROFILE --host NAME --recover-setup --plan
qk farm vm setup PROFILE --host NAME --recover-setup --apply PLAN_ID
qk farm restart NAME --verify
```

Use the exact plan ID printed by the receiving host. If SSH is unavailable, the owner can run
the same VM recovery command on the receiving Mac with `--host here` after logging into the
correct account. Verification refuses to resume while the setup charge remains. If a prior
pause was recorded, its owner decides when to resume it.

APFS may assign a different device number after reboot. New restart proofs bind these
objects to their persistent APFS volume UUID and inode, so ordinary recovery can confirm
the stopped candidate and staging after the device number changes. An earlier guarded
restart may have recorded only device numbers. When that legacy proof matches the
interrupted setup but cannot establish volume continuity, the owner can review a
non-destructive quarantine plan:

```sh
qk farm vm setup PROFILE --host NAME --recover-setup --quarantine-interrupted --plan
qk farm vm setup PROFILE --host NAME --recover-setup --quarantine-interrupted --apply PLAN_ID
qk farm restart NAME --verify
```

This requires the original guarded restart proof, default storage on the current internal
Data volume, matching stopped candidate and staging inodes and their private provenance,
and no unaccounted environment work. It preserves the candidate, origin and staging as
they are, records their quarantine, and releases the setup reservation. The preserved
candidate cannot be qualified, registered for execution, used as an imported template
or automatically removed. Prepare a separately approved new candidate before proceeding
with qualification. Keep the old artifacts for operator review. Once nobody needs them, delete them with
`--delete-candidate`, as [after a failed setup](#preparing-and-qualifying-a-tart-baseline).

#### Confirming a VM after a restart

Managed candidates, qualified baselines and attempt clones are recorded with the UUID of their
APFS volume, so a new device number alone does not change them. A managed candidate prepared
before Queuekeeper kept that UUID is refused once a restart changes the number, and its plan
names this command:

```sh
qk farm vm setup PROFILE --host NAME --confirm-identity CANDIDATE --plan
qk farm vm setup PROFILE --host NAME --confirm-identity CANDIDATE --apply PLAN_ID
```

The plan reads the whole VM. It offers the change only for a stopped, unreserved candidate whose
directory and files reproduce the fingerprint kept when it was last prepared. Applying it adds
the volume to the candidate's private record. It does not start the VM, change its files or
qualify it. A candidate that differs, or that is quarantined, stays refused. You can also run it
before a restart. It does not cover an imported template qualified earlier: after its device
number changes, prepare and qualify a new one.

### Registering environments

**Registrations are optional.** They describe where a [clean VM](#requiring-a-clean-vm)
could be provided. A registration stays `pending` until verified by a compatible provider.
A lane without a compatible executor exits 78. Native work needs no registration
or tool installation.

Run the following as the operator, outside a lane or admission. Use `here` for this Mac or
the name of a Mac in `qk farm list` for a remote registration.

```sh
qk farm vm add books-ui-v1 --host worker --tart-template books-base --gui
qk farm vm add cli-v1 --host here --tart-template cli-base --capacity 2
qk farm list --environments
qk farm vm list --json
```

Register the same profile on a second Mac to make both hosts known. Each host keeps its
own template name and capacity. A rename of the Mac leaves its registration in
place. The profile follows the same naming rules as a lane's `isolation.profile`. Use local
names for the template, never paths or credentials. Registration never installs Tart.

- The contract describes the starting conditions that a profile promises on every host.
  `--contract-version` and `--runner-protocol` default to 1. `--os macos-15.4` and
  `--toolchain xcode-16.3` specify version identifiers. If omitted, these stay unknown
  until verification. `--network` takes only `none`, the default, since
  [isolated lanes have no network](#isolated-lanes-have-no-network). `--gui` offers a guest desktop.
- `--capacity` limits simultaneous reservations on this Mac and defaults to 1. A profile
  adds no admission slots. Set the [resource budget](#resource-budgets-for-isolated-lanes) on its parent.
  Ownership defaults to `imported`. Use `--ownership managed`
  only for a source managed by Queuekeeper. The provider must confirm ownership.
- The receiving Mac keeps `environments.json` beside its `mac-settings.json` under
  `~/Library/Application Support/queuekeeper/`. A registration binds its hardware UUID,
  provider and profile. Adding the same binding twice is refused.

`qk farm list --environments --json` reads this Mac and every listed Mac, including paused
ones. Its versioned `hosts` list shows registrations under each parent. It omits template
names, local baseline identities and reservation tokens. A host that cannot answer
has an error, except that a paused Mac that is away has `offline` instead ([Taking a farm Mac
offline](#taking-a-farm-mac-offline)). Missing answers and conflicting contracts appear in
`problems` and give exit 2. Plain `qk farm list --json` still reads only the sender's farm file.

Pause, verify, resume or remove a registration by its profile and Mac.

```sh
qk farm vm pause books-ui-v1 --host worker
qk farm vm verify books-ui-v1 --host worker
qk farm vm resume books-ui-v1 --host worker
qk farm vm remove books-ui-v1 --host worker
```

Pausing lets current work drain and blocks new reservations. Pausing the parent Mac
blocks new offers to all its profiles from this sender. Resuming a profile leaves a
parent pause in effect. Verification needs an available provider and a free profile.
An imported VM template must exist and be stopped. Only a disposable copy may be
tested. Listing never performs verification. Removing a registration is refused while
work is active or ownership of a reservation is uncertain. Removal leaves
templates, managed bases and tools in place.

The parent also keeps an attempt journal in `environments.json`. The journal binds the
attempt to its dispatch, original registration revision, supervisor and disposable resource.
It retains the resource's charge against the parent until verified disposal, including when
a connection drops or the supervisor dies. An abandoned attempt cannot publish a passing
result. If the provider cannot prove ownership, collect evidence or establish disposal, the
attempt remains quarantined. An isolated run that finds its Macs busy retires an attempt whose
supervisor is proved gone, such as that of a killed run, on this Mac or another, says so, and
then takes the Mac. It tries each once and leaves the base VM alone. `qk doctor` reports
unresolved attempts, and
`qk doctor --isolation --host HOST --profile PROFILE --repair` recovers one that no run waits for
or whose automatic recovery failed. Keep the registry and its `environment-attempts` indicator
intact. On a host that has journaled attempts, an unreadable registry holds its admission
slots until the journal is readable again.

### Diagnosing environments

`qk doctor --check-only` uses the same placement rules as an isolated lane. Its JSON includes
an `isolation` list when a project requests isolation. Each lane names the eligible physical
Macs, refusals, the registration revision, disk margin, recent probe observation and any
unresolved attempt. An unavailable required lane fails doctor, a redundant broken registration
is a warning, and a profile only used by an unselected lane is informational. A busy host or
unreachable Mac is a scheduling condition or an unknown reading. Native lanes do not need a
provider or registration. The ordinary doctor performs its usual unrelated fixes, but isolation
inspection makes no changes. A registration that matched placement may still need its executor.

To inspect a registration directly, or explicitly request a probe or repair, use:

```sh
qk doctor --isolation --host worker --profile books-ui-v1 --check-only
qk doctor --isolation --host worker --profile books-ui-v1 --probe
qk doctor --isolation --host worker --profile books-ui-v1 --repair
```

Add `--json` for machine-readable output. Explicit probes use the physical Mac's
admission and attempt journal. A probe retires a disposable clone. A provider must verify the runner, OS, toolchain, user,
network and privacy requirements, and desktop and capture capabilities when required. A probe
observation expires after 24 hours or when the registration changes generation. A synthetic
probe is never a passing lane result.

With `--attempt ID`, repair retires that one attempt and skips the check of the base VM, which
reads the whole disk image. Without it, repair handles every abandoned attempt of the profile.

Repair rechecks the registered generation, supervisor and exact resource ownership on the
parent Mac. It can retire a proven abandoned resource or release an unused reservation. An
active or ambiguous lease is left charged, and an imported template is left intact.
A managed baseline can be replaced only through a provider with an operator-authorized pinned
recipe; the old baseline is retained and a staged replacement needs verification before
activation. An interrupted replacement keeps its registration fenced until recovery. Neither
command installs tools, obtains approvals, or makes a failed attempt pass. Until the applicable
provider implements these operations, doctor refuses active probes and provider repairs and
points to explicit provider setup. `qk queue doctor` gives the same recovery command for
unresolved attempts on required profiles.

### Setting up Tart on a VM host

Only a Mac whose operator wants to host Tart needs this setup. Run it outside a project
lane or admission. The `--host` selects the physical Mac, and the path and checks below
refer to that Mac's Queuekeeper login, including when it is a secondary Mac. The profile
names the intended VM profile. This command prepares only the Tart tool; a VM baseline
is a separate setup step when neither `--from-template` nor `--from-ipsw` is given.

```sh
qk farm vm setup books-ui-v1 --host worker --plan
```

Queuekeeper looks for a compatible existing Tart first. It searches the login's
`Applications`, `.local/bin` and `bin` folders, `/Applications`, and the standard
Homebrew installation folders under `/opt/homebrew` and `/usr/local`. A manual install
is supported, including the [upstream release archive](https://tart.run/quick-start/).
Keep `tart.app` intact and use its `Contents/MacOS/tart` executable. The Mac must have
Apple Silicon, virtualization support and macOS 13 or later. Discovery reads the CLI's
version and help, and reports the executable path, SHA-256, origin, commands and run
options. It does not start or enumerate guests.

To point Queuekeeper at a different existing installation, create `tart-settings.json`
beside `mac-settings.json` on the receiving Mac, normally in
`~/Library/Application Support/queuekeeper/`, for example:

```json
{"executable": "/Applications/tart.app/Contents/MacOS/tart", "allowInstall": false}
```

Use an absolute executable path. The configured path takes precedence and is the only
copy considered when it is set. `allowInstall: false` permanently declines Queuekeeper
archive installation until the operator changes the setting. `enabled: false` disables
Tart setup and discovery. No project configuration can set these policies. If discovery
reports a missing or incompatible copy, install or update one yourself and run the plan
again. Queuekeeper never replaces, updates or removes an external Tart installation.

For an optional Queuekeeper-owned installation, explicitly request the direct archive:

```sh
qk farm vm setup books-ui-v1 --host worker --install-tart --plan
qk farm vm setup books-ui-v1 --host worker --install-tart --apply PLAN_ID
```

Copy `planId` from the first command's JSON into the second command. Review the action,
release, expected SHA-256, signing team and destination first. Both calls need the same
options. With a healthy existing copy the action is `use-existing` and no download is
made, even with `--install-tart`. Otherwise the only supported automatic release is
Tart 2.43.0. Queuekeeper verifies the archive against the independently published digest,
extracts ordinary files into a private staging directory, checks the whole bundle's
Developer ID signature and Gatekeeper assessment, and validates the embedded CLI. It
requires no Homebrew or other package manager. A changed plan or failed verification
refuses activation, leaving any prior working copy selected. Repeat the plan after an
interruption; the host serializes installations. A manual, disabled or unavailable plan
is a diagnostic; applying it exits 2. A plan itself performs no download.

Setup changes no network or security settings. A VM has
[no network](#isolated-lanes-have-no-network), so it needs no packet filter such as Softnet.

Queuekeeper-owned software stays under `~/Library/Application Support/queuekeeper/tart/`
on the selected Mac. The `versions` directory contains its complete versioned bundles,
and `active.json` selects one generation. For removal, first stop all Tart setup and
VM work using that installation, including work on any profile sharing the Mac. Then
remove `active.json` and the Queuekeeper-owned generation directories under `versions`
on that Mac. Leave the setup lock file and operator settings in place, and do not remove
external copies or Tart's VM storage. Registration discovery, doctor and ordinary work
never install Tart. Installing the tool creates no guest or environment registration.

### Preparing and qualifying a Tart baseline

Guest setup is an operator action on the physical Mac that will host the guest. Install
or discover Tart separately. Guest qualification needs a compatible Tart with `exec`
and the advertised network and device-isolation switches, plus its guest agent in the
prepared template. It does not require macOS 27. On another Mac use a Queuekeeper
checkout that supports guest setup, or run the commands on that Mac with `--host here`.

Set the host's [environment resource budget](#resource-budgets-for-isolated-lanes)
first. Choose a VM count consistent with the Mac's resources and applicable macOS
licensing. The operator also approves a recipe in `tart-baselines/PROFILE.json`
beside `mac-settings.json` on that Mac. It contains no credentials. For example,
an operator using a prepared standalone VM with macOS 15.4 and Xcode 16.3 could use:

```json
{
  "contract": {"version": 1, "os": "macos-15.4", "toolchain": "xcode-16.3",
               "runnerProtocol": 1, "network": "none", "gui": false},
  "capacity": 1,
  "osBuild": "24E248",
  "xcodeBuild": "16E140",
  "xcodePath": "/Applications/Xcode.app",
  "runnerPath": "/usr/local/bin/qk-guest",
  "runnerSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "runnerVersion": "1.0",
  "accountState": "pre-consent",
  "guiGrants": [],
  "template": "cli-base",
  "ipsw": null
}
```

Replace the example builds, runner path and digest with those of the actual approved
guest tools. The runner must implement `baseline-probe`, a read-only command which
measures the guest's starting conditions. The response must be JSON with the pinned
`runnerVersion` and `runnerProtocol`, `accountState`, `guiGrants`, `gui`, and `network`,
along with `hostShares`, `personalAccounts`, and `reusableSigningKeys` all false, and
`testIdentity` true. It must check those conditions in the guest before responding.
The setup provider independently reads the OS version and build, the Xcode build and
the runner executable's digest before invoking that command. An absent or incompatible
runner leaves the registration pending. The runner contract also binds the absolute
developer tool and executable paths. The manual qualification path expects these guest tools to be installed. The packaged CLI runner has a separate staging path below.

Use a test-only login and leave Apple accounts signed out. A `pre-consent` recipe
requires an empty `guiGrants` list. A `signed-out` recipe with `gui: true` can specify
the approved `accessibility`, `screen-capture` and `automation` grants. Enter approvals
as needed inside the guest, and have the guest runner verify the grants for the actual
driver and identity. Signing in automatically does not grant privacy approvals.

For a prepared template, register it with the matching contract, then review and
apply qualification:

```sh
qk farm vm add cli-v1 --host worker --tart-template cli-base --os macos-15.4 --toolchain xcode-16.3
qk farm vm setup cli-v1 --host worker --from-template cli-base --plan
qk farm vm setup cli-v1 --host worker --from-template cli-base --apply PLAN_ID
```

The first command records a pending registration. The setup plan identifies the exact
source, host, recipe, Tart executable and required resources. It reads the stopped VM's
standalone disk, configuration and NVRAM to fingerprint its generation. A suspended,
linked, running or changed base is refused. The apply step takes exclusive host
admission for the qualification, clones the source to a generated name, boots only the
clone, checks the guest and verifies the clone has been removed before advertising a
ready registration. No host directories are shared. The guest's network
is disconnected, and a recipe whose network is not `none` stays `pending`. Guest audio, USB
accessories and clipboard sharing are disabled. The source is inspected again after
disposal. A second identical setup reports `ready` without another boot. Keep a
qualified base stopped and reserve its name for cloning. A job must verify the same
baseline identity before making its own disposable copy.

To create a new baseline from an Apple restore image, use a recipe with the approved OS
and build and `template: null`, and then run:

```sh
qk farm vm setup cli-v1 --host worker --from-ipsw latest --plan
qk farm vm setup cli-v1 --host worker --from-ipsw latest --apply PLAN_ID
```

Apple's Virtualization framework resolves `latest` to the supported URL and build in
the plan through a temporary, signed metadata reader. The receiving Mac needs working
Swift developer tools for this check. Applying a changed URL, version, build or recipe requires another review.
The approved local IPSW avoids selecting or downloading a different restore
image. Tart 2.43.0 uses its default shared network during IPSW restore according
to its [restore implementation](https://github.com/openai/tart/issues/1499).
Guest restore traffic has not been measured. The
disconnected link applies to the subsequent supervised first boot, runner staging,
qualification and workload clones. Do not treat IPSW restore as network-isolated.
For an operator-supplied local IPSW set `ipsw` in the recipe to an object with an
absolute `path` and independently checked `sha256`, and use `--from-ipsw approved`
in both commands. Queuekeeper checks compatibility and pins the digest, copies the
approved image into private staging and verifies that copy before Tart uses it.

Creation leaves a new QK-owned stopped candidate and reports `attended` with its
template name. A new profile is registered as pending. The plan detects whether the host and guest are both macOS 27 or newer
and the discovered Tart actually offers first-boot provisioning. Tart's password
option travels through arguments, so setup always leaves password entry to the
operator in the guest. Complete Setup Assistant, install the approved guest agent,
runner and pinned developer tools there, configure only the approved test identity
and permissions, and shut it down. Edit the recipe's `template` to the generated name,
then repeat the `--from-template` plan and apply steps. An imported original is never
booted or deleted by Queuekeeper. A QK-owned candidate's restore provenance is recorded
alongside the recipe under `tart-baselines/`.

Replacement waits for current leases to drain. A failed probe leaves the prior
generation registered and its files intact. Approve a different stopped template
name to replace it, and qualify that candidate first. If a create or cleanup is
interrupted and the host cannot establish the generated resource's absence, the
`baselineSetups` journal in `environments.json` retains its admission charge. The next
plan reports recovery is required. Keep the journal and `baseline-setups` indicator
intact. The operator can review a recovery plan and apply it, without restarting the Mac. The
setup's own process has to be gone. The plan's `stop` lists what it left running: the macOS service that
runs the VM, Tart or the first boot's window. Applying the plan ends exactly those processes, then checks
that nothing uses the VM. If any other program uses it, the plan names it and stops nothing. Restart the
Mac only if the recovery says that a process could not be stopped. The recorded resource must be provably
absent or still have its exact identity:

```sh
qk farm vm setup cli-v1 --host worker --recover-setup --plan
qk farm vm setup cli-v1 --host worker --recover-setup --apply PLAN_ID
```

Recovery uses the original setup's charge, removes only a confirmed stopped probe,
and preserves a stopped managed candidate with verified restore provenance. An
unfenced supervisor, missing concrete identity, changed or renamed resource needs
operator inspection. Never remove a template based on its name alone.

A VM whose setup failed is kept, and may be impossible to qualify. To start over, delete it, then restore
a new one:

```sh
qk farm vm setup cli-v1 --host worker --delete-candidate qk-base-NAME --plan
qk farm vm setup cli-v1 --host worker --delete-candidate qk-base-NAME --apply PLAN_ID
```

The plan lists the VM, its size, its staging folder, and its private record and password files. Applying it
deletes them, which cannot be undone. It refuses a VM that Queuekeeper did not make for this profile, that is
running or open in any program, or that a profile runs tests from. For a VM that was quarantined as evidence of an
interrupted setup, the plan says so, so note anything you still need from it first. Tart itself and other VMs stay. If the profile's recipe names the VM, set its `template` to null before restoring another.

Once a baseline is qualified, a lane that asks for its profile
[runs in a disposable copy](#running-a-command-line-lane-in-a-disposable-vm). Until then, such a lane
exits 78.

#### Preparing the packaged command-line runner

Queuekeeper includes the standalone `qk-cli-8` executable's Swift source. Existing pinned `qk-cli-3`, `qk-cli-4`, `qk-cli-5`, `qk-cli-6` and `qk-cli-7` CLI baselines remain supported. It can
be built on the receiving Apple Silicon Mac using Xcode and installed through the
private Tart guest-agent channel. The command-line path requires no GUI
login service. The executable and preparation path
have synthetic verification. The currently supported native APIs establish scoped
facts, while guest-wide account, signing-key, privacy and console observations
remain unavailable. Strict verification therefore refuses qualification with the
packaged runner. The optional `fresh-provisioning` mode instead requires a locally
restored approved image, a supervised offline preparation history and scoped
observations on each fresh clone. Earlier `qk-cli-1` and `qk-cli-2` artifacts are
retired. Rebuild and approve the current artifact before preparing a candidate.

On the receiving Mac, from the Queuekeeper checkout, prepare a private artifact and
recipe for an empty profile. Substitute the actual approved macOS and Xcode builds.
The following example uses the stopped `cli-base` template from the earlier example.

```sh
umask 077
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -p "$settings/tart-baselines"
python3 scripts/qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_runner.py \
  "$settings/tart-baselines/qk-cli-8" --os macos-15.4 --os-build 24E248 \
  --toolchain xcode-16.3 --xcode-build 16E140 --template cli-base \
  > "$settings/tart-baselines/cli-v1.json"
```

The builder checks the native executable and its system library dependencies and
prints a recipe with its SHA-256, version and guest path. The artifact is kept next
to the private recipe on this Mac. Do not use an artifact or recipe supplied by a
project. Use the same command with `--existing` to print the recipe for an existing
artifact without rebuilding it. Use a separate private output file when reviewing
a replacement recipe. Keep the approved recipe accessible only to the operator.

Review and apply the managed copy plan on the selected parent. Substitute `here`
for `worker` when using the receiving Mac directly.

```sh
qk farm vm setup cli-v1 --host worker --prepare-template cli-base --plan
qk farm vm setup cli-v1 --host worker --prepare-template cli-base --apply PLAN_ID
```

For strict mode, the restore path can use `--from-ipsw latest` or
`--from-ipsw approved`. An imported original is never booted. The shipped
runner's fresh-provisioning mode requires the approved local IPSW restore path.
From an empty profile, build a private recipe using the actual approved IPSW
path, independently verified SHA-256 and OS/Xcode builds. If the executable
already exists, add `--existing` to generate the recipe without rebuilding it.

```sh
python3 scripts/qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_runner.py \
  "$settings/tart-baselines/qk-cli-8" --os macos-15.4 --os-build 24E248 \
  --toolchain xcode-16.3 --xcode-build 16E140 --mode fresh-provisioning \
  --ipsw /private/operator/approved.ipsw --ipsw-sha256 APPROVED_SHA256 \
  > "$settings/tart-baselines/cli-v1.json"
qk farm vm setup cli-v1 --host here --from-ipsw approved --plan
qk farm vm setup cli-v1 --host here --from-ipsw approved --apply PLAN_ID
```

Update only the private recipe's `template` to the reported stopped managed
candidate. Fresh-provisioning refuses imported template preparation and an
unreviewed or changed restore image. The CLI recipe explicitly records account and
GUI grant state as unknown. The operator must supervise each preparation boot
through Queuekeeper and use reviewed synthetic local accounts and materials.

##### Provisioning a macOS 27 command-line guest at first boot

An operator can opt a **new** disconnected fresh-provisioning CLI profile into
native first boot by adding `--first-boot provisioned` to the packaged runner
recipe command above. Use a new profile and a new approved IPSW restore, with
`--mode fresh-provisioning`. Keep existing templates and recipes as they are.
The project selects that profile in its lane and can set the existing `vmPolicy`
remote placement and maximum concurrent VM count independently. Only the
operator's host-local recipe can approve first-boot provisioning.

This option requires Apple Silicon, host and guest macOS 27 or newer, working
macOS 27 Swift developer tools, and the reviewed standalone Tart 2.43.0 layout.
Queuekeeper compiles and ad-hoc signs a fixed native reader and boot helper with
Apple's Virtualization entitlement. It uses the restored candidate's hardware
model, machine identifier, NVRAM and raw disk and holds Tart's own configuration
lock for the whole guest lifetime. It shares the reviewed bootstrap
materials read-only and one empty, private status folder that the guest can write,
with a disconnected link, no clipboard, no audio and no USB passthrough.
Queuekeeper reads only which of a few fixed file names appear in the status folder,
never what they contain, and removes it after the boot. The native first-boot API can provision the initial local
administrator only on the first boot after restore. New native setups automatically
log into that initial administrator account. The standard test login stays attended,
and SSH stays disabled. An attempted, changed or
previously booted candidate cannot be reused for automatic first boot.

The [macOS guest provisioning options](https://developer.apple.com/documentation/virtualization/vzmacguestprovisioningoptions)
provide the initial account and login preferences. They do not provide an
installer or launch-command hook. A guest-side login item or launch agent
requires prior installation and registration in the guest
([Service Management](https://developer.apple.com/documentation/servicemanagement/smappservice/register%28%29)),
so it does not bootstrap itself from a pristine restore. A Virtualization view
forwards input to the guest, but the framework does not expose the guest's
logged-in account or focused Finder item to that view. So the window opens the
reviewed Finder launcher with keystrokes typed blind into the guest, and repeats
them until the launcher answers through the status folder. The launcher and the
installer make their own identity checks however they were opened. macOS permission
prompts remain yours to answer. Keep SSH disabled and the guest disconnected for
this workflow.

Review the normal `--prepare-bootstrap CANDIDATE --plan` on the receiving Mac's
console using `--host here`, then apply its exact plan ID. The plan identifies
the native helper source, generated CLI installer and Finder launcher by SHA-256
alongside the three independently approved offline artifacts. Applying the reviewed plan starts the disconnected guest immediately. A
single row above the guest displays the `qk-admin` username and setup actions.
Click **Reveal Password** to view the setup credential when needed, and
**Hide Password** when done. It hides automatically after 15 seconds or when
the window loses focus, and can be revealed again until the guest shuts down.
The reveal stays open while you click into the guest to enter it manually.
New native setups use the disposable setup password `queuekeeper`. It is
valid only during attended setup. About a minute after the guest starts, the window
opens the reviewed launcher by itself, and the launcher gives `sudo` the setup password.
Leave the window in front and do not type in the guest meanwhile: the keystrokes stop
while another window has the focus. If the Mac says that it could not open the installer, open
**Install Queuekeeper CLI.command** from **My Shared Files → bootstrap** yourself.

The setup holds the whole Mac, so it waits at most 15 minutes for a person at each of these
points. The window shows what is needed, and the Mac says it aloud every three minutes:

- the guest's window is not in front, so the installer cannot be opened;
- the installer did not open after the window's last attempt;
- the opened launcher does not start the installer, as when `sudo` asks for a password;
- macOS asks for permission in the guest;
- the reopened installer asks whether to continue;
- the installer asks for the password of a `qk-test` account that you created;
- the installer stopped with a problem and nobody reopened it.

After that the guest shuts down, the Mac takes other work again, and the command's error says that
nobody answered and what was needed. That candidate is not used again; restore a new one. The whole
first boot also ends after 115 minutes.

The installer turns automatic login off inside the
guest and verifies the system status before proceeding. If it cannot verify Off,
use guest System Settings → Users & Groups → Automatically log in as → Off and
reopen the launcher. The installer also checks Off immediately before and after
password rotation. Vendor licensing and system permission prompts remain attended.
The installer replaces the setup password with a strong
unique random administrator password after all other installation steps,
verifies the new credential and rejection of the old one, then discards it.
A [desktop guest](#prepare-the-protected-desktop-service) instead keeps its administrator
password for you and signs in its own test account.
The guest must shut down normally. Queuekeeper requires protected rotation
evidence for the exact reviewed installer, restored generation and local account before staging,
qualifying or running a workload. The new automatic-login generation also requires
its protected disablement receipt and a fresh affirmative system status at each
of those boundaries. Existing manual-login generations retain their original
reviewed evidence requirements. If rotation starts but fails or is
interrupted, restore a new candidate. Earlier completed native setups retain
their reviewed random-password provenance. New strict-import qualification
reserves the native `qk-admin` account name for its managed fresh-provisioning
profile; an imported copy with that account cannot substitute for reviewed
native setup. Existing registered strict baselines keep their existing receipts.

The same toolbar offers **Type Password**, **Type Installer Command** and
**Paste** (the latter two are in **More** on a narrow window).
Select the intended guest password field or Terminal prompt first. Use the U.S.
or ABC keyboard layout in both the host and guest, with Caps Lock off and all
modifiers released. Queuekeeper checks the host layout, the focused guest view,
and the running VM during delivery. Virtualization does not identify the
currently selected field inside the guest or confirm its received text. These toolbar
actions send only printable ASCII keystrokes to this guest view, never Return.
For Type Password, wait for the completion status before pressing Return yourself.
Terminal password prompts normally show no typed characters. Return and keypad Enter
are suppressed while password keystrokes are being sent. If typing is interrupted or
refused, clear the field and select it again before reusing an action. The Xcode
extraction reports elapsed time periodically and its final exit status in guest Terminal.
**Paste** reads one explicitly requested plain-text host clipboard
snippet of at most 256 printable US keyboard characters, rejecting line breaks,
controls and other unsupported characters. It does not enable clipboard sharing.
**⌘V host text** is enabled by default for this attended window; turn it off using
the toolbar checkbox or the checked item in **More**.
Command-V then requests the same one-way typing operation from the focused
running guest after you release Command promptly. With the option off, Command-V retains
the guest's ordinary key handling and the explicit toolbar paste remains available.
The choice lasts for this attended setup window. Guest focus, modifier release
and character validation are required for every request. Clipboard sharing
remains disabled throughout setup and workload execution.

An operator can also approve an optional setup-only **Copy** companion. Ordinary
CLI provisioning needs no companion. On the receiving Mac, build the companion
from the current trusted toolkit under admission, in a private approved artifact
directory:

```sh
qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_guest_copy.py /private/approved/qk-guest-copy
```

Add the resulting JSON object as the value of `copy-companion` in the existing
private bootstrap manifest. It pins the executable and its reviewed source digest.
Review a fresh bootstrap plan; it includes the companion, source provenance and
**Enable Queuekeeper Copy.command** launcher. No separate guest installation, root
privilege or persistent service is required. The regular installer works without
this artifact and without using Copy.

During attended setup, open **My Shared Files → bootstrap → Enable Queuekeeper
Copy.command** in guest Finder as `qk-admin`, leaving that guest window open.
Select text in the guest, click **Copy** in Queuekeeper's host toolbar, then follow
the status prompt to press **⌘C in the guest**. Only a subsequent fresh single-item
plain-text clipboard change can be returned, within a short bounded request over
the original VM's isolated socket. The host checks guest focus and identity before
accepting up to 4096 UTF-8 bytes, rejects the current setup credential on both sides of the socket and does
not read the host clipboard. A different or stale change, unsupported payload,
connection failure or lost focus refuses the request. Copy can be repeated using
a new explicit gesture. The companion has no clipboard access until armed and
cannot prove which guest application supplied the fresh text. It exits with guest
shutdown and is never installed in a test clone. Actual guest transport requires
live qualification; if unavailable, continue with the ordinary offline installer.

Queuekeeper does not place this setup password in command arguments, environment,
logs, receipts, history, files or the clipboard. Automatic login and Remote
Login are disabled. Any Apple prompt still requiring approval belongs to the
operator. Do not sign into a personal account or connect the guest to a network.

At the **guest** administrator desktop, in Finder open **My Shared Files**,
then **bootstrap**, and double-click **Install Queuekeeper CLI.command**.
The read-only launcher verifies the guest administrator identity and reviewed
installer hash before Terminal invokes guest `sudo`. Enter the temporary guest
password. The plan is refused until you have
[accepted the Xcode license](#accepting-the-xcode-license-once). If Finder or macOS refuses to
open the launcher, use the normal guest Terminal procedure or the toolbar's
**Type Installer Command** action. In guest Terminal, the command is:

```sh
sudo /bin/bash "/Volumes/My Shared Files/bootstrap/install-cli.sh"
```

The pinned installer checks the dedicated virtual guest identity and all
artifact hashes, installs the vendor-signed Python package and expands the
Apple-signed Xcode archive, then applies the license you accepted for that exact
archive.
It runs Xcode first launch, creates the separate standard `qk-test` account
using the documented interactive password prompt with a generated secret,
installs the reviewed RPC-only guest agent and daemon, and shuts down the guest
on success. If macOS requests guest
administration approval, review it personally. The guest shuts down after 15 minutes
without that answer. The installer reports a prompt, timeout, authentication
or command failure without relaying the password dialogue.

New reviewed installers create private root-owned continuity checkpoints in the
same disposable guest. If licensing or first launch was interrupted, double-click
**Install Queuekeeper CLI.command** again. The installer verifies the completed
Python installation and Xcode's Apple code signature, then offers to retry
licensing and first launch without repeating the archive extraction.
After first launch is independently confirmed, the next checkpoint records a
completed toolchain. Reopening the launcher validates the applicable checkpoint
before offering recovery. Select `1` and Return to continue, or `2` and Return
to cancel. Completed licensing, extraction and Python installation are skipped
after that checkpoint.

If creating the standard account was interrupted, reopen the launcher. The installer
continues without a question: it creates the account if it is absent, or, if macOS had
only partly created it, checks that it is the expected local standard account and sets its
generated password. It does this only for an account that it recorded starting itself.

Otherwise, if no standard account exists, choose whether to retry secure creation or cancel
and create a separate **Standard** `qk-test` in guest **Users & Groups** with a
known test-only password. If a `qk-test` exists that the installer did not start, review that
Standard account there and reset its guest-only password if necessary. Reopen the
same launcher and choose to continue with the standard account; the installer
checks its local UID, groups, identity and home and authenticates as that standard
account before installing the RPC agent. A missing home is created only for the
positively identified account. If macOS asks whether Terminal may administer users,
review that guest-only permission prompt yourself; the automation never grants
consent. A changed account,
conflicting RPC artifact, missing or mismatched checkpoint refuses. An interrupted
installer interrupted before the completed archive-install checkpoint cannot prove
its toolchain materials were installed; inspect it or restore a new candidate. A completed checkpoint asks the operator to
shut down normally. For Terminal users the same explicit options are `--resume` and
`--resume-standard-account`. No shell command is required when using the launcher.
Do not widen permissions, connect the guest, or use a checkpoint from another setup.
The host waits for confirmed shutdown and removes its private staging share.
The later `--prepare-runner` and `--from-template` qualification independently
check the actual installed builds, standard identity, agent, runner, guest
mounts and disconnected network before admitting work. A stopped first boot
alone establishes no workload or guest-wide starting-state verdict.

The manual option below remains available for earlier macOS, strict profiles and
operators who prefer to create the accounts and prepare the guest themselves.

##### Accepting the Xcode license once

Before the first VM of an Xcode release, run this yourself in a terminal on any Mac of the farm:

```sh
qk farm vm license PROFILE --host NAME
```

It names the Xcode build and archive digest of the profile's bootstrap manifest and links the
license. Type `agree` to accept it. The receiving Mac records the archive's digest, and from then on
the guest installer accepts the license for you in every VM made there from that archive. A new Xcode
archive has another digest and needs its own acceptance. A plan for a native first boot is refused until
then, so that no guest holds the Mac while it asks; make a new plan after accepting. An agent must not answer this for you, and the command refuses
without a terminal.

##### Starting an attended step from another Mac

Applying `--prepare-bootstrap` or `--prepare-runner` with `--host NAME` opens the step in Terminal on
that Mac's own desktop, waits for it and prints its output. The Mac must be logged in to the farm
account with its screen unlocked. The step takes its turn like other work, so the guest's window can
open later than Terminal's. Do the steps inside the guest there, or over Screen Sharing. If the
connection ends, the step goes on; its output stays in that Terminal window. Look there before you
start it again. With nobody logged in, a runner stage that needs no desktop runs as before, and any
other refuses.

##### Attended offline bootstrap without a guest agent

If the candidate lacks a working guest agent or tools, prepare the agent executable
from an independently reviewed Tart Guest Agent release and, as needed, an approved
local Python 3.14+ installer package and Apple Xcode archive. Obtain these outside
Queuekeeper, using their respective vendor instructions. Review the artifact contents
and independently confirm their digests. Queuekeeper never downloads these artifacts.
Place the manifest in `tart-baselines/cli-v1-bootstrap.json` beside the mode-0600
recipe on the receiving Mac. Set mode 0600 and substitute actual paths and SHA-256
values. Python and Xcode may be omitted for strict imported candidates when already installed. Fresh-provisioning requires all three reviewed local artifacts.

```json
{
  "agent": {"path": "/private/operator/tart-guest-agent", "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
  "python": {"path": "/private/operator/python.pkg", "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
  "xcode": {"path": "/private/operator/Xcode.xip", "sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"}
}
```

Review the plan from either Mac. Apply it on the receiving Mac's desktop,
with `--host here` and a plan reviewed on that Mac, or
[start it from another Mac](#starting-an-attended-step-from-another-mac):

```sh
qk farm vm setup cli-v1 --host here --prepare-bootstrap CANDIDATE --plan
qk farm vm setup cli-v1 --host here --prepare-bootstrap CANDIDATE --apply PLAN_ID
```

The receiving Mac copies only the reviewed bytes into a private temporary directory
and exposes that directory read-only during this explicitly attended boot. It opens
the Tart guest window with a disconnected link and clipboard, USB and audio
integrations disabled. Tart documents the read-only directory mount at
`/Volumes/My Shared Files/bootstrap` on macOS 13 or newer on both host and guest.
An earlier compatible guest can use attended manual preparation with a separately
qualified runner. **This boot can hold the whole Mac for up to an hour:** nothing else starts
there until you shut the guest down, and nobody is reminded. After an hour Queuekeeper stops the
guest, and that candidate must be restored anew, so have everything ready before you start. The plan and the command's output say so too. The setup journal charges the receiving Mac
until the guest is stopped and the staging directory removed. No guest workload
or qualification runs during this boot.

Inside the candidate, complete Setup Assistant with a dedicated synthetic local
administrator, leave Apple Account and Internet Accounts signed out, and create
a separate standard `qk-test` account with home `/Users/qk-test`. Use only guest-local
credentials entered interactively. Apple documents the first local user as an
administrator and standard users as administrator-created accounts. Review the
[account setup instructions](https://support.apple.com/en-ie/guide/mac-help/mchl3e281fc9/27/mac/27).

In the guest's administrator Terminal, check the copied artifact hashes against the
reviewed plan. Install the reviewed agent and the generated RPC-only launch daemon,
which has the fixed `UserName` of `qk-test` and omits clipboard and disk-resize
options. If the imported candidate already has a different active Tart guest agent,
resolve its vendor-documented service configuration before installing this one.

```sh
media="/Volumes/My Shared Files/bootstrap"
/usr/bin/shasum -a 256 "$media"/*
sudo /usr/bin/install -d -o root -g wheel -m 0755 "/Library/Application Support/Queuekeeper"
sudo /usr/bin/install -o root -g wheel -m 0755 "$media/tart-guest-agent" "/Library/Application Support/Queuekeeper/tart-guest-agent"
sudo /usr/bin/install -o root -g wheel -m 0644 "$media/org.queuekeeper.tart-guest-rpc.plist" "/Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist"
sudo /bin/launchctl bootstrap system "/Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist"
```

The upstream [Tart guest agent](https://github.com/openai/tart-guest-agent/blob/main/README.md)
documents `--run-rpc` for network-independent `tart exec`. Apple's
[launchd property list reference](https://github.com/apple-oss-distributions/launchd/blob/main/man/launchd.plist.5)
documents the identity assigned by `UserName`. The exact standard-user daemon
behavior on each supported guest OS remains a pilot measurement.

If Python is needed, verify the package's vendor signature and install it inside
the guest, using the reviewed offline artifact.

```sh
/usr/sbin/pkgutil --check-signature "$media/python.pkg"
sudo /usr/sbin/installer -pkg "$media/python.pkg" -target /
```

If Xcode is needed and the approved destination is empty, expand the reviewed
Apple-signed XIP in a private guest directory and install the approved Xcode.
Substitute the recipe's actual Xcode path as needed.

```sh
mkdir -m 700 "$HOME/qk-xcode-stage"
cd "$HOME/qk-xcode-stage"
/usr/bin/xip --expand "$media/Xcode.xip"
test ! -e /Applications/Xcode.app && sudo /bin/mv Xcode.app /Applications/Xcode.app
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -version
sudo /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -license
sudo /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -runFirstLaunch
```

Complete the vendor prompts and licensing steps inside the guest; Queuekeeper
does not accept licenses or send credentials. Apple documents
`xcodebuild -runFirstLaunch` for installing required components. If the candidate
needs additional network access or approval to complete setup, stop and obtain a
separately approved provisioning process. Queuekeeper will never switch the
candidate to a connected network. See [Xcode's component installation instructions](https://developer.apple.com/documentation/xcode/downloading-and-installing-additional-xcode-components).

Shut down the candidate and close its Tart window. A normal stop removes the
read-only staging share and records the offered artifact identities as preparation
evidence. It does not claim the tools are installed. If an interrupted stop cannot
be verified, use `--recover-setup`; recovery retains the setup charge and the
private staging directory until the setup is proved to have ended, or the Mac has restarted,
and the concrete ownership is confirmed.

##### Verify the bootstrap and stage the runner

Review and apply the runner delivery plan on the selected parent:

```sh
qk farm vm setup cli-v1 --host worker --prepare-runner CANDIDATE --plan
qk farm vm setup cli-v1 --host worker --prepare-runner CANDIDATE --apply PLAN_ID
```

The parent takes exclusive admission and boots the owned candidate with a
disconnected link, no shared directories, and the guest integrations disabled.
It independently checks the actual standard login, approved OS and Xcode versions,
Xcode first-launch status, and Python 3.14 or newer. The guest probes prefer
installed Python in /usr/local/bin or /opt/homebrew/bin before the system shim;
CLI workload commands can use the selected installation. After an attended bootstrap it
also checks the installed agent and daemon digests. It sends the runner on the
guest-agent socket, checks the installed digest, system dependencies and code
signature, and reads the runner's scoped diagnostics. The diagnostics check the
runner's direct parent path for the reviewed RPC agent as well. The candidate is
stopped before the setup charge is released. An absent agent or missing prerequisite
produces an attended reason. A rejected scoped probe reports the validated
`refusalDiagnostics` facts when available, plus bounded filesystem-type/locality
or address-family counts in `refusalCategories` when a mount or address check
refuses. A visible-private-key refusal can also report presence categories for
the guest system, test login and other listed file keychains. It does not reveal
key material or identifiers, and no refusal category qualifies the candidate.
If the diagnostic cannot return validated categories, the result reports an
allowlisted phase code in `keychainDiagnosticFailure`; no raw guest output is included.
The compiler runs with a private home and cache; the diagnostic itself uses the
reviewed standard guest account home. Unavailable or unlisted is inconclusive. Review a fresh plan after resolving that step.
Reapplying the same installed runner is safe, and a different installed artifact
or ready baseline is protected from replacement.

Qualification remains a separate disposable probe, which must pass before the
candidate is registered as ready. Run the following from the sender or receiver:

```sh
qk farm vm setup cli-v1 --host worker --from-template CANDIDATE --plan
qk farm vm setup cli-v1 --host worker --from-template CANDIDATE --apply PLAN_ID
qk doctor --isolation --host worker --profile cli-v1 --probe
```

The packaged runner's `baseline-diagnostics` reports scoped observations.
Strict `baseline-probe` still requires all guest-wide typed facts and refuses
when any is unavailable. With an explicitly approved fresh-provisioning recipe,
qualification instead verifies the recorded restore, supervised offline boot,
installed tool/agent identities, staged runner, and exact stopped disk generation.
On its disposable probe and every workload clone it checks the runner's standard
local identity, RPC parent, local mounts and disconnected addresses independently.
For CLI profiles it refuses a reported visible key or primary console user. Inaccessible file
keychains or primary-console readings remain unknown, as do guest-wide account,
signing-key, privacy and complete console state. The receiving Mac checks the
mode and provenance identifier on every attempt. Unmeasured modifications to
the stopped candidate invalidate its preparation history. A `--prepare-runner`
stage that was interrupted, as by a crash, does not cost you the candidate: applying its reviewed
`--recover-setup` plan records that boot as an unapproved attempt, and you can plan `--prepare-runner`
again. Queuekeeper cannot tell whether the VM was also changed between the interruption and the
recovery, so restore a separate candidate if you or anyone else opened it. After an interrupted
first boot, or any other unverifiable one, always restore a separate candidate.
For a disconnected fresh-provisioning CLI profile only, the operator may
explicitly add `"systemKeychain": "allow-system-records"` to its private recipe
contract (or use `--system-keychain allow-system-records` when generating a recipe).
An unqualified, intact managed candidate can be staged again under that reviewed
policy without repeating its restore or attended setup. A verified profile
requires a separate candidate to change the policy. Each staged, qualified and
workload observation classifies all listed file keychains and checks the known
test-login keychain locations. System records are allowed under this policy.
Detected private keys outside System, unavailable classifications, and an
unattributed aggregate refusal prevent qualification. A category of `not-listed`
provides no evidence of absence. System presence provides no evidence of key
identity, origin, usability or safety. Guest-wide signing facts remain unknown.

A desktop profile needs no such policy. macOS puts private keys of its own in the System
keychain and, at the first sign-in, in `qk-test`'s login keychain. The protected service
therefore looks, from inside the signed-in session, for a signing identity: a private key
with its certificate. It refuses a guest that holds one, and one whose login keychain it
cannot read is not ready. A private key without a certificate, such as an imported SSH key,
is not detected.

The strict path remains available for independent runners that can prove the
original full contract. See [native CLI observation limits](developer_guide.md#native-cli-observation-limits).
See also which [setups have been tested](#tested-isolation-setups).

#### Running a command-line lane in a disposable VM

After [qualifying](#preparing-and-qualifying-a-tart-baseline) a `network: none` profile, declare the lane's isolation requirement
as `{"kind": "clean-vm", "profile": "cli-v1", "mode": "fresh-provisioning"}` for the
explicit fresh-provisioning profile, or omit `mode` for strict. Both the lane and
operator profile must agree, including the optional `systemKeychain` policy.
For that explicit policy use the fourth CLI field
`--isolation clean-vm:cli-v1:fresh-provisioning:allow-system-records`.
Ordinary command-line additions use
`--isolation clean-vm:cli-v1:fresh-provisioning`. A conflicting request exits 2 or
an incompatible profile exits 78. Run the selected lane with `qk run install`,
`qk run --here install` or `qk remote run --host worker install` according to the
project's placement policy, using a clean committed project and trusted toolkit.
For a remote run the receiving Mac needs a Queuekeeper checkout at
`$QUEUEKEEPER_CHECKOUTS_DIR/queuekeeper` (default `~/Development/queuekeeper`) and an
already trusted SSH host key. That checkout is at the committed revision that sends the run, or its
`origin/main`, which it fetches if need be, holds that revision: the run then uses the receiving Mac's own
copy of it, so a run still starts when Queuekeeper has just landed a change. The operator policy uses the project directory name under
that directory, even when the receiving Mac has no checkout of the project. Use a prepared
Tart guest with its guest agent running as the standard test user, Python 3.14 or newer on
`/opt/homebrew/bin` or `/usr/local/bin`, the approved baseline runner and pinned Xcode tools.
The guest does not register with the farm.

Every attempt verifies the stopped baseline fingerprint and creates a uniquely named
`qk-…` clone with independent writable files. The receiving Mac verifies its private
Tart control socket and the guest's test identity, OS, Xcode, runner digest and starting
conditions before sending the selected trees. The host passes a disconnected Ethernet
socket to Tart, so [the guest has no network](#isolated-lanes-have-no-network) beyond what its operator
[approves for one run](#approving-the-network-for-one-vm-run). It enables no
shared folders, clipboard, audio or USB accessories. The command-line provider does not establish GUI or display readiness.

##### Project choices and per-attempt resource cost

By default only an explicitly isolated lane uses a VM, any eligible operator-approved
physical Mac may run it, and there is no additional project concurrency cap.
Host labels and the host's CPU, memory, disk, VM-count and profile budgets remain
hard ceilings. The optional project setting `vmPolicy.placement` is `either`,
`local` or `remote`, relative to the dispatching Mac. Explicit host selection and
offload flags cannot widen it. `vmPolicy.maxConcurrent` limits simultaneous VM
attempts originating from the project's common Git repository (all its linked
worktrees and queue workers), including those dispatched to other Macs. It counts
unconfirmed remote cleanup and releases a charge only when the receiver reports
the original attempt released. A looser policy in another worktree cannot widen
a still-pending dispatch's project cap. Use one originating repository for a project across
its farm; independent clones with independent Git stores do not share its journal.
Different projects sharing the same farm have independent caps and share the
physical hosts' operator ceilings.

For example, a project that deliberately restricts VM work to a secondary Mac and
one VM at a time can declare:

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "example",
  "plugins": [],
  "vmPolicy": {"placement": "remote", "maxConcurrent": 1},
  "lanes": {
    "gate": {"command": ["scripts/test-unit"]},
    "install-a": {"command": ["scripts/test-install-a"], "isolation": {"kind": "clean-vm", "profile": "cli-v1", "mode": "fresh-provisioning"}},
    "install-b": {"command": ["scripts/test-install-b"], "isolation": {"kind": "clean-vm", "profile": "cli-v1", "mode": "fresh-provisioning"}}
  },
  "queue": {"lanes": ["gate", "install-a", "install-b"]}
}
```

The two independently runnable install batches each receive a fresh clone and
their own result and cleanup receipt. If the tests intentionally share setup or
state, select an entire suite in one isolated lane with a single command. To
isolate each test, configure independently runnable commands as separate top-level
lanes in `queue.lanes`. Arbitrary shell command boundaries are never inferred.
Every repeated or retried lane receives a new clone. The isolated executor refuses
unsupported run options such as `--only` or `--repeat`; declare explicit independent
lanes for that finer boundary. A single-Mac project can
omit `vmPolicy` entirely or set `placement: local`; a native-only project omits
lane isolation.

A lane that no Mac can start a VM for now waits up to 90 minutes, and says why. Meanwhile it keeps a
place in the queue of each Mac that has the VM and lacks only free slots or CPU, so work that needs the whole
Mac and arrives later does not start before it. Work of one slot still starts beside it where it
would beside any waiting lane of that width.

Restore and offline preparation happen once per baseline generation. Fresh-provisioning
requires Tart's VM and temporary directories on the same local APFS volume. Queuekeeper
disables [Tart's automatic cache pruning](https://tart.run/faq/#automatic-pruning) during
clone operations; the physical admission budget remains in force. Tart's local APFS
copy-on-write clone shares initial disk blocks, but each VM boot still costs
time, CPU, RAM and private writes. The logical image size, actual physical growth
and the conservative admission budget are different quantities. Queuekeeper's
baseline verification fingerprints the full disk once for each start, when it reserves
the VM, and that read may take significant time independently of Tart's clone operation.
Before and after cloning it compares each file's inode, size and times of change with those
of that read, and reads the disk again only if they differ.
No per-job restore, download or installation is needed.

For newly instrumented Tart attempts, the parent journal and the originating project's
`isolated-attempts/DISPATCH.json` result carry optional `vmPerformance` evidence.
Queue entries expose the originating result under `environmentAttempts` in
`qk queue result ID --json`. Each `phases` entry gives monotonic elapsed seconds
on the receiving host, a call count, and whether the last call returned normally.
The encompassing `prepare` and `bootAndReadiness` durations overlap their component
phases. `baselineBeforeClone` and `baselineAfterClone` include state checks, any
fresh-provisioning verification, and a full fingerprint read only when the original's
files changed since the reservation read them. That first read counts in
`receiverAdmissionSeconds`. `clone` covers the Tart clone
command. `bootControlReady` covers polling for the challenged control response,
and `guestReadiness` covers the subsequent guest identity and contract checks.
`workloadTransport` includes guest command execution, guest RPC, output and artifact
transfer, and host retention. When available, `guestSeconds` reports the guest bootstrap's
own monotonic staging, workload subprocess and artifact collection times. These
are guest-reported observations within the host transport interval. `collection`
includes stopping the clone and reading
retained artifacts, with `stop` measured separately. `disposal` includes confirmed
deletion and provider checks. Calls that raise retain elapsed time when the supervisor
can still update the journal. A killed supervisor may leave only earlier phases.
Old records can lack these fields.

`receiverAdmissionSeconds` measures the receiving admission call, including its
checks and wait. `deliverySeconds` measures the originating delivery call, including
receiver work and, for remote runs, SSH transport. These intervals overlap; a
network-only duration is unavailable.

Disk observations in `vmPerformance.disk` are taken at phase boundaries. They
contain available bytes on the VM storage volume and logical and allocated bytes
for the baseline and clone's three VM files when readable. Allocated bytes use
file block counts and can include APFS blocks shared with the baseline. The
`diskExtrema` fields `maxCloneAllocatedBytes` and `minAvailableBytes` retain the
largest observed clone allocation and lowest observed available space. Compare them with
`beforePrepare` and `disposal` for the sampled peak and post-cleanup difference.
Transient peaks between samples, other volume activity, APFS accounting and
asynchronous reclamation limit this comparison. Volume free-space changes cannot
quantify exclusive clone growth. Missing observations mean unavailable. No file
content or guest credentials are included in the measurements.

The host's attempt journal in `environments.json` separates preparation (including boot), the
lane's execution, and collection and teardown. The supervisor retains bounded logs
and receipts, including available partial output if a job is interrupted, then stops and deletes
its exact owned clone and confirms absence. Setup,
transport or artifact failures yield no verdict. A confirmed test failure retains its
exit status. A stopped or disconnected run cannot reuse the original guest for a retry.
An uncertain create, rename or removal remains charged to the host. Check the original
dispatch with `qk doctor --isolation --host HOST --profile PROFILE --check-only`, then use
`--repair` to reconcile a provably abandoned owned clone. Never delete VMs by a name
prefix. Keep the baseline stopped and do not rename a leased clone or change Tart's
storage or executable while it is in use. The provider does not install or update Tart.

### Qualifying a guest desktop

Desktop execution is opt-in. An ordinary app profile, whose `desktop.mode` is `ui`,
[has run real tests](#tested-isolation-setups). The special `books` and `picker` modes refuse every run; the developer
guide has an [experiment](developer_guide.md#investigate-the-blocked-application-starting-conditions) into why.
Queuekeeper supplies the
supervisor and optional protected [guest login service](developer_guide.md#guest-desktop-runner).
The Tart guest agent is a transport. It cannot establish an actual login guard.
The parent takes ordinary physical admission. Leave its foreground settings alone.

The packaged native runner's `desktop-diagnostics` command is available through the
approved guest-agent channel in a disposable guest. It reports whether it is in the
dedicated console session, whether the display is awake, and the scoped Accessibility
and screen-capture preflight results. It reports an unlocked screen only when
both console and registry lock readings explicitly agree. These are diagnostics
only. No permission is requested. The optional protected service separately
establishes the real console guard and exercises the requested scenario. Keep CLI-only recipes unchanged.

A fresh-provisioning desktop recipe still needs an approved local IPSW, the
offline preparation history and the exact stopped generation. It also needs
`gui: true`, the independent `desktop` recipe below and the requested scenario's
account state and grants. A fresh-provisioning desktop lane must explicitly request
the matching mode. The parent qualifies the desktop with the same guarded scenario
and launcher as strict mode, and refuses a registration carrying only CLI evidence.
The scoped console observation never proves guest-wide account, key or privacy state.

#### Prepare the protected desktop service

The current packaged desktop runner uses the same pinned qk-cli-8 executable
for the Tart relay and hardened console helper. The optional root broker runs
only inside the disposable guest. Its signing key is a randomly generated
request authentication secret, separate from the executable's ad-hoc code
signature. Keep it in the receiving Mac's private recipe and the root-owned
guest config. Do not pass it to a project, the guest workload or a command-line
argument. Replies and workload frames are authenticated as well.

Build the approved runner first as described above. Before restoring the
candidate, prepare a private service payload using the actual approved guest
Python executable path and SHA-256 from the reviewed Python runtime, and the
approved Tart agent SHA-256. Use the guest's canonical root-owned Python
executable path, not a user-managed shim. The tool builds local artifacts only.
For a picker recipe, build and approve the
[qk-picker-2 artifact](developer_guide.md#build-the-instrumented-picker-app) first,
then include `pickerArtifact` in the recipe before building this payload.
The payload pins the complete root-owned picker bundle as well as the runner.

For a newly restored, disconnected `fresh-provisioning` GUI profile on the
supported macOS 27 setup path, the operator can explicitly add
`"firstBoot": "provisioned-desktop"` to the private desktop recipe before
reviewing its restore. This is the desktop form of the [native first-boot
workflow](#provisioning-a-macos-27-command-line-guest-at-first-boot). It requires
the approved protected `desktopService` and complete offline agent, Python and
Xcode materials. The existing CLI option `firstBoot: provisioned` remains
reserved for CLI recipes, and the desktop option cannot use the CLI System
keychain exception. Use a fresh managed candidate, never a previously booted one.
The reviewed guest installer removes group/other write access from everything in
the interpreter's version of the Python framework, because the approved package
installs most of it writable and the protected service refuses such a runtime. It checks the
canonical path, root ownership, and exact interpreter digest first, then verifies
the strict interpreter and protected service requirements. Unexpected owners,
special files or materials still refuse setup. The repair takes place
inside the already privileged disposable guest installer. The installer then waits for
the service to answer, and refuses with the service's own reason if it does not start.

```sh
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -m 700 "$settings/tart-desktop-service"
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_desktop_service \
  "$settings/tart-desktop-service" "$settings/tart-baselines/PROFILE.json" \
  "$settings/tart-baselines/qk-cli-8" --python GUEST_PYTHON \
  --python-sha256 PYTHON_SHA256 --agent-sha256 AGENT_SHA256
```

Merge the complete private `desktop-service-approval.json` object into the
profile recipe as `desktopService`. The build prints only the nonsecret
artifact digests. Add two reviewed files to the host's existing
`PROFILE-bootstrap.json` manifest. The keys are `desktop-service` for
`desktop-service.json` and `desktop-installer` for `install-desktop.py`, each with
the same absolute `path` and `sha256` fields as the offline bootstrap artifacts.
Use the receiving Mac's normal `--prepare-bootstrap` plan and apply procedure.
The plan refuses missing or changed artifacts and the registered preparation
history binds the pair along with the approved Tart agent and other tools.

For `provisioned-desktop`, apply the reviewed bootstrap plan on the receiver's
desktop, there or [from another Mac](#starting-an-attended-step-from-another-mac). The same native guest window provisions the synthetic local
administrator and opens **Install Queuekeeper CLI.command** from the guest's
read-only bootstrap share. Its desktop variant pins both service files in
addition to the tools and installs the protected broker with the approved
Python executable after authenticating the standard account. Queuekeeper
generates the `qk-test` password and the replacement `qk-admin` password for each candidate,
so there is none to choose. Each has eight letters, which is enough for a guest with no network;
for a longer one, write up to four groups such as `abcd-efgh-jkmn-pqrs` to the files named below,
with mode 0600, before the first boot. It passes them to the installer in private files in the bootstrap
share, which is removed after the boot, and keeps copies for you in
`tart-baselines/CANDIDATE.desktop-password` and `tart-baselines/CANDIDATE.admin-password`
in the receiving Mac's Queuekeeper settings folder, readable only by your account. No
plan, receipt or log holds them. You need the administrator's to grant the guest its privacy
permissions; anyone who can read your account's files can administer that guest with it.
The installer turns automatic login off for the administrator and on for `qk-test`, because
each disposable clone starts with nobody at its login window. Queuekeeper refuses a desktop
guest that signs in any other account. Review any guest system
administration prompts yourself. No
privacy permission is granted by the installer. The administrator's temporary
setup password is rotated by the same verified mechanism used by CLI first
boot, and the guest shuts down. An uncertain or interrupted installation
refuses; restore a new candidate if the service was partially installed.

The subsequent `--prepare-runner` apply for an explicitly provisioned desktop
profile also uses the receiver's desktop, and can be
[started from another Mac](#starting-an-attended-step-from-another-mac). It starts the guest
with a visible window, the isolated data link and no host clipboard, audio,
USB or shared folders. The guest signs in `qk-test` by itself. If it shows its login window
instead, use the password that the command shows in its Terminal window just before the
guest starts, which also shows the administrator's.
At its first sign-in, macOS shows `qk-test` its Setup Assistant, which covers everything else: click
through it, without an Apple Account. The guest then opens the target app and shows macOS's own
questions. Answer them yourself, with the `qk-admin` password each time System Settings asks for
one; Queuekeeper grants nothing. On macOS 27 there are three:

1. **Automation**: allow Python to control the test app.
2. **Screen & System Audio Recording**, under **Privacy & Security** in System Settings: turn on
   `python3.15`, or the version that the guest has.
3. **Accessibility**, which macOS 27 keeps for Python under **System & App Protection Override** in
   **Privacy & Security**, not in the Accessibility list. If Python is not listed there, click **+**, press
   Command-Shift-G, enter the interpreter's path, such as
   `/Library/Frameworks/Python.framework/Versions/3.15/bin/python3.15`, and open it. Click
   **Override System Protections**, confirm each item, and click **Allow System & App Protection Override**.

Once those are allowed, the guest makes a short recording, and macOS says that Python is requesting to bypass
the system private window picker. **Nobody has to answer that.** macOS 27.3 asks it once, so the step leaves the
question open and shuts the VM down; after the next start the guest records without being asked.

![macOS asking which apps Python may control](../assets/tart-protection-override-apps.png)

![macOS's warning before it allows the override](../assets/tart-protection-override-warning.png)

![macOS asking to bypass the window picker](../assets/tart-window-picker.png)

What was tried for that question, so that nobody has to try it again (macOS 27.3, in disposable copies of a VM):

- Left unanswered, with no window through which anyone could have answered: after a restart the guest recorded
  without a question, and the whole desktop check passed. This is what Queuekeeper relies on.
- Recording for the first time in a disposable clone does not work: the question is still open there, and
  covers the app that is tested. So the VM itself has to have been asked before it is cloned.
- Writing the approval into the guest is not needed and not supported. macOS keeps it in the
  `group.com.apple.replayd` folder, which the guest's Python cannot read even with its three permissions.
- Apple's setting that turns the question off, `forceBypassScreenCaptureAlert`, only counts when a device
  management service (MDM) installs it, which a disconnected VM does not have.
- Having the guest press **Allow** itself was considered and not needed.

On an ordinary Mac each approval has a date, at first 30 days on, after which macOS may ask again. That has not been
seen in a VM yet. If qualification or a test reports that it still waited for a macOS notification or question, run
`--prepare-runner` again.

The three permissions above cannot be given in advance either. System Integrity Protection guards the database
that holds them, and the supported way around it, a privacy profile, again needs MDM. They stay in the VM through
restarts, clones and [updates of its service](#prepare-the-protected-desktop-service).

The command prints what the guest still needs each time that changes, and the receiving Mac
says it aloud while it waits. For Books, open the system Books app within that synthetic login if
requested for the read-only diagnostic. Queuekeeper waits up to 15
minutes, then reports what is left as `desktopMissing`. If the protected service has not
answered within three minutes, it stops, because signing in cannot change that. It reports
`desktopStartingConditions` and sanitized
`desktopDiagnostics` even if fresh-provisioning subsequently refuses. This
attended staging is an experiment; it never approves a profile or changes the
independent qualification and native workload guards. A qualified CLI profile
and ordinary headless GUI probe retain their previous behavior.

For the manual path, during the explicitly attended, disconnected **guest**
bootstrap, after the approved standard test account, root-owned Tart agent and Python are installed,
verify the payload and installer hashes against the reviewed plan from the
read-only bootstrap share. Inside the disposable guest, invoke the installer
with its reviewed payload SHA-256. The following example uses the actual
approved guest Python and the mount's actual path.

```sh
sudo GUEST_PYTHON -I -S BOOTSTRAP_MOUNT/install-desktop.py \
  install BOOTSTRAP_MOUNT/desktop-service.json PAYLOAD_SHA256
```

The installer creates the fixed root-owned broker, hardened native helper,
trusted Python bootstrap, private configuration and system launch daemon. `install`
will not replace an existing service. It never changes the dedicated user's
permissions or privacy settings. Shut down the candidate and follow the
existing `--prepare-runner` and disposable qualification workflow. The receiving
Mac checks a challenged, authenticated service status when staging, qualifying
and before every attempt. A service status identifies the installed broker and
artifacts; it does not establish actual console readiness or a qualified lane.

When a new Queuekeeper version changes the service or its runner, replace them in the VM that a
`provisioned-desktop` profile already has. The VM keeps its account and the permissions you allowed. On the
receiving Mac, from a checkout of the new version:

```sh
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_desktop_service update PROFILE
```

This builds the runner if it is missing and a new service payload with a new key, and approves both
in `PROFILE.json` and `PROFILE-bootstrap.json`. The recipe keeps the approval that it replaces as
`previousService`; leave it there. The VM has not changed yet, but the profile runs no tests from here on.
Then review and apply `--prepare-runner` as for the first setup. Its plan names the service that it replaces
as `replacesService`. In the VM, the new installer runs as `qk-admin` with the password recorded for the
candidate, and replaces only a service whose files match the recorded payload exactly and that no test
holds. The step then waits only for permissions that are still missing. The replacement is recorded in the
VM's private history, and a profile that was ready has to qualify again. If the step fails, review and
apply it again: it finishes a replacement that was interrupted between removing and installing.
A VM whose `qk-admin` password was not recorded, or that was set up by hand, needs a separate candidate instead.

**Checking that a test can use the VM.** Once a TextEdit (`ui`) profile is ready, whether new or updated, run
`qk run desktop-vm-smoke` in Queuekeeper's own checkout. In a disposable copy of the VM it types a sentence into
TextEdit with real key presses, corrects it, and reads the text back from the window. It also checks that the
copy holds nothing of an earlier run. The lane names the profile `ui-586-clean`; for another profile, change its
`isolation` in `queuekeeper.json`. It is never part of the gate. Exit 0 means that it passed, 1 that a check
failed, and 3 that the VM gave no verdict, so run it again. `scripts/desktop-vm-smoke` is also an example of a
desktop test that needs nothing but Python, and refuses to type on a Mac that is no VM.

To remove from a disposable candidate, use the original
reviewed installer and payload with `remove` in place of `install`. The installer
fences an in-flight request, refuses unresolved leases, verifies the exact
installed files and confirms the launch daemon has stopped before removing its
own files. If the journal is unresolved or the artifact identity has changed,
retain the evidence and use the managed candidate recovery or disposal path.
Never invoke either command on the parent Mac.

For the authorized `ui` pilot, each disposable clone signs in `qk-test`, and Queuekeeper opens the
target app and brings it to the front before a test, waiting up to two minutes. If it cannot, the
refusal says what the guest's screen still waited for. The app must show exactly one window.
Do Not Disturb is not needed: the guest has no network and no personal account, and a notification
or system question seen anywhere on its screen ends the test without a verdict, so that the test
has to be run again. The screen is checked several times a second, so a shorter flash can be missed.
The helper monitors target activation, login, sleep, screen lock, display
reconfiguration and window visibility, creates and verifies its display
assertion, sends an actual non-interacting Automation query, checks the
Accessibility window and verifies advancing ScreenCaptureKit frames from the
visible display throughout the guarded lease. A blank or stalled interval, an
unavailable permission, or a visible system prompt causes refusal even if a
later frame or focus check succeeds. It restores original voice and focus when independently safe
and releases only its own display assertion. Any prompt or guard loss gives no verdict.

**What a `ui` test can do beside its app.** The app in the profile must stay in front, and VoiceOver must stay as it
was when the test began. A test may open another app in the background (`open -g`) and read its windows through
Accessibility, and must quit every app it opened, or the run gives no verdict. Tried on macOS 27.3 with a TextEdit
profile:

- `open -g -a Books FILE.epub` raised no permission question, and the test could read Books' window. Books then showed
  its "Welcome to Apple Books" screen, which waits for its Get Started button. Nothing pressed it, so whether the
  book was imported is unknown.
- Starting VoiceOver ended the session without a verdict. A `ui` test cannot use VoiceOver.

A test in which Books itself is in front needs a profile made for Books, which macOS asks a person to approve once in
the VM. That was not tried.

Books and pre-consent picker profiles currently refuse before native mutation.
The protected Books diagnostic may show a scoped sign-in or sign-out menu
indicator and a readable VoiceOver publication. The entire library and both
sync settings remain unknown. VoiceOver's last phrase alone cannot establish
that the intended book just spoke. The picker has no documented preflight for
undetermined Documents consent, and the grant-free baseline cannot use the
authorized Accessibility notification observer. A completed picker exchange
with synthetic console facts cannot qualify that baseline. The specific
[guest desktop runner limitations](developer_guide.md#guest-desktop-runner)
need resolution before these profiles can be enabled.

#### Approve and qualify a desktop recipe

Set `gui` to true and `network` to `none` in the
[baseline recipe](#preparing-and-qualifying-a-tart-baseline). Add a `desktop` object
with the display's size, the test login's `uid` and, in `comparison`, a label under which you keep your record. For
example,

```json
{"mode": "ui", "bundle": "com.apple.TextEdit", "uid": 502,
 "width": 1440, "height": 900, "comparison": "pilot-1"}
```

Use `accountState: signed-out` and all three `guiGrants` for `books` or `ui` (another
authorized target bundle). For `picker`, use the fixture bundle, `accountState: pre-consent`
and an empty grant list. Give each scenario a distinct profile and template. Set the
matching host budget and `template`, then qualify the stopped template on each parent.

```sh
qk farm vm add textedit-v1 --host worker --tart-template textedit-base --gui --os macos-15.4 --toolchain xcode-16.3
qk farm vm setup textedit-v1 --host worker --from-template textedit-base --plan
qk farm vm setup textedit-v1 --host worker --from-template textedit-base --apply PLAN_ID
qk doctor --isolation --host worker --profile textedit-v1 --probe
```

Setup and the explicit probe exercise the scenario in disposable clones. Use a heavy
command lane with `"isolation": {"kind": "clean-vm", "profile": "textedit-v1"}`,
`"foreground": true`, `"display": true` and `"unlockedScreen": true`. For a freshly provisioned
profile, add `"mode": "fresh-provisioning"` to `isolation`. List `queuekeeper_mac_desktop` in the
project's `plugins`, because `display` is that plugin's setting. The profile
selects the single target. Omit `apps`. Try `qk remote run --host worker reader` before
adding the lane to a gate. With no qualified executor the run exits 78 before packaging.
A prompt or lost observation during a run gives no verdict (exit 3). Review the named
permission for the exact runner in the dedicated guest login, or rebuild the untouched
picker baseline without grants. Qualify a new stopped generation before retrying.
Never edit privacy databases, unlock the parent or grant broad file access.

### Setting up a Mac

The owner prepares each added Mac once:

1. **Remote Login and SSH.** Turn on Remote Login (System Settings, General, Sharing) and add this
   Mac's public key to that Mac's `~/.ssh/authorized_keys`.
2. **An SSH alias** in this Mac's `~/.ssh/config`, so that `ssh ALIAS true` succeeds without a
   prompt. For example, use this entry in the SSH configuration.

   ```
   Host ALIAS
       HostName NAME.local
       AddressFamily inet
   ```

   `AddressFamily inet` keeps ssh on IPv4. A `.local` name often resolves first to an IPv6
   address that never answers, and every connection then waits out ssh's 10-second timeout.
   `qk doctor` reports a first address that keeps connections waiting.
3. **Xcode.** Install the same Xcode build this Mac uses, at the same path. A Mac with a different
   Xcode at this Mac's developer directory refuses work.
4. **Homebrew and tools.** Install Homebrew there yourself (its installer asks for that Mac's
   password), then run [`qk farm setup ALIAS --add`](#set-up-a-mac-for-your-projects) from this Mac.
5. **Simulator runtimes**, for Apple projects: `qk remote setup --runtimes` (below).
6. **Power.** Leave it plugged in. Setup [keeps it awake between jobs](#ac-power-between-jobs).
   Queuekeeper also [prevents idle sleep during admitted work](#keep-the-queue-running). The Mac's
   `.local` name resolves only while it is awake on this Mac's network
   (`dscacheutil -q host -a name NAME.local` shows whether it does). For [a farm Mac on another
   network](#a-farm-mac-on-another-network), use a VPN address instead.
7. **A GitHub token**, if lanes fetch private sources (below).
8. **Keychain**, if its runs sign: `qk keychain keep-unlocked --target MAC`
   ([Keychains on another Mac](#keychains-on-another-mac)).
9. **Plugin and sibling folders.** Setup clones each folder a project loads from beside it
   ([Plugin folders beside a project](#plugin-folders-beside-a-project)). Private ones need that Mac's Git
   to have access to them.
10. **Project toolchains.** Setup includes the [toolchains](#declared-toolchains) that projects declare.
    The Mac needs no label for them, and gets the work of
    their lanes once the tools pass the check. Setup first tries each such lane there once. If one fails on this Mac
    alone, repair the Mac or [exclude the lane](#what-a-mac-takes). A toolchain
    that every command of the project needs, including those no lane selects, such as a render run
    by hand, goes in the top-level `"labels"` of `queuekeeper.json` instead
    ([What a Mac takes](#what-a-mac-takes)).

Then run `qk doctor` and a short lane there, such as `qk remote run LANE --host NAME`.

Queuekeeper's remote commands look for its checkout at `~/Development/queuekeeper` and sibling
checkouts at `~/Development/NAME` by default. To use another directory on a farm Mac, set
`QUEUEKEEPER_CHECKOUTS_DIR` to its absolute path in that Mac's login-shell environment, for example
`export QUEUEKEEPER_CHECKOUTS_DIR="$HOME/Work Trees"` in `~/.zprofile`. Put Queuekeeper in its
`queuekeeper` subdirectory and each sibling in the subdirectory named by the project. The remote
launcher, setup checks, policy refresh and sibling pinning use that directory. Set it on each Mac
independently, and update every Queuekeeper that may send work to that Mac before relying on it:
older versions still use `~/Development`. The farm's working and pinned checkouts stay in their
own directories under `~/Development`.

Alternatively, the checkouts themselves can live elsewhere: on each farm Mac,
create symbolic links at those paths pointing to the actual Git checkouts. For example, after creating
`~/Development`, `ln -s /path/to/queuekeeper ~/Development/queuekeeper` makes the remote launcher use
that checkout. Use the same pattern for each sibling, with its declared name. Do not replace an existing
folder without first inspecting what it holds. The farm's own working and pinned checkouts remain under
`~/Development/queuekeeper-farm` and `~/Development/queuekeeper-pins`.

#### Set up a Mac for your projects

For a new Mac, start with its SSH destination. The first command checks it without installing or
registering anything. The second makes the changes.

```sh
qk farm setup ALIAS --add --name NAME --plan
qk farm setup ALIAS --add --name NAME
```

Setup checks the common tools and the platform tools that Queuekeeper supplies for the projects
known here. It puts Homebrew first on the login path if needed and installs only missing formulae.
If Homebrew would upgrade an installed package, review the changes before you approve them with
`--allow-shared-changes`. The Apple check requires the same Xcode build at the same path.
Setup leaves Xcode, simulator runtimes and credentials to the owner. It clones the
[folders beside a project](#plugin-folders-beside-a-project) that the project loads from and the Mac lacks.

By default `--add` includes every known project's landed toolchains. Use `--project` and
`--toolchain` to narrow those installs. This choice does not restrict which projects can use the
Mac once it joins. Setup runs the lane trials below and also sends a short command through
admission, even when no project declares a toolchain. A failed check or trial leaves the Mac out
of the farm. Fix the reported problem and repeat the command. Use `qk farm add` to skip the tools
and trials. Both commands [check AC power settings](#ac-power-between-jobs) before registration.

For a registered Mac, use its farm name.

```sh
qk farm setup NAME                       # read only: what every project needs there, and what the Mac can take now
qk farm setup NAME --project PROJECT     # install what this project declares (repeatable)
qk farm setup NAME --toolchain LABEL     # install only this toolchain, of the projects named or of all (repeatable)
qk farm setup NAME --zsh-lines           # only add the zsh settings below; NAME can be `here`
```

The command covers every project with a main checkout in `~/Development` (or `QUEUEKEEPER_CHECKOUTS_DIR`), as it
has landed, freshly fetched. By itself it installs nothing. It shows the [tools every project's gates
use](#tools), the [folders beside a project](#plugin-folders-beside-a-project) that the Mac lacks, then the
[setup plan](#declared-toolchains) of each project that declares toolchains.

With `--project` or `--toolchain` it first clones the missing folders of those projects, and stops if one cannot be
cloned. A project needs no toolchain to be named. It then installs what you name, one project after another. A
failure in one project does not stop the others, but an install that [breaks a tool of another
project](#shared-host-installer-safety) stops the whole setup. Run the same command again to go on: it skips
every tool that passes its check. Add `--allow-shared-changes` if the plan asks for it.

After an install, setup tries each lane that needed those tools and that the Mac could not take before: it runs the
lane there once, on landed main. Until the lane has passed, the Mac's own settings exclude it
([Excluding](#what-a-mac-takes)), so no change is judged there meanwhile. If a lane fails, setup says so and leaves it
excluded. Repair the Mac and run the same command again, which tries it again. A lane whose tools already passed there
is not tried, and neither is one that needs a physical device, a license or another label the Mac lacks. A later
change to a toolchain's declaration starts no trial.

It ends with the work the Mac can take now, lane by lane, from fresh checks, and why it cannot take the rest. You
add no label: a Mac takes the lanes whose tools pass there. It also names the steps that it does not check, such
as Xcode and keychains. The plan exits 1 if a step conflicts with another project, a folder is missing or
a project cannot be read, and an install exits 1 if anything named is not in place.

#### AC power between jobs

A sleeping Mac can miss the SSH connection that brings it work. Before registering a Mac,
`qk farm setup ALIAS --add` and `qk farm add ALIAS` disable automatic system sleep on AC power.
The display can still sleep. Battery, UPS and network wake settings stay as they were.

Use `qk farm setup ALIAS --add --plan` to preview the change. Queuekeeper reads the `sleep` value
under `AC Power` in `/usr/bin/pmset -g custom` on the receiving Mac. A zero needs no change.
Otherwise, when adding the Mac, Queuekeeper runs `sudo -n /usr/bin/pmset -c sleep 0` there without
prompting for a password, then reads the timer again. Save the previous number of minutes it reports.

If Queuekeeper cannot verify a zero, the Mac stays out of the farm. If administrator access is
needed, have an administrator run `sudo /usr/bin/pmset -c sleep 0` on the receiving Mac. If device
management enforces a different timer, ask the administrator to review that policy. Repeat the add
command once the timer is zero.

For a Mac already in the farm, repeat `qk farm setup ALIAS --add` with its original SSH destination
to check and repair the timer. This skips tool installs and trials and preserves any pause.
`qk farm setup NAME` alone leaves power settings untouched.

The setting persists after `qk farm remove NAME`. To restore the old timer on the removed Mac,
run `sudo /usr/bin/pmset -c sleep MINUTES` there with the previous number of minutes.

#### zsh settings for agents

Agents write commands for bash, but macOS runs them in zsh, where two differences can leave a command waiting
forever. A pattern that matches no file is an error, so `grep WORD $(echo DIR/*/log)` ends up reading standard
input. And `time` prints no line that starts with `real`, so a loop that waits for one never ends. Two lines in
`~/.zshenv` remove both:

```sh
setopt NO_NOMATCH
TIMEFMT=$'\nreal\t%*E\nuser\t%*U\nsys\t%*S'
```

`qk doctor` notes each Mac, this one and the farm's, whose zsh lacks either setting, and `qk farm setup NAME` lists
the missing lines. Neither changes the file or its exit code for them, because **the lines also change your own
terminals and zsh scripts on that Mac**: a pattern that matches no file is passed on as it is, instead of stopping
the command, and `time` prints as in bash. To add the missing lines, run `qk farm setup NAME --zsh-lines`, or
`qk farm setup here --zsh-lines` for this Mac. It appends them and leaves the rest of the file as it is. To undo
it, delete the lines.

Queuekeeper starts zsh to see whether the settings work, and never reads or shows `~/.zshenv`. It says nothing of
a Mac that it cannot reach or whose account uses another shell.

#### Tools

```sh
qk remote setup [FORMULA ...] [--host NAME] [--check]
```

It puts Homebrew on the login shell's `PATH` in `~/.zprofile`, since work there runs in that
Mac's login shell, and installs Homebrew's Python, `uv`, `shellcheck`, `zstd`, `xcodegen` for a
project that loads the Apple plugin, and each formula you name. A new login shell then checks every tool.
Both farm and remote setup accept an active Homebrew Python 3.14 or newer even when Homebrew's
`python` alias has moved to a newer release. Naming `python` explicitly asks for the current formula.
For Apple projects it also compares the Xcode versions at this Mac's developer directory.
Each check prints a line and the command fails while anything is missing. Without Homebrew it stops
with nothing changed. With `--check`, setup only reads. It reports the installed versions of each
formula you name on this Mac and the selected Mac. Formula version differences only warn. Setup
also clones the [folders beside the project](#plugin-folders-beside-a-project) that it loads from, and with
`--check` names the `git clone` to run.

#### When the connection drops during setup

An install cut off partway could leave a Mac's tools broken, so setup on another Mac does not depend on the
connection. This holds for `qk remote setup` with formulae, with `--toolchain` and with `--runtimes`:

- An install that has started there runs to its end, even if this Mac sleeps, changes network or never comes back.
- Setup reconnects, collects the result and carries on. You can stop it meanwhile; the install still finishes.
- If the connection drops before the whole request has arrived, nothing is installed, and setup says so.
- A second install there waits for the first to end. Runtime downloads wait only for each other.
- If the result cannot be collected, setup fails and says that the outcome is unknown. Run the same command again: it
  checks what is there and installs what is missing.

An install that takes too long is stopped: after 90 minutes for formulae, 1 hour for the clones of the folders
beside a project, 4 hours for one runtime, and about 4½ hours for a toolchain. That Mac keeps each install's
log for 7 days in `~/Development/queuekeeper-farm/setups`.

#### Declared toolchains

A project's `toolchains` name sets of host tools, and a lane that needs one names it in its `labels`. The
lane then runs on any Mac whose tools pass a check made just before the run. No Mac's settings have to name
the toolchain. Setup prepares host tools; a `provision` lane prepares the checkout.

```json
{
  "toolchains": {
    "book-tools": {
      "paths": ["~/bin", "/opt/homebrew/opt/openjdk@21/bin"],
      "tools": {
        "quarto": {"verify": {"command": ["quarto", "--version"], "atLeast": "1.11.9"}},
        "chrome": {"verify": {"path": "/Applications/Google Chrome.app"}}
      }
    }
  },
  "labels": ["book-tools"]
}
```

The example is part of `queuekeeper.json`. A `verify` command is an argv, never shell source. It
must be a read-only host check independent of the checked-out project, since it runs from the
account's home directory. A command must exit zero. It can also carry one rule for the version it prints:

| Rule | Meets it | Does not |
| --- | --- | --- |
| `"atLeast": "1.24"` | 1.24, 1.30, 2 | 1.9 |
| `"version": "4.3.2"` | 4.3.2 | 4.3.3, 4.3.20, 4.5.2 |
| `"version": "21"` | 21, 21.0.13 | 2, 22 |

`version` matches the numbers you give from the left, so give all of them for one exact version. The version
is the first number the command prints, on stdout and then stderr. If the command prints another number
first, name the text before the version in `precededBy`, as for `swift --version`:

```json
{"command": ["swift", "--version"], "version": "6.4", "precededBy": "Apple Swift version"}
```

Only the numbers count: a suffix such as `-rc1` is not read. The report shows the tool's own path and
version, so prefer a rule to a script that compares versions. If a tool goes by different names, put the
directory of the one you mean first in `paths`. A path check tests existence. All added paths
must be absolute or start with `~/`; they apply to verification and the named admitted lanes'
commands without changing the login profile. The existing build-tool wrappers still apply.
A group uses the ordered paths of all its labels and verifies all its declared tools together.

Xcode ships the Metal Toolchain, which compiles `.metal` files, as a separate download, and it can be missing
after an Xcode update. Declare it for each lane that builds a package with such a file:

```json
{
  "toolchains": {
    "metal-toolchain": {
      "tools": {
        "metal": {"verify": {"command": ["xcrun", "--no-cache", "metal", "--version"]}}
      }
    }
  },
  "labels": ["metal-toolchain"]
}
```

The command runs the compiler, while `xcrun -f metal` only finds a path. Without `--no-cache`, it once reported the
toolchain missing on a Mac that had it, probably from a stale lookup cache. Whether a build can fail in that
state too is not known; one that does leaves its lane unmeasured. To install the component on a Mac that fails
the check, run `xcodebuild -downloadComponent MetalToolchain` there.

```sh
qk remote setup --check --toolchain book-tools --host NAME
```

The check fetches the latest landed `origin/main` declaration and prints the exact commit. `--rev COMMIT` explicitly selects another
committed revision, which the output identifies. Add `--json` for the structured report. With a declaration, `qk remote setup --check`
without formulae verifies each named toolchain independently with its own search directories.
It reports each tool and its resolved
path, version when requested and verdict. It exits 1 if any check fails, and keeps the latest
advisory result per project and toolchain on the receiving Mac. It changes no installed tool. Explicit formula setup continues to work.

To check the Mac you are on, name it `here`:

```sh
qk remote setup --check --toolchain book-tools --host here
```

The report is the same. The check uses the `PATH` of the shell you run it in, as work you start there does, while
another Mac is checked in its login shell. `--plan --host here` plans for this Mac, and setup without either
[installs on it](#setting-up-the-mac-you-are-on). When a check keeps work off a Mac, the refusal gives the command that
checks that Mac.

If no Mac passes the check, nothing runs, and the lane exits 78 with each Mac's reason. The merge queue counts
that as a run without a verdict. `qk doctor` warns of a toolchain that no Mac passes, and of a tool whose version
differs between the Macs that pass, since a lane's result may then depend on the Mac. [Upgrade
it](#bringing-a-tool-to-the-same-version-on-every-mac), or declare an exact `version`.

Passing the check does not prove that a lane works on a Mac, since a check cannot see everything a lane needs, such as a
font. If a lane fails only on one Mac, whose name the failure gives, repair that Mac or keep the lane off it with
`qk farm exclude NAME --lane PROJECT/LANE --reason WHY` ([What a Mac takes](#what-a-mac-takes)).

Review an installation plan before preparing a host:

```sh
qk remote setup --plan --toolchain book-tools --host NAME
```

This fetches and pins the latest landed main, prints the selected host and executable search
directories, and lists the planned steps with their prerequisites and owner actions. Add
`--json` for the same plan in structured form. An explicit `--rev COMMIT` selects a committed
revision and identifies a non-main source. Planning runs no verification command and
no installer, and changes no installed tool. For each Homebrew package it may install, it asks that Mac
what Homebrew would do (`brew install --dry-run`), for which Homebrew may fetch package descriptions.
`last check` beside a tool is what the latest check kept on that Mac found, and when;
it appears only if that check used the same declaration. Setup checks again and skips a tool that
still passes. The plan exits 1 if a step conflicts with another toolchain. A step marked
`needs --allow-shared-changes` runs only [with that flag](#shared-host-installer-safety). Use the full revision printed in the plan when proceeding, even if main advances.

An example mixing a formula, a versioned download (illustrative URL and digest), and
a command that depends on Quarto:

```json
{
  "tools": {
    "ffmpeg": {
      "provider": "brew", "package": "ffmpeg",
      "verify": {"command": ["ffmpeg", "-version"]}
    },
    "quarto": {
      "provider": "brew-cask", "package": "quarto",
      "needs": ["administrator"],
      "verify": {"command": ["quarto", "--version"], "atLeast": "1.11.9"}
    },
    "example": {
      "provider": "download", "version": "2.1",
      "url": "https://example.invalid/example-2.1.zip",
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "directory": "~/tools/example-2.1",
      "verify": {"path": "~/tools/example-2.1"}
    },
    "tinytex": {
      "provider": "command", "after": ["quarto"],
      "install": ["quarto", "install", "tinytex", "--no-prompt"],
      "verify": {"command": ["lualatex", "--version"]}
    }
  }
}
```

This is the contents of a named toolchain. Each tool still requires `verify`. A tool may omit
its provider for verification alone. The `script` provider takes a project-relative `script`
path, which must be an executable regular file tracked at the selected commit. The `download`
provider requires an HTTPS URL, explicit version, SHA-256 digest and absolute or `~/`
installation directory. The `command` provider takes an argv, and may take a second one in `fetch` that
[downloads beforehand](#downloading-before-the-mac-is-held). Dependencies in `after` name
tools in the same toolchain and must be acyclic. Owner actions in `needs` can be
`administrator`, `license` or `interactive`. A command that starts with `sudo` or `su`
always requires the owner.

**A version needs a provider that can promise it.** Homebrew installs whatever version a package has that
day, so `version` with `brew` or `brew-cask` is accepted only for a versioned package that covers it, such as
`node@26` for version `26`, but not `26.1`. For one exact version use `download`, whose URL and SHA-256 fix
it, with a directory of its own listed in `paths`, so that other projects keep their version. For a tool with
an installer that takes a version, such as `rustup`, use `command`.

Declare any other privilege or interaction requirements explicitly.

After resolving any conflicts, run the plan's printed command to install. Check the same revision afterward.

```sh
qk remote setup --toolchain book-tools --host NAME --rev COMMIT
qk remote setup --check --toolchain book-tools --host NAME --rev COMMIT
```

Setup first [downloads what it will install](#downloading-before-the-mac-is-held), while other work goes on. Then
it holds an exclusive admission on the receiving Mac while it checks and installs the tools
under the toolchain's paths. `qk admissions` names what it is installing there, such as
`./install-toolchain my-project/book-tools: quarto, tinytex`. Verified tools are skipped. A failed prerequisite blocks its
unverified dependents. A declared owner action prints the step and pinned resume command. After
the owner action or an interruption, run the same pinned command again; fresh verification on the
Mac determines which work remains. Setup exits 1 when a requirement fails, is blocked or needs
the owner, and leaves placement labels to the owner.

A script runs from private temporary staging with only its reviewed executable file available;
declare its host prerequisites separately. Scripts and command steps must be reviewed for
noninteractive, unprivileged execution. A download must be a ZIP or tar archive containing files,
directories and symbolic links to something in the same archive, with an existing, canonical parent directory and an absent destination. Extraction
is staged privately and published atomically after checking the SHA-256 digest again; existing destinations
need owner inspection if they fail verification. A step that may change what other tools use
[needs your approval](#shared-host-installer-safety). Setup leaves the account's login profile alone.

Automatic placement checks the lane's required toolchains and passes over Macs whose checks fail.
The receiving Mac checks again before its provision lane starts; the admitted lane verifies again
before running its own command. Failure with no eligible Mac ends with exit 78 without a test
verdict. `qk admit` and a bare runner also verify required labels using the same search directories.
The latest advisory result never substitutes for a fresh execution check.

Run `qk doctor` to check landed toolchain declarations on labeled Macs. `qk doctor --check-only`
and `qk queue placement LANE` report the last advisory evidence without executing verification
commands; missing evidence is reported as unverified. Check a changed declaration explicitly using
`qk remote setup --check --rev COMMIT`, then run a trial lane with `qk remote run LANE --host NAME`
before assigning its label. If a tool is installed in a standard directory outside the effective
search path, add that directory to the toolchain's `paths` and repeat the checks.

#### Setting up the Mac you are on

```sh
qk remote setup --toolchain book-tools --host here --rev COMMIT
```

This installs on the Mac you run it on, by the same steps as on another Mac: the same downloads beforehand, exclusive
admission, approval and checks afterwards. It uses the `PATH` of your shell, as `--check --host here` does. Setup takes
admission itself, so do not run it under `qk admit`.

It refuses one case, whatever you approve: a Homebrew step that would replace the Python that runs setup, since every
Queuekeeper process on this Mac may run from it too. The plan names it as a conflict. Run setup for this Mac from
another one, or run the `brew upgrade` that the message gives while no Queuekeeper command or queue worker runs here. A
`command` or `script` step can also replace that Python or Homebrew itself, and nothing can tell beforehand, so read such
a step before you approve it.

#### Bringing a tool to the same version on every Mac

Setup skips a tool that passes its check, so a Mac can keep an older version that is still allowed. This command
compares the declared tools on this Mac and each Mac of the farm that takes work:

```sh
qk remote setup --upgrade                                      # show what differs, and what upgrading would change
qk remote setup --upgrade --toolchain book-tools --rev COMMIT --allow-shared-changes   # upgrade those tools
```

By itself it upgrades nothing, though Homebrew fetches its package descriptions afresh on each Mac. For each tool that
differs it lists, Mac by Mac, the packages Homebrew would upgrade, shared libraries included, with both versions, and
the installed packages that use them. It ends with the command that upgrades them. That command shows the list again, then
upgrades one Mac after another as an [install](#declared-toolchains) does, with the same downloads beforehand, exclusive
admission and [checks afterwards](#shared-host-installer-safety). It installs no other tool, and stops at the first
Mac where something fails.

It compares only Macs that pass the toolchain's check, and only tools whose check gives a version, with `atLeast` or
`version`. It names the rest.

**It cannot always make the versions equal.** Homebrew installs only its current version, so a tool can move forward on
every Mac, but not to a version you choose. The command says why, leaves that tool alone on every Mac and exits 1 when:

- a Mac already has a version that Homebrew no longer installs, or a pinned package;
- Homebrew's current version differs between the Macs;
- the tool does not come from Homebrew, or its step needs the owner;
- setup would refuse the step: it conflicts with another toolchain, or replaces the Python that runs setup;
- another copy, such as one installed by hand in `~/.local/bin`, comes before Homebrew's on the toolchain's search path,
  so that it would still run after the upgrade. The command names both copies. Remove or rename the one in the way, or add
  Homebrew's directory to the toolchain's `paths`.

After each upgrade it checks again which copy runs, and fails if it is not Homebrew's.

#### Downloading before the Mac is held

An install can replace a compiler under a running build, so setup holds the whole Mac for it. A download cannot, so
setup does it beforehand, without admission:

| Step | What setup does before it holds the Mac |
| --- | --- |
| `brew`, `brew-cask` | Runs `brew fetch` for each package that Homebrew says it would install or upgrade, dependencies included. |
| `download` | Fetches the archive into a private folder beside the destination and checks its SHA-256 digest. |
| `command` with `fetch` | Runs the `fetch` command. |
| `command` without `fetch`, `script` | Nothing. Whatever the step downloads, it downloads while setup holds the Mac. |

If a download fails, or all of them together take longer than 90 minutes, setup exits 1. It has then installed
nothing and never held the Mac. Setup fetches only for steps that it will install: not for a tool that passes its
check, nor for a step that needs the owner or an approval you have not given.

Other work runs between the download and the install, so setup checks everything again once it holds the Mac. It
refuses a Homebrew step that would now install another version than was fetched. Run setup again to fetch that one.

**Give a `command` step that downloads much a `fetch`.** It is an argv like `install`, runs from the home folder with
the toolchain's paths, and needs `--allow-shared-changes` as the step itself does. It must only download, to a place
that `install` then reads, and install nothing. It must also be safe to repeat, since setup runs it again if the
install did not go through. For example, Android's `sdkmanager` downloads and installs in one step. Let it install into
an SDK folder that nothing uses, then copy the package from there. Copy under another name and rename it last, so that
an interrupted copy does not pass `verify`:

```json
"android-ndk": {
  "provider": "command", "after": ["android-licenses"],
  "fetch": ["sh", "-c", "mkdir -p Library/Caches/android-fetch && cp -R Library/Android/sdk/licenses Library/Caches/android-fetch/ && sdkmanager --sdk_root=\"$HOME/Library/Caches/android-fetch\" --install 'ndk;29.0.14206865'"],
  "install": ["sh", "-c", "cd Library/Android/sdk && mkdir -p ndk && rm -rf ndk/.partial && ditto \"$HOME/Library/Caches/android-fetch/ndk/29.0.14206865\" ndk/.partial && mv ndk/.partial ndk/29.0.14206865"],
  "verify": {"path": "~/Library/Android/sdk/ndk/29.0.14206865"}
}
```

Setup fetches before it installs anything, so a `fetch` may run while a tool named in `after` is still missing. If the
command then fails, setup runs it again once that tool is installed, while it holds the Mac, and says so. The same goes
for a Homebrew package that Homebrew does not know yet, and a download whose parent folder does not exist yet. To keep
such a download out of the hold, declare the tool it needs in a toolchain of its own and set that up first.

After each `fetch` command, setup checks the tools of the Mac's projects as it does [after an
install](#shared-host-installer-safety), and stops if the command broke one.

#### Shared-host installer safety

A Homebrew installation can upgrade a shared library and so break a tool that another project uses, even
one no project declares. Setup finds out beforehand what a step would change, and checks afterwards what
it broke:

| Step | What setup does |
| --- | --- |
| `brew`, `brew-cask` that upgrades nothing installed | Runs it. |
| `brew`, `brew-cask` that upgrades installed packages | Needs `--allow-shared-changes`. The plan names each package with both versions, and the installed packages that use it. |
| `command`, `script` | Needs `--allow-shared-changes`, since what it changes cannot be known beforehand. That covers a command's `fetch`. |
| `download` | Runs it. It adds one directory and replaces nothing. |
| A download into a directory that another declared toolchain uses for a different download | Refuses it. Give it a directory of its own. |
| A tool that another declared toolchain needs at another version, under the same command and with the same `paths` | Refuses it. Keep the versions apart with a download and `paths`. |

The flag approves what the plan shows, so read the plan first. When a step needs the flag, the plan's last
line, the command to run, includes it. Setup asks Homebrew again right before each step, and without the
flag it refuses a step that would upgrade something, whatever the plan said earlier. A step for a tool
that already passes does not run and needs no flag. Neither does one with owner actions, which you run
yourself.

Before the first installation and after each one, setup checks every toolchain the Mac's projects have
landed, each with its own search directories, and Queuekeeper's own tools. After an upgrade it also checks
that the installed packages that use what was upgraded still find their libraries. If something that worked
before no longer does, setup stops there and exits 1. It names what broke, with its version before and
after, and the packages the step upgraded, and prints the `qk farm pause` command that keeps work off that
Mac until you repair it. It undoes nothing and pauses nothing itself. Homebrew keeps the versions it
replaced, since setup turns its cleanup off.

What the projects need comes from landed `main` only: that of each project the sending Mac has a checkout
of, and of the other checkouts beneath the receiving Mac's checkout directory (`QUEUEKEEPER_CHECKOUTS_DIR`,
normally `~/Development`). The plan names the projects the sending Mac knew. Landing on a project's `main`
counts as the review of its read-only checks, so setup runs them on that Mac, but none that only a branch
declares. If one of these configurations cannot be read, nothing checks
that project's tools: the plan names it, and every step except a download then needs the flag.

#### Python imports

A declared toolchain can check imports using the Python interpreter found on its effective
executable path, or an absolute or `~/` interpreter path. Each module name must be a dotted
Python module name, such as `xml.etree`. Every import must succeed. A failure names the selected
interpreter and the failing module so the owner can make that module available to that
interpreter. These checks install no packages. As with verification commands, declare only
imports suitable for read-only host checks.

For example, declare this toolchain in `queuekeeper.json`:

```json
{
  "toolchains": {
    "python-tools": {
      "tools": {
        "python-modules": {"verify": {"python": "python3", "imports": ["json", "xml.etree"]}}
      }
    }
  },
  "labels": ["python-tools"]
}
```

Then check the committed declaration on the receiving Mac:

```sh
qk remote setup --check --toolchain python-tools --host NAME
```

Admitted work requiring the `python-tools` label uses the same checks. If you need to
explicitly install a Homebrew formula, run a separate command such as
`qk remote setup python --host NAME`, then repeat the declared check.

#### Selecting a project's Python environment

A project's gate can create a virtual environment and name its interpreter itself. A command someone types
does not know of it: `qk admit -- python3 probe.py` runs the first `python3` on the `PATH`, which may lack the
project's packages. To let such a command select the environment, declare its `bin` folder as a toolchain:

```json
{
  "toolchains": {
    "validation-python": {
      "paths": ["~/Library/Caches/MyApp/gate/tools-venv/bin"],
      "tools": {
        "validation-modules": {
          "verify": {"python": "~/Library/Caches/MyApp/gate/tools-venv/bin/python3", "imports": ["PIL.Image"]}
        }
      }
    }
  }
}
```

```sh
qk admit --label validation-python -- python3 probe.py
```

The bare `python3` is then the environment's, on whichever Mac runs the command. A Mac that has no such environment, or
one without the module, is passed over. If no Mac has it, the command does not run. Give each environment a
toolchain of its own, since a project may have several.

- **Name the interpreter by its path in `verify`**, as here. With a bare `python3`, a Mac without the environment
  would check the next `python3` on its `PATH`, and pass if that one happens to have the module.
- **Keep the environment outside the checkout**, at one path on every Mac: `paths` must be absolute or start with
  `~/`. `qk admit` does not run the `provision` lane, so run `qk run provision` first on a Mac that has never run a
  lane of the project.
- **Leave the label out of the project's top-level `labels`, and of every lane's when the `provision` lane creates the
  environment.** The tools are checked before that lane runs, so a new Mac would be refused before it could create it.
- **Tell your agents**, in the project's own instructions outside the block `qk agents setup` writes. Name the label
  and what it is for, for example: "Run a one-off script that imports the validation tools with
  `qk admit --label validation-python -- python3 SCRIPT`, never with another Python that happens to have Pillow."

**A missing module or the wrong interpreter?** A `ModuleNotFoundError` does not say which interpreter ran. The check
does: it names the interpreter it used and the import that failed. Run
`qk remote setup --check --toolchain validation-python --host here`. If it passes, the command ran under another Python:
add the label. If it fails, the environment is missing or out of date: provision it again. Without a
declared toolchain, print `sys.executable` from the script and compare it with the interpreter the project's gate names.

#### Simulator runtimes

```sh
qk remote setup --runtimes [--check]
```

Run it at setup and whenever either Mac gains a runtime. The Apple plugin adds `--runtimes`, which
a project without that plugin does not have. It makes the Macs hold the same runtimes of this Mac's
Xcode:

- A runtime on one Mac only that nothing uses or keeps (no pin, no device record and
  [neither Mac's settings](#keeping-a-simulator-runtime) name it) is deleted there. One that is used or kept is downloaded from Apple, by its build, on the Mac that lacks it.
- When Apple no longer offers a build, as for an old beta, the download fails and the Macs still
  differ. Move what uses that runtime to one both Macs have, then run the command again.
- It deletes nothing while any simulator runs on that Mac, since that can crash them all, and
  exits 1 naming them. Run it again once none runs.
- It refuses a download that would leave less than 40 GiB free.
- It exits 0 only when the runtimes match. A runtime is about 8 GB, so run it in the background;
  its last line is the outcome. A download on the other Mac [goes on if the connection
  drops](#when-the-connection-drops-during-setup).

`qk doctor` downloads no runtime. It reports a difference as an error, and lists each missing runtime
with its size and this command in `runtimesMissing`. It does delete a runtime that only one Mac has and
nothing uses. `qk remote setup --runtimes --check` lists what would be downloaded or deleted, with
sizes, and changes nothing.

#### Keeping a simulator runtime

A runtime belongs to the whole Mac, so a plugin that pins one build protects it only from the projects that list
that plugin. To keep a build whichever project cleans up, name it in the Mac's own settings:

```sh
qk farm keep-runtime here 24B5110a --reason "Qualified for the VoiceOver tests"
qk farm keep-runtime NAME 24B5110a --reason WHY   # the same on a Mac of the farm
qk farm keep-runtime here                         # list what this Mac keeps
qk farm keep-runtime here 24B5110a --off          # no longer keep it
```

The build is the one `xcrun simctl runtime list` shows. The command writes `keepRuntimes`, each build with its reason, to
that Mac's [`mac-settings.json`](#what-a-mac-takes), and needs no project.

- `qk disk --delete`, `qk remote setup --runtimes` and `qk doctor` then never delete that build there, and say why.
- **On another Mac**, its own settings protect its copy, read there just before a deletion. The settings and
  the plugin pins of the Mac you run the command on protect it too. To protect a build on two Macs whichever of them
  runs the command, name it on both.
- A kept build counts as used: when only one Mac has it, `qk remote setup --runtimes` downloads it on the other.
- **Settings that cannot be read, or are malformed, stop every deletion of a runtime** on that Mac, and the
  message names the file. `qk remote setup --runtimes` then changes neither Mac.
- A Mac whose Queuekeeper is older than this setting does not read it when the command runs there.
- It does not stop `xcrun simctl runtime delete` or Xcode's own settings.

#### Private sources

Project commits reach another Mac over SSH with no GitHub credential. Fetching private toolkit
code or private Swift package dependencies over HTTPS still needs one, and git's keychain helper
cannot read the keychain over SSH. Create a fine-grained GitHub token with read-only Contents
permission on the private repositories, and write it on the other Mac without leaving it in the
shell's history:

```sh
read -rs "token?Token: "; echo
(umask 077; printf 'https://USER:%s@github.com\n' "$token" > ~/Development/queuekeeper-farm/git-credentials)
unset token
```

Each run's git reads that file through the store helper alone; your own git configuration there
is unchanged. Renew the token before it expires. Never put a token in a package manifest, URL or
committed configuration.

#### When macOS renames a Mac

macOS renames a Mac whose `.local` name another machine claims, adding or raising a `-N` suffix,
and the old name stops resolving. When a name does not resolve or answers with another host key,
Queuekeeper searches the Macs Bonjour lists for the one presenting the host key `known_hosts`
holds, uses it if exactly one does, and says so on a line of its own. A search that finds no Mac
presenting the key says nothing, and the failure is reported in ssh's words alone. `qk doctor`
reports the rename until you fix it: put the new name in `HostName` and the old one in
`HostKeyAlias`, so a later rename needs only a new `HostName`. `sudo scutil --set LocalHostName
NAME` on that Mac, with a name nobody else will claim, makes renames rarer.

### Which Mac runs a lane

Every lane, a short check as much as a gate, is placed among the farm's Macs, this one included.
Queuekeeper decides, not the agent: don't ask anyone which Mac to use.

Each Mac is read for what its own admission would admit now. Of the Macs with room, the one with
the most *headroom*, its CPU limit less its CPU's busy share, takes the work. A Mac 40% busy
against a limit of 90% has 50 points; against a limit of 70%, 30.

- **Each Mac's limit is its own.** Because your Mac's limit is 70% and an added Mac's is 90%, the
  added Mac takes the work at equal load. Change a Mac's `busyLimit` to load it more or less.
- **Ties** go by the farm's order, with this Mac after the listed Macs.
- **Room** means a free slot, the CPU under its limit (or nothing admitted running there), and no
  whole-host gate or exclusive work running or waiting ahead.
- **No Mac with room**: the lane waits in this Mac's queue and is offered again, every 15 seconds
  at first and at most every two minutes, and runs on whichever Mac admits it first. A lane no
  Mac admits within 90 minutes ends with exit 75.
- **A Mac that cannot be reached** when a request begins does not decide where it runs. The request
  waits in this Mac's queue, keeps its place, and is offered to that Mac again within 30 to 60 seconds
  until a probe reaches it. A whole-host gate that is already running is never moved. Work that names
  a path of this Mac's alone (such as `/private/tmp`), `--here` and lanes that stay on this Mac are not
  offered at all.
- **Exclusive work** sent to another Mac waits up to 15 minutes for a moment it can start at once
  before it joins that Mac's queue, so that Mac keeps taking other work meanwhile.
- **A gate** that runs its own suites side by side says `"wholeHost": true` and holds a whole Mac, or
  `"width": N` when it uses N slots' worth, and holds only those N of the Mac's guaranteed slots.

A placement line says where a lane went and why, for example
`queuekeeper: trying LANE on this Mac: this Mac has the most headroom ...`, and a refusal names
its cause and where the Mac sets that limit.

Even a short gate shares this admission policy. A lane's `timeout` bounds its work after
admission. If the admission wait expires first, the command has not started. The merge queue
handles that attempt under its [no-verdict retry rules](#no-verdict-is-not-a-failure). While the
gate is waiting, `qk queue status` shows its current blocker. For past waits, use the
[admission wait breakdown](#who-holds-and-who-waits).

**Lanes that stay on this Mac:**

- `qk run provision`, which prepares the checkout in hand. `qk remote run provision` explicitly
  prepares a checkout on another Mac.
- a lane that says `"here": "REASON"`, such as one needing a physical device or this Mac's GPU
  (the reason is required);
- a `self` lane, and the `qk admit` commands its script runs, since its parts share build
  products;
- a group, when it or one of its lanes says `here`;
- `qk run --here`, `qk admit --here`, `--serial`, and work nested inside an admission.

The receipt's `hereBecause` says why a run stayed. Simulator and background UI lanes go to
other Macs like the rest; a lane whose test counts differ on another Mac has a defect to fix, not
a reason to stay. The old lane setting `"buildHost"` is refused.

To see where a gate would go without running one:

```sh
qk queue placement [LANE] [--json]   # each Mac's capacity now, and why it would or would not start the gate
qk queue placement LANE --worktree   # the same, by this checkout's uncommitted queuekeeper.json
qk queue placement LANE --ref REF    # the same, by the queuekeeper.json at REF, such as a branch
qk admissions usage                  # how busy each Mac has been, and why work ran here
```

A reading is a snapshot; the Mac checks admission again when the lane starts. By default
`qk queue placement` reads the lane from `origin/main`, as the queue does, and says so when the
working tree changes the lane's placement (its `labels`, `resource`, `wholeHost`,
`unlockedScreen`, `foreground`, `model` or `here`). To check such a change before it lands, run
it with `--worktree` or `--ref`. The first line names the file it read and the labels the lane
needs; `--json` gives them as `source` (`main`, `worktree` or `ref`), `config` and `labels`.
Unless the lane stays on this Mac, each paused Mac is named with who paused it, why and when
(`paused` in `--json`).

### What a Mac takes

A Mac's own settings say which kinds of work it takes and which labels it has; a lane says which
labels it needs. No lane names a Mac, and no Mac names a lane. The settings are
`~/Library/Application Support/queuekeeper/mac-settings.json` on that Mac:

```json
{
  "takes": {"wholeHost": false, "foreground": true},
  "labels": ["unity-license", "apple-m5-max"],
  "excludes": {"projects": {"example": "Kept free for class"}},
  "keepRuntimes": {"24B5110a": "Qualified for the VoiceOver tests"}
}
```

- **Kinds.** `takes` may set `wholeHost`, `exclusive`, `model` and `foreground`. Left out, a Mac
  takes whole-host gates, exclusive work and model runs, and no foreground work. A workstation
  that says `"wholeHost": false` runs no project's gate.
- **Labels** are lowercase words joined by hyphens, such as a license or a chip. A lane lists
  what it needs in `"labels"` and runs only on a Mac that has every one. A label that names one of the
  project's [declared toolchains](#declared-toolchains) is the exception: a check of the tools meets it, and the
  Mac's settings are not read for it. A group needs its lanes'
  labels as well as its own. A lane whose results hold only on one chip, such as one that compares
  rendered images byte for byte, needs a label naming it, such as `apple-m5-max`.
  An automatically dispatched lane checks its labels again on the receiving Mac. A nested
  `qk run` checks its own lane's labels even when it inherits admission.

  A top-level `"labels"` in `queuekeeper.json` is the default of the whole project: every admitted
  lane and group, every `qk admit` and every bare runner such as `qk unittest` started in the
  project needs those labels, which covers a command no lane selects, such as a render or a script
  run by hand. A lane's own `"labels"` and a `--label` on the command add to the project's, and
  never remove them. A self lane is not placed and takes none. A project without it places as
  before. Where the admission line explains placement it says the labels come from the project:
  ``placed for the project's labels: `quarto` ``.

  Put a declared toolchain's name on every lane that needs the tools; a gate inherits it from its members.
  Keep labels in a Mac's settings for what no check can prove, such as a license.
- **Excluding.** `qk farm exclude NAME --project PROJECT --reason WHY` keeps a project's work off a Mac, and
  `--toolchain LABEL` the work that needs a declared toolchain, whatever the checks say. `--lane PROJECT/LANE` keeps
  off one lane and each group that runs it. It writes `excludes` in
  that Mac's settings; `--off` in place of `--reason` removes it, and `here` names this Mac. A run that passes the
  Mac by says the reason, and so does `qk queue placement LANE`. `qk remote run` and `qk remote admit`, which name the
  Mac, still run there. A lane that needs isolation ignores exclusions: its Mac's registered environments decide.
- **Keeping runtimes.** `keepRuntimes` names simulator runtimes that no cleanup may delete there
  ([Keeping a simulator runtime](#keeping-a-simulator-runtime)).
- **Foreground.** A Mac marked `"foreground": true` lends its screen to foreground lanes without
  a window agreed beforehand. `qk farm foreground NAME` writes the mark, `--off` removes it, and
  `qk farm foreground here` marks this Mac. While no reachable Mac takes it, a foreground lane is
  refused, naming the command that fixes it.
- **Declining.** A Mac that declines a lane is not offered it and gives it no place in its queue,
  and the placement line says why, for example
  `studio lacks the label unity-license that the work needs`. When no Mac takes the lane, nothing
  runs and it exits 78, naming each Mac's reason. The merge queue counts it as a run without a verdict.

`qk admissions limits` prints what a Mac takes, its labels and the file's path. `qk admissions usage`
prints the same of every Mac beside its capacity, with the keys it passes over and where foreground
lanes go, and `qk doctor` warns of a lane no Mac takes, naming what it needs and each Mac's reason.
Doctor reads the lanes from the working tree's `queuekeeper.json`, so it checks a lane change
before it lands, as `qk queue placement LANE --worktree` does. A
Mac that cannot be read is unknown in both, never one that lacks. Doctor reads the Macs at once,
and only when some lane needs something a Mac may decline; one that does not answer within 10
seconds, such as one asleep, is unknown. Edit the file by hand. An unknown key is reported as `ignored:`; a file that is not JSON, or a known key of the
wrong type, stops placement on that Mac rather than guess.

### Commands and where they run

```sh
qk run LANE [-- ARGUMENTS]               # the Mac with room and the most headroom
qk run --here LANE                       # this Mac, for products the session uses here
qk run --offload-only LANE               # another Mac if one can start it now, never here
qk run --offload-wait LANE               # wait for admission on another Mac, never here
qk admit -- COMMAND                      # any other heavy command, placed as a lane is
qk admit --here -- COMMAND               # this Mac, for a build whose output the session uses here
qk remote run LANE [--host NAME]         # a lane, on another Mac
qk remote admit [--timeout SECONDS] -- COMMAND  # in the root of a checkout on another Mac
qk remote passed LANE [--commit REV]     # exit 0 if the whole lane passed at exactly that commit
```

- **`--here`** is for work that belongs on this Mac. [Keeping work on this Mac](#keeping-work-on-this-mac)
  says when that is, and what to do instead.
- **`--offload-only`** is for a caller that holds admission here already. It exits 75 when no
  other Mac is configured, reachable or free, so the caller runs the lane itself, and 78 when
  another Mac is misconfigured.
- **`--offload-wait`** waits for another Mac to admit the lane. The merge queue uses it for a
  newer bisect half or stacked gate whose companion gates here. With several eligible Macs, it
  retries the offer while they are busy. It exits 75 when none is configured or reachable, or the
  admission wait expires.
- **`qk admit` stays here**, saying why, when another Mac could not run the command as it runs
  here: its directory is outside the checkout or ignored by Git; its arguments name a path only
  this Mac has (this checkout's absolute path, `/tmp`, a scratchpad, anything under `~`, an
  existing ignored file such as a scratch script, a physical device, or with the Apple plugin a pool
  simulator); the environment sets a `TEST_RUNNER_` variable, or, with the Apple plugin, `DEVELOPER_DIR`; or the command
  is `qk android cargo` and the environment sets a variable that `android.cargo.pass` names. System paths
  such as `/usr` and `/opt/homebrew` do not count. Bare runners such as `qk unittest` in a
  project without `scripts/qk` use the dispatched toolkit on the receiving Mac. Their own
  arguments still follow the same path rules. For a direct `python3 -c` command, path checks read
  the source's string and bytes literals; pathlib's `/` operators and variable names are not paths.
  A literal host-only path in the source or a separate argument still keeps the command here.
- **A runner started by hand takes the placement of the lanes that select its tests.** When
  `qk unittest` or another bare runner reads which tests its discovery reaches (the way `qk doctor`
  reads a lane's selection, from each lane's command and `testLanes.selects`), it gives the admission
  the `labels` of every lane that selects any of them, and `--here` when one of them has `here`. It
  says why first: ``qk unittest stays here: the `code` lane, which selects `tools/tests/`, runs here
  (REASON)``. A runner started by hand needs no setting for this. Here means the Mac the session is on,
  as for a lane. Where the lanes disagree, the strictest placement wins (here if any says so, and every
  label) and the line names the lanes that ask for less. No selecting lane, a lane whose selection is
  not read, or a runner option that narrows the selection beyond what is read, leaves the placement as
  it was. A command that no lane selects needs `qk admit --label` when only some Macs can run it.
- **Redirected standard input.** `qk admit` keeps commands fed by a pipe, a here-document or an
  input file on this Mac and passes that input to the command. So it does for a socket that has
  input or is still open, since its sender may yet write to it: some programs, agents' shells among
  them, give the commands they start such a socket and never write. Add `</dev/null` to let another
  Mac run a command that reads no input. Closed input, `/dev/null` and a socket that ended with
  nothing sent allow offloading. A command explicitly sent with `qk remote admit` gets no caller
  input. To use a file on the other Mac, include it in the checkout and redirect from it inside the
  command.
  For an example that copies files to an SDK outside the checkout, see
  [Copy accepted SDK licenses to a build Mac](../plugins/android/src/queuekeeper_android/README.md#copy-accepted-sdk-licenses-to-a-build-mac).
- **A named checkout.** `qk remote run LANE --checkout-slot N` (0 to 3) runs in that checkout and
  no other, for a check that depends on its path or warm products. It waits for that checkout,
  up to `--checkout-wait SECONDS` (default 5400), and exits 75 having run nothing if it runs out.
- **A leading `qk`.** In `qk remote admit -- qk timing runs LANE`, the other Mac runs the bare word `qk` as the
  Queuekeeper toolkit sent with the command, in the project's checkout there, as a lane's bare `qk` runs. The Mac needs
  no `qk` on its PATH; `qk doctor` notes one that has none, and `python3 tools/install-checkout.py` run in its
  Queuekeeper checkout puts one there for commands typed on it.
- **`qk remote admit --timeout SECONDS`** bounds the wait for admission on the receiving Mac
  (default 5400). It starts after the checkout and provisioning steps. If admission times out,
  the command exits 75 without running. Use `--time-limit SECONDS` to bound the command once it
  starts, and `--checkout-wait SECONDS` with `--checkout-slot N` to bound the wait for that checkout.
- `qk remote` always means another Mac: the first in the farm that takes work now, or the one
  `--host` names by farm name or SSH destination. It takes no slot here.

#### Keeping work on this Mac

Avoid `--here` where you can. Work with it can only wait for this Mac, even while another is free,
and it lengthens the wait of everything else that runs here. From December 24 to 27, 2026, one Mac
admitted about 950 commands and lanes with `--here`. They waited a median of about 12 minutes, and
about half of them then ran for less than a minute.

**Use it** when the work belongs on this Mac:

- the session uses the products here afterwards: build output, DerivedData, a result bundle, an app
  it opens;
- the command works on large local files, such as the next step after a build that left gigabytes here.

**Otherwise, take away the reason:**

| Why it seems to need this Mac | What to do instead |
|---|---|
| Another Mac lacks a tool | Declare the tool in `toolchains` ([Declared toolchains](#declared-toolchains)) |
| It needs a Python environment that the project sets up outside the checkout | Declare the environment as a toolchain and use its label ([Selecting a project's Python environment](#selecting-a-projects-python-environment)) |
| Its dependencies are installed in the checkout | Give the project a `provision` lane, which runs before a lane on the Mac that takes it. It does not run before `qk admit`, so make the work a lane or let the command install them |
| The work is not committed | Nothing: a snapshot is sent, with new files that Git does not ignore |
| It writes small results | Nothing, if Git does not ignore them: `qk admit` applies them here. If you change one of the same files meanwhile, they are [kept as a patch](#how-the-code-gets-there) and it exits 73. A lane writes its results to `QUEUEKEEPER_RESULTS_DIR` |
| It runs a scratch script | If the script only wraps a project command, run that command from a worktree, with loops and log redirection outside `qk admit`. Otherwise keep the script in the checkout, as a file Git does not ignore, and name it by its relative path. It is sent with the command. Use no path of this Mac inside it, which `qk` does not check, and leave it out of your commits |
| It names the checkout's absolute path | Use a path relative to the current directory |
| It needs a variable of this shell | Put it in the command, as in `qk admit -- env NAME=VALUE COMMAND`. Pass it to a lane as an argument after `--` |
| It repeats tests that a lane runs | `qk run LANE -- FILTER` |
| The other Mac is slow or busy | Nothing: placement weighs that for each request |

**For a lane**, the same applies to `here` in `queuekeeper.json`. A physical device, or a measurement
tied to this Mac's hardware, is a good reason. Let any other reason say what would let the lane move,
such as `"here": "Needs ImageMagick, which toolchains does not declare yet"`.

### How the code gets there

The exact commit is pushed over SSH straight to the other Mac; nothing goes through the Git host.
With uncommitted changes, Queuekeeper sends a snapshot commit of the working tree instead,
leaving your branch, index and HEAD untouched. Ignored files stay behind, so ignore large files
another Mac does not need. Queuekeeper's own code goes the same way.

**A snapshot's result is no commit's pass.** `qk run` says so as it sends one, naming the changed
files, and `qk remote passed` never counts it. Commit and run again for a pass that counts.

**A run on this Mac reads your checkout's live files.** Unlike a run sent to another Mac, it takes
no snapshot, so keep the checkout still while it runs, and start other work in another worktree.
Queuekeeper reads the checkout's commit and tracked changes as the lane's command starts, and again
when the run, or each lane of a group, ends:

- **The checkout moved to another commit**, as after `git switch`: the run is unmeasured (exit 3),
  since it read some of each commit. The message and the receipt's `checkoutMoved` name both
  commits, and the run is never kept as either commit's pass or test count. A group says so as
  soon as one of its lanes ends.
  Commit before a run starts or after it reports, or work in another worktree; the rule `qk agents setup`
  writes says so ([Tell your agents](#tell-your-agents)). Only a run in the checkout itself is affected:
  a run on another Mac, or in a worktree of what was sent, does not read it.
- **Tracked files changed at the same commit**, as after `git checkout other -- FILE` or a build
  that rewrites a tracked file: the run keeps its verdict, which is what it read, but is no
  commit's pass. The message and the receipt's `checkoutChanged` name the files that changed during the run, not
  uncommitted changes the run started with; a change made and then undone is named.
- **The checkout moved while the run waited for a slot**: the run reads the new commit, says so,
  and its receipt names the commit it read.

Untracked files are not compared, since a lane's own outputs land there.

Each Mac keeps four checkouts per project, under `~/Development/queuekeeper-farm`, and a run takes
the free one closest to its commit, so builds stay warm. For a named lane or an explicit
`qk remote admit`, the project's `provision` lane runs first in that checkout if one is defined.
Ordinary `qk admit -- COMMAND` runs the requested command alone, including when it goes to another
Mac or falls back to a temporary local checkout. A checkout a run left with changes is passed over
and kept for inspection; the message names the files and the command that removes it.

That checkout gets the `origin` of the checkout you send from, so a command can fetch there. An account or
token in its URL is left out: the other Mac uses its own credentials. If your `origin` is a path on this
Mac, as in a clone of a local checkout, the other Mac's checkout gets none, and Queuekeeper says so; run
a command that fetches with `qk admit --here`. Projects are told apart there by folder name, so when
another project of the same name was sent first, yours is not taken: `qk run` and `qk admit` run it on
this Mac, and `qk remote` says to use `--here` or a folder with another name. These checkouts stay, also
for a clone you have deleted; [`qk disk`](#taking-the-inventory) on that Mac lists them, and removes none.

A waiting whole-host lane keeps its arrival in another Mac's heavy queue even when its project
has no usable free checkout. While it cannot claim a checkout, requests already holding checkouts
can proceed through heavy admission. As a checkout frees, the lane resumes its heavy priority, and
later remote claims leave a usable checkout for it. Its provision and work use the same checkout.
`qk admissions now` reports when a remote whole-host place is waiting for a usable checkout.
An explicit `--checkout-slot` may wait for an earlier whole-host lane's checkout reservation.
All participating Queuekeeper revisions need the coordinated checkout protocol for this behavior.

**Environment variables do not travel.** Another Mac runs work in its own login shell's
environment. Pass lane settings as arguments after `--`, such as
`qk run purchases -- --runtime ID`, and confirm them in the receipt. What a project's plugins
add to each command's environment is computed on the Mac running it. This lets a plugin supply
the path to its toolkit package from its checkout on that Mac. For commands sent to another Mac,
`QUEUEKEEPER_ROOT` names the Queuekeeper checkout selected for that run.
Give `qk admit` a variable in the command itself, as in `qk admit -- env NAME=VALUE COMMAND`. `qk android cargo`
stays on this Mac while the shell sets a variable that its `pass` setting names, and says which. `qk remote admit`
sends it all the same, and warns ([Cargo builds for Android](../plugins/android/src/queuekeeper_android/README.md#cargo-builds-for-android)). A value
supplied by a plugin takes precedence over the shell's value on either Mac.

A lane whose wrapper reads caller settings can list them by name in `queuekeeper.json`, for
example `"environmentInputs": ["PROJECT_SIM_RUNTIME"]`. After a remote attempt at the lane's
command, Queuekeeper warns about listed settings the sending shell set and the dispatch omitted.
The notice gives names only. For a lane group, put `environmentInputs` on each member that reads
the settings. Use a runner argument after `--` to supply a setting on another Mac.

The Apple plugin names caller-set `TEST_RUNNER_` variables after an applicable remote lane runs.
This covers lanes that invoke `xcodebuild test`, `xcodebuild test-without-building`, or
`qk apple simulator-tests` directly and lanes that declare `idioms`. The notice gives names only.
A value set explicitly by the lane's command remains part of that command.

**What comes back:**

- The output, streamed as it is written. The log and receipt land in
  `.build/queuekeeper/remote/LANE/` (`remote/admit/` for a command), a group's lanes' logs in
  `lanes/` beneath it.
- The exit status of the work there.
- For `qk admit` and `qk remote admit`, what the command changed in files Git does not ignore, as
  a patch applied to your working tree. Edits and commits you made meanwhile stay, and `qk` names
  them, since the command did not see them. If you changed one of the same files, a
  rebase is under way, or your branch no longer has the commit it was sent from, as after a switch,
  an amend or a rebase, the patch is not applied. The files named
  are read from the patch. Those that `git status` does not show here, such as a new file that Git
  ignores on this Mac, are applied and named on a line of their own. Nor is a patch applied when it
  changes other files than that Mac said, or holds two names that are one file on this Mac. One not applied
  is kept in `.build/queuekeeper/remote/unapplied/` and the command exits 73. Build
  products stay on the other Mac ([Keeping work on this Mac](#keeping-work-on-this-mac)).
- After a failed `qk admit` run on another Mac (including a bare `qk unittest` placed there), one
  line says where it ran and where its log is. The failure counts as one on this Mac would. When its
  output says an executable was not found (`FileNotFoundError: [Errno 2] No such file or directory: 'quarto'`,
  `command not found: quarto`, `quarto: command not found` or `env: quarto: No such file or directory`,
  naming one executable) and this Mac has that executable on its PATH, the other Mac is the one that
  lacks it: the run gives no verdict (`no verdict: MAC lacks `quarto``) and a command you started
  runs again on this Mac. A line then says how to let that Mac run it next time: which declared
  toolchain has the tool and its `--label`, or that none declares it yet. A queue worker's gate instead exits 78, as for a misconfigured Mac. Any
  other failure, and a missing executable this Mac lacks too, stands as the command's own failure.
- Simulator lanes run headless from that Mac's own simulator pool; only logs and receipts come
  back. Run the lane with `--here` to get a result bundle or device log here.

The receipt names both Macs' model, macOS and Xcode, and `ranOn` says where the lane ran.

#### Following a direct run on another Mac

For a long `qk run` or `qk remote run`, save both streams to a file of its own
(`qk run LANE > run.log 2>&1`) and read that file from another shell. The sending Mac writes
`remote: clock`, `remote: progress` and `remote: heartbeat` lines to stderr. The clock gives the
effective lane timeout and, for a direct `qk apple simulator-tests` command when known, its default XCTest
test allowance, or else the lane's declared `testAllowance`. Progress lines report stages the
lane logs, such as the device it started testing. A heartbeat comes about every five minutes during quiet output and reports whether
the log grew and how long ago the last recognized stage arrived.
Each passing whole run of a single lane records on the sending Mac its longest wait for a
progress line, from the log's first line to its last, by lane and receiving Mac. Once five such
runs are recorded, the clock names the slowest of the latest twenty, and a heartbeat whose wait
for the next progress line is longer says the lane may have stalled. `qk run --status` then shows
`receiver quiet past its slowest measured step` until the next progress line. This is a report:
nothing stops the lane. A run with arguments, a group, or a run whose connection dropped is
neither judged nor measured. `qk timing stale LANE` clears these measurements along with the
lane's baseline. Before a single lane's first
log line, its heartbeat can also say when the sender heard that the receiver was waiting or had
admitted the work. Admission can precede the first test. While the original connection is open,
the heartbeat can also relay a recently received elapsed-work observation for a single
whole lane, even when the receiver has too little timing history for a baseline. It gives the time
measured on the receiver, rounded down to 30 seconds, and how long ago the sender heard it.
It measures elapsed lane work only.
A parallel group's heartbeat names the
members whose starts have been reported and whose endings have yet to arrive, with the elapsed
time since each reported start. It also gives the number of members with reported endings
and the latest member's reported outcome and age. Recognized iPhone and iPad stages in a
running member's log also appear with the member, device kind, and time since the sending Mac
heard the report. The complete member logs come back after the group ends.

From another shell in the sending checkout, `qk run --status LANE` reads the latest observations
for live direct runs of that lane. Use `--run-id ID` with an ID from its output to select one
when runs overlap. The lookup reads local files only and leaves the run alone. For local
runs it shows the invocation's last reported phase. For remote runs it can also show the
last stage received from the matching dispatch, with the reported device kind when available. Once the
receiver has reported progress, a late report that it admitted the work leaves the progress shown;
an explicit wait or a fresh dispatch attempt still replaces it.

From the project checkout, `qk admissions now` shows which Mac is holding or waiting for
admission and why. `qk progress FOLDER` reads a runner's record when its output announced a
progress folder. For a direct lane without a runner record, follow the saved output. Once a
dispatch files its result, `.build/queuekeeper/remote/.dispatches/LANE/ID/` holds its own log
and receipt. The shorter `.build/queuekeeper/remote/LANE/` path can still show an earlier
dispatch while yours runs. Check the receipt's commit and arguments before using it as a
verdict.

**What a worktree keeps of each dispatch.** What stays under `.dispatches/LANE/` is decided by
each dispatch's state, never by its age or by how many there are:

- A dispatch that passed goes once a later dispatch of the same lane from the same worktree has
  filed its results as the latest, and the `qk` process that sent it has ended. While that
  process runs, it may still be reading its own results, so they stay until the next dispatch
  after it files. `.build/queuekeeper/remote/LANE/` keeps its own copy of the latest.
- A dispatch that failed, was stopped, was unmeasured, was lost on the way back, or only
  prepared stays until the worktree goes. So does one whose receipt cannot be read. These are
  what you diagnose, and removing the worktree removes them.

Each removal is named on standard error as it happens.

**Preserving selected qualification runs.** Set `QUEUEKEEPER_PRESERVE_REMOTE_RESULTS=1` in the
sending shell for each run whose receipt and returned results you need to archive:

```sh
QUEUEKEEPER_PRESERVE_REMOTE_RESULTS=1 python3 scripts/qk run settings-rendering-ipad
```

This marks that dispatch's private `.dispatches/LANE/ID/` directory with `.preserve-results`
before publishing its results. Later dispatches, including overlapping runs, leave it alone
even after its sender ends. The message names the preserved directory. Archive that directory,
including `source.json`; the shorter `remote/LANE/` path still follows the latest run.
After archiving, run `qk remote release-results LANE ID` from that worktree, using the lane and
dispatch ID in the preservation message. This deletes no results immediately; ordinary
state-based cleanup applies on the next dispatch of that lane. The command can be repeated.
Unset or `0` disables preservation; other values are refused before dispatch. No other run is selected unless you set
the variable for it too. This setting acts on returned results on the sending Mac; it does not
change placement, a run's verdict or eligibility as a commit's pass, or retention on the other
Mac. Raw simulator evidence remains with its owning project. Removing the worktree removes
preserved evidence too.

**Runs of a lane that overlap on this Mac.** When a second run of a lane starts from the same
checkout while another holds `.build/queuekeeper/LANE`, it keeps its log, receipt and results in
`.build/queuekeeper/.runs/LANE/TIME-PID/` and says so. The same rule keeps these by state, never
by age or count: a run's directory goes when its receipt says it passed, its process has ended,
and a later run of the lane has finished since. A run that failed, was unmeasured or never
started, one that is still running, and one whose receipt cannot be read stay until the
worktree goes. Each removal is named on standard error.

Once the sender has acknowledged a run's journal, a run without a device lease can continue on
the other Mac if your Mac sleeps or the connection drops. The sender reconnects to collect the
same run's result. This also applies to `qk remote admit --foreground` without a device lease.
Stopping a run here asks the other Mac to stop it, including on reconnection. That holds even if
the sender is killed before it can ask, as when a stopped task gets SIGKILL soon after SIGTERM: a
small process that `qk` starts beside each such run notices at once and asks instead. If the other
Mac can be reached, it is asked within 30 seconds of the sender's end. The run then ends as any
stopped run does, usually within seconds. One that still has not ended five minutes after it was
asked is killed, so the run is over about six minutes after the sender at the latest. If the other
Mac cannot be reached, the process keeps trying, at least every 45 seconds, for as long as the run
could last there. If that process ends too, as when this Mac restarts, the next dispatch or
merge queue worker started here asks. Neither your Mac's sleep nor a dropped connection counts as
the sender's end.

A run with a device lease, or whose journal was never acknowledged, stops when its connection
ends or the sender is silent past its bound. After a lost connection the sender keeps the devices marked in use
until the other Mac says that the run has ended. It asks for up to an hour of this Mac's waking time, or once if you
stop it. Without an answer it leaves the entries [uncertain](#restoring-releasing-and-recovering), for `qk devices recover`. A device-leased dispatch has a live withdrawal control
endpoint and keeps no journal for replay.

When a dispatch observes a stop and returns a result, `result.stopReason` records its first
observed stop request. A request may arrive while the run is already ending. If the receiver
or run process received a signal of unknown origin, the reason names that signal and says the
sender is unknown. The sender includes the reason in its result line, including after a
reconnection. If no result comes back, use the sender's SSH diagnostic and the unmeasured verdict.
When the sender cannot confirm that a journaled run ended, it reports an unknown remote status
and names the journal to look for.

**Reading an uncollected journal.** If the sender reports an unmeasured run and names a retained
journal, use the host and journal ID from that message to copy its frame file into a scratch
directory with room for the log and returned files. This reads a snapshot while leaving the
running or finished dispatch alone.

```sh
ssh HOST 'cat "$HOME/Development/queuekeeper-farm/dispatches/JOURNAL_ID/frames"' > dispatch.frames
grep '^R ' dispatch.frames
```

Check that the journal announcement (the `J ` line) names the expected ID. The terminal `R ` line
contains JSON. Compare its host, checkout and receipt's project revision and arguments with the
host and work originally sent. A matching terminal result gives the remote exit status and
whether the run was stopped or refused. An absent, incomplete or mismatched result gives no
verdict. This copy neither acknowledges the result nor requests a stop, and does not turn the
local unmeasured receipt into a pass.

If a lane this Mac takes finds the working tree changed since the commit was sent, it runs the
commit sent in a temporary worktree, saying so, and removes the worktree afterwards, so its
builds start cold.

### Unreachable and misconfigured Macs

Before sending anything, `qk run` checks that the Mac can be reached: its name resolves, its ssh
port answers within 3 seconds, and `ssh HOST true` finishes within 30.

- **Unreachable** is not a configuration problem. The lane goes to this Mac's queue at once, and a
  line says why. An offer that misses once, the first included, is retried within 30 seconds; only a second miss in a row counts
  the Mac unreachable.
- **Misconfigured** stops the lane for the owner, with exit 78 and the fix: a refused login or
  changed host key, a failing login shell, a different Xcode build, every checkout left changed, a
  failing `provision` lane. In the merge queue that is a run with no verdict.
- **Busy** is neither. A `provision` lane that got no admission there means only that: `qk remote run` and
  `qk remote admit` exit 75, having run nothing, and say what held the Mac. Try again later. A `provision` lane whose own
  command exits 75 has failed, as with any other status.
- **Lost after sending**: the run is unmeasured rather than run again here, since it may still be
  running there.

A failed connection reports what ssh said, when the run was sent and lost, and how long this Mac
slept in between. A Mac asleep runs no ssh, so a timeout this Mac slept through says nothing about
the other Mac; keep this Mac awake. ssh drops a connection after about two minutes of silence.

| ssh says | Meaning |
|---|---|
| `connect to host ADDRESS port 22: Operation timed out` | Nothing answered within 10 seconds |
| `Connection timed out during banner exchange` | The port answered, but no SSH banner came within 10 seconds |
| `Connection to ADDRESS port 22 timed out` (no banner line) | Silence for two minutes during key exchange or login |

`qk doctor` reports a refused login and leading addresses that do not answer as errors. It marks an
unreachable Mac as `unchecked`. When the project enables the Apple plugin, doctor also compares
the Macs' default Xcode, the Xcode at this Mac's developer directory, and its simulator runtimes.
It reports differences, deletes a runtime only one Mac has that nothing uses, and shuts down stale
pool simulators.
When the sender reports an Xcode version for a dispatch, the receiver must report the same
version and build at the selected developer directory before work can start. Doctor also keeps
each Mac's own Queuekeeper checkout current when it safely can.

### Asking whether a command runs on another Mac

A command Queuekeeper sent to another Mac finds `QUEUEKEEPER_DISPATCHED_FROM` in its environment,
holding the sending Mac's name. A command running where it started does not. Test only whether
the variable is set:

```sh
if [ -n "${QUEUEKEEPER_DISPATCHED_FROM:-}" ]; then
    echo "sent here by another Mac"
fi
```

Don't compare host names, user IDs or the variable's value: macOS renames a Mac whose name
another machine claims, and a check written for the old name then fails without saying why.

### One checkpoint of a project at a time

A checkpoint hold keeps a second workflow that takes the same project's hold from starting on any Mac
of the farm while one runs. The workflow takes the hold before a checkpoint starts and releases it
when the checkpoint ends:

```sh
qk checkpoint-hold take PROJECT --commit SHA --attempt ID --json   # before the checkpoint starts
qk checkpoint-hold release PROJECT --attempt ID --json             # when it ends, however it ends
qk checkpoint-hold status [PROJECT] [--json]                       # every Mac's copy of the holds
qk checkpoint-hold recover PROJECT --attempt ID [--unchecked REASON]
```

- **Take exits 0 with the hold, or 75 when another attempt holds it.** The refusal names that
  checkpoint's Mac, commit and current lane ("before its first lane" while it prepares), as its
  own Mac's checkpoint record gives them, and its attempt, process and start. In `--json`, `result`
  is `taken` or `held`, and `holder` has `mac`, `commit`, `attempt`, `pid`, `takenAt`, `process`
  and that Mac's `checkpoints` for the project. Exit 78 means a Mac refused the login or its copy
  cannot be read: the owner's to fix, and nothing was taken. Exit 2 is a mistaken command line.
- **Acquisition is atomic across the farm.** Every Mac keeps a copy of the holds beside its admission
  log (`checkpoint-holds.json`), changed under its own lock. A take writes the hold to every Mac in
  one order all Macs share, by hardware UUID, so two takes at once meet at the same Mac first and
  exactly one wins. A take that meets a live hold anywhere takes back what it wrote.
- **The release belongs to its attempt.** Give the same `--attempt` to take and release; without
  one, take makes an id and prints it. A release removes a hold only where that attempt holds it,
  so a stale or late release never frees another attempt's hold. Taking again with the same attempt
  is allowed. A release exits 0, or 75 when a Mac could not be reached.
- **The holder is a process.** The hold names the process that took it, by PID and start: by
  default the one that ran `qk checkpoint-hold`, or `--pid`. Keep that process running while the
  checkpoint runs. A hold whose process has ended, which its own Mac proves, is recovered by the
  next take, which says so.
- **An unreachable Mac** is passed over by a take, as `qk run` passes it over, and named under
  `unchecked`: once it answers again, a take there meets the hold on the others. A hold whose
  holder's Mac cannot be asked stays held, as a device reservation does. Once the owner knows that
  checkpoint has ended, `recover --unchecked REASON` removes it; `recover` never removes a hold
  whose holder runs.

Only two Macs that cannot reach each other at the same moment can both take a project's hold.
Neither Mac is special: a take works from any Mac of the farm, and a Mac whose `farm.json` lists
none of the others still meets the holds they write to it.

### Screen lock

Any Mac can lock, by hand or after idle time. Queuekeeper never assumes a screen's state: it reads
it on the Mac that runs a lane and records what it read, or `unknown`. `qk host screen` reads this
Mac's (`--remote` another's) and exits 0 unlocked, 1 locked or 2 unknown.

Most lanes run fine behind a lock. A lane whose tests need an unlocked screen, such as one that
reads its own windows through the accessibility API, says `"unlockedScreen": true`, and so does
every group that runs it. Such a lane:

- **runs only on a Mac whose screen reads unlocked.** Locked and unknown both count as no room,
  and the placement line says which Mac was locked.
- **waits while none is**, and is offered again like any waiting lane, instead of running
  unmeasured. A gate reads the screen again once admitted; if it locked meanwhile, the gate gives
  back its admission unstarted and waits again. The same attempt keeps its original arrival time
  when it asks for slots again. A lock detected during the slot wait also removes the pending request
  and restores its original position when unlocked. While ineligible it keeps no reserved place,
  so other eligible requests can proceed without preemption. A new attempt has a new place.
- **has the screen read and logged** as it starts (`queuekeeper: screen: STATE ...`), kept in its
  receipt as `screen`.
- **checks for a lock every 30 seconds while its commands run.** A confirmed lock stops the lane's
  supervised commands, including an active build step or group member. The lane ends unmeasured
  and releases its admission once cleanup is confirmed. The receipt keeps the reading that
  caused the stop as `screenAfter`, even if the screen unlocks during cleanup. If cleanup
  remains uncertain, the admission stays reserved for recovery and the receipt records
  `screenAtStop`. An unknown reading lets the command continue. When a lane ends unmeasured on
  its own, Queuekeeper reads the screen again for `screenAfter`.

When such a queue gate is first in line for slots on an unlocked Mac, the Mac desktop plugin
uses `caffeinate -d` to prevent idle display sleep there. This applies to any gate width and to
a retry with `--unlocked-screen`. It never wakes or unlocks the screen. You can still lock it by
hand. The assertion ends when the gate starts, loses its turn, stops waiting on that Mac or
can no longer confirm the screen is unlocked. A place held on another Mac and a hand-run lane
keep no display awake while waiting.

A group takes one admission on one Mac. Its screen requirement applies even when only headless
members are selected, including selection by [changed paths](#gate-lanes-chosen-by-changed-paths).
To run a headless member under its own requirements, call `qk run MEMBER` directly.

`"display": true` wakes the display and keeps it on, but unlocks nothing. A `"display": true`
lane whose tests can't measure behind a lock also says `"unlockedScreen": true`; one that can says
`"unlockedScreen": false`. `qk doctor` warns about a display lane that says neither.

While a `"display": true` lane runs, Queuekeeper reads whether the display is on every 10 seconds
(CoreGraphics' `CGDisplayIsAsleep` for the main display). When it goes off, the run says so, asks for
a second of user activity (`caffeinate -u -t 1`) to wake it, and asks again every 20 seconds. If the
display comes back, the run goes on; the receipt's `displayOff` lists each time it went off and came back,
and the closing lines repeat it. If it stays off for 120 seconds, Queuekeeper stops the lane, which can only end
unmeasured (exit 3, naming the display), and releases its admission. A display that cannot be read, such as when CoreGraphics or the WindowServer cannot be reached, lets the lane go on,
and so does an asleep reading while no one is logged in at the Mac's console: at the login window CoreGraphics reads
the display asleep even while it is on, and no wake request changes that. The run says once why it went on unwatched.
`caffeinate -d` prevents only idle display sleep, so a closed lid, a lock or a person's action still turns the
display off; why a display turned off during a run is not always known.

A lock that leaves a run unmeasured puts its next gate run on `qk run --unlocked-screen`, which
places it as if it declared `"unlockedScreen": true`. If the lane's tests need the screen, declare
that requirement so the first run uses it too. Queuekeeper cannot unlock a screen.

Use `qk queue status` to find the waiting round and `qk queue logs ID` to read its gate log. A line
saying the gate `gave back its admission, unstarted, and waits` means it reached the front of the
slot line and found the screen locked. A lock during the run appears in the lane's `screenAfter`
reading when cleanup is confirmed. Use `qk host screen` to check the screen now and
`qk admissions waits --kind screen` to see how often and how long each lane waited for a screen
over the reporting period. When a lane that does not say `unlockedScreen` ends unmeasured behind a
locked screen twice within 14 days, `qk queue doctor` notes that it may need `"unlockedScreen": true`
(or `false`, if its tests measure behind a lock).

### macOS Local Network privacy

macOS's Local Network privacy judges a connection by the process it holds responsible. A
session's queue worker inherits the session's permission, but once that session's app process
exits, as when the session is archived, every local-network connection the worker makes fails at
once with `No route to host`, while other sessions still reach the other Mac.

Local Network privacy covers only a network this Mac is attached to. Apple's note below counts
neither a VPN's interface nor what a router forwards, so Queuekeeper leaves out a farm Mac whose every
address it reaches that way, such as one [on another network](#a-farm-mac-on-another-network): a
worker with only such Macs keeps working, and one that is away is reported as away. It reads the route
from `ssh -G`, `route -n get` and `ifconfig`; where it cannot, as for a name that does not resolve or
a proxy, it treats the Mac as on the local network. Give a VPN Mac's alias its VPN address rather
than a name, so that the address still resolves while the VPN is down.

For a Mac on the local network, Queuekeeper detects this rather than reporting it as down:

- **The queue worker** checks before each round, and on finding itself cut off exits, holding
  nothing, with its entries back in the queue. The next `qk land`, `qk queue wait` or
  `qk queue resume` from a live session starts a worker that can connect. A session that finds
  the queue waiting with no worker runs `qk queue resume`.
- **A gate's lane** cut off this way runs nothing and exits 69, which the queue treats as no
  verdict without counting it toward a hold. A session's own `qk run` still falls back to this
  Mac.

The signed queue launcher avoids the problem: a LaunchAgent runs a signed app that macOS holds
responsible for the worker.

A framework build of Python can also need its own Local Network grant for local DNS, even when
started over SSH. In a controlled check on macOS 27.2, Homebrew Python's lookup of a `.local` name
raised the Python consent prompt: `mDNSResponder` identified the requester as `org.python.python`,
although the process-responsibility API identified `sshd-session`. The lookup failed with
`socket.gaierror` before the connection was made. SSH access and the foreground settings alone did
not cover that lookup.

When a workflow needs that Python's local-network access, the owner reviews the identified Python
entry in System Settings, Privacy & Security, Local Network and allows it once. Keep using that
interpreter installation, then verify the affected command in a fresh SSH session and a guarded
foreground run. Recheck after replacing or upgrading the interpreter; the prompt's display name
alone does not identify a particular installation. Queuekeeper never presses Allow or Don't Allow.
A prompt left open blocks foreground work, and a run that ends unsuccessfully with it over the
screen is unmeasured (exit 3).

For a controlled first-use check, macOS 27.2 adds a remove button for an app's Local Network entry.
Only the owner resets that entry, then reruns the affected operation. Removing it does not grant
access. [Apple's Local Network privacy note](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)
describes the reset and the operations, including local DNS lookups, that require access.

The [Apple plugin](../plugins/apple/src/queuekeeper_apple/README.md) keeps Xcode and simulator
runtimes alike across Macs.

### Keychains on another Mac

A keychain unlock reaches one Mac and only the login session it was made in. Unlocking your own
Mac does nothing for another, and an unlock made in Keychain Access or an earlier `ssh -t` session
does not reach a `qk remote` run, since every run is its own SSH login. So each run unlocks the
login keychain itself, from a password the owner gives once:

```sh
qk keychain keep-unlocked [--target MAC] [--identity NAME]
```

The owner runs it in their own Terminal, once for each farm Mac whose runs sign. On that Mac it
asks for the login password at its own prompt (three tries), keeps the one that works in
`~/Development/queuekeeper-farm/keychain-password`, readable only by the owner's account, and stops
the keychain locking on a timer or on sleep. It exits 0 when done, 1 when no password worked, and
2 when it refused, as on the wrong Mac, without a terminal, or before any `qk remote` run has set
up that Mac. Each `qk remote run` and `qk remote admit` then unlocks the keychain in its own
session. When the password stops working, runs are refused until you run `keep-unlocked` again.
To undo it, delete the file and set the lock settings with `security set-keychain-settings`.

**The file holds the login password itself, not encrypted.** Every lane or command that runs on that Mac
runs as your account, so it can read the file, whichever project it belongs to and whether or not it
signs. On an administrator account, that password also allows `sudo`. A [sandboxed](#sandboxing-a-lane)
lane cannot read it, nor can one in a [clean VM](#requiring-a-clean-vm). Use this only on
Macs that run code you trust. If other accounts can read the file, the next run closes it to them and
says so.

Two more commands help:

```sh
qk keychain recover [--target MAC] [--keychain PATH] [--identity NAME]
qk remote admit -- python3 scripts/qk keychain check [--keychain PATH] --identity NAME
```

- **`qk keychain recover`** says which Mac's keychain the work needs, checks the keychain file is
  there under its exact name, and prints unlock commands that each run only on the Mac they name.
  It unlocks nothing and reads no password.
- **`qk keychain check`** runs where the signing runs and reports the session kind (`ssh`, `gui`
  or `background`), whether the keychain is unlocked, whether the identity is there, and whether
  `codesign` can sign with it. It exits 0 when signing passed, 1 when it failed or the keychain
  or identity is missing, and 3 when unmeasured.

A result holds only for the kind of session it was measured in: signing in your desktop session
says nothing about signing over SSH. Never ask an owner for a password or put one in chat, a
command's arguments, an environment variable or a log. Partition lists, trust settings and
certificates are the owner's to change; neither command touches them.

### Approving a project's own plugins

A plugin that `queuekeeper.json` gives a `path` is the project's own code, and loading it runs that
code on your Mac. So that looking at a repository you just cloned runs nothing of it, `qk` loads
such a plugin only when you run the project's work or have approved it:

- **Commands that run the project's work** always load it: `qk run`, `admit`, `preflight`, `land`,
  `pr check`, `unittest`, `queue add`, `remote run` and `remote admit`, a push through
  `qk pre-push`, the queue's worker, and the commands of Queuekeeper's own plugins that test, build
  or open the project, such as `qk apple xctest` and `qk apple app build`. They run the project's code anyway.
  Using one also approves the plugin on that Mac, unless you refused it.
- **Any other command**, such as `qk queue status` or `qk doctor`, asks at a terminal and
  keeps your yes or no; Ctrl-C there ends the command. With no such answer within a minute, or where
  nobody can answer, as for an agent or a script, it goes on without the plugin and says so on standard error; a background
  reading, such as the dashboard's, does so silently. Commands and settings the plugin adds are then
  missing, so a command that reads the project's settings may refuse them. `qk disk --delete` and
  `qk doctor` then delete no simulator runtime, since the plugin may be what keeps one. `--help` and
  `--version` never ask.

```sh
qk plugins          # list the project's own plugins and whether each is approved
qk plugins allow    # approve them all
qk plugins refuse   # never load them, except for the project's work
```

Work sent from another Mac loads the plugin and approves nothing. On a farm Mac that also runs `qk`
itself, such as a scheduled `qk disk --delete`, run `qk plugins allow` there in the project's folder.

An approval belongs to your account on one Mac. It covers one clone and its worktrees, and each
plugin by its name and `path`, so a new entry is asked about again. **It does not check what the
folder holds later.** When the plugin's folder is inside the project, checking out someone else's
branch in the main checkout brings their version of it, and the next command runs that. Read such
a branch in a linked worktree, whose plugins load from the main checkout. Plugins listed by name
alone come with Queuekeeper and need no approval.

### Plugin folders beside a project

A project's plugin may load from a folder beside it, named in `queuekeeper.json` as
`{"module": "NAME", "path": "../FOLDER/..."}`. A lane defaults to the commit the sibling's
`origin/main` named when the run started. Every Mac loads the selected commit from an immutable
checkout. `qk run` names the commit as it starts and the receipt records its commit and root.

- **Choosing an exact revision.** Add a `siblings` entry with the variable your scripts use and
  the full 40-digit Git commit ID. Queuekeeper rewrites the plugin path and exports the variable
  to the same checkout. A queue gate or preflight reads the pin from the tree it tests, so a
  change to the pin is tested in the landing that changes it. `qk admit` also uses exact pins.
  Bump this revision together with any language package lockfile that pins the same toolkit.

  ```json
  {
    "siblings": {
      "ExampleDriver": {
        "variable": "EXAMPLE_DRIVER_ROOT",
        "revision": "3834e3cb3de74164e86710e7bb4318e1de62ddb3"
      }
    }
  }
  ```

- **Following a sibling's main.** Use a variable name alone, for example
  `"siblings": {"example-tools": "APPLE_ENGINEERING_ROOT"}`. Siblings can also declare
  folders they load from. Commands outside a run, such as `qk doctor`, can still load from the
  shared checkout.
- **Reading a sibling by a relative path.** A build that names the sibling by a fixed relative
  path cannot read a variable: a SwiftPM `.package(path: "../example-project")`, an npm `file:../example-project` or a
  Unity manifest's `file:` path. On your Mac the clone sits beside the main checkout, but the
  merge queue's checkout is `~/Development/queuekeeper-workers/PROJECT/PROJECT`, a session's
  worktree sits elsewhere, and neither has the sibling beside it. Add `"link"`, one folder beside
  the lane's checkout, to the sibling's object, with or without `"revision"`:

  ```json
  {
    "siblings": {
      "example-project": {"variable": "EXAMPLE_PROJECT_ROOT", "link": "../example-project"}
    }
  }
  ```

  Before each lane, on whichever Mac runs it, Queuekeeper makes `../example-project` a link to the run's
  checkout of the sibling, the one `EXAMPLE_PROJECT_ROOT` names. It replaces only a missing path, a link
  whose target is gone, such as one to a checkout `qk disk --prune-pins` removed, or a link into
  `queuekeeper-pins/` an earlier run made. It leaves a folder, a file or a link you made as it
  is and says so; your main checkout's `../example-project` is the clone itself and stays quiet. `link` takes
  only `../FOLDER`, never an absolute path or one further out. Checkouts in one folder share the
  link: the queue's checkout and the one beside it for a bisect's newer half, or your worktrees
  side by side, where a run at another commit of the sibling points the link there. Each
  project's queue has its own folder, and another Mac's dispatch slot has its own. `qk disk` and
  removing a worker's folder do not follow the link, so they never measure or delete the pinned
  checkout through it. Only the project's own `siblings` make links; a sibling's own declarations
  make none.
- **Trying a different revision locally.** `qk run --sibling FOLDER=WHERE LANE` takes precedence
  when starting a developer run. WHERE is a commit or a checkout's path. A hand-picked commit no
  branch of the origin holds runs on this Mac only. A nested command keeps its enclosing run's
  selection.
- **Preparing the Macs.** Update Queuekeeper on both Macs before landing the configuration.
  Each Mac needs a clone of the same sibling origin in `~/Development/FOLDER`. `qk doctor` checks for it,
  and `qk farm setup NAME --project PROJECT` makes those that are missing, from the origin this Mac's clone names.
  `qk remote setup` does too in a project that declares no toolchain. Setup never changes a folder that exists, and it
  leaves to you a clone whose origin is a local path or holds a credential. The other Mac's Git must be able to read
  a private origin without a prompt. Publish the pinned commit so either Mac can fetch it. To pin a release, use the
  commit its tag points to.
  An unavailable exact revision prevents the lane from starting with exit 70. A folder that
  exists with no `.git`, as moving evidence to a Mac can leave, is no checkout: `qk doctor`,
  `qk remote setup` and the lane's exit 70 name it. `git clone` refuses a folder that is not
  empty, and `git clean -x` would delete the evidence in it. To keep its contents, run in the
  folder `git init -b main`, `git remote add origin URL`, `git fetch origin`, `git checkout main`
  (with `-f` only if Git names files it would overwrite and the folder's copies are not wanted),
  and `git remote set-head origin -a`. Queuekeeper reports such a folder and never converts it. If a set of
  floating siblings prevents Queuekeeper from starting on main, the worker can retry with the
  last working floating revisions.

Pinned checkouts live in `~/Development/queuekeeper-pins/` on each Mac; `qk disk` lists them and
`qk disk --prune-pins` removes those unused for a week. It also removes a commit's `COMMIT.ready`
file left with no checkout beside it, as removing a pinned checkout by hand leaves one. A folder
without an exact pin can load as an ordinary directory.

### Running a Queuekeeper module in a child process

A project's script or helper that runs a Queuekeeper module as a process of its own, such as
`python3 -m queuekeeper_apple.devices check --owner OWNER`, asks Queuekeeper for the child's
`PYTHONPATH` rather than building it. Queuekeeper's packages sit in several folders, and a module needs
the plugins its own plugin requires too, which change as plugins split: `queuekeeper_apple` has needed
`queuekeeper_mobile` since the mobile plugin moved out. A path built from the packages a caller knows
of breaks with `ModuleNotFoundError` when that happens.

```sh
PYTHONPATH="$(qk python-path queuekeeper_apple.devices)" python3 -m queuekeeper_apple.devices check --owner OWNER
qk python-path --json queuekeeper_apple.devices queuekeeper.processes   # the path and its folders
```

`qk python-path MODULE...` prints this Queuekeeper's folders for the core, each module's package and
every plugin it requires, joined as `PYTHONPATH` takes them, and exits 2 for a package it cannot find.
Python code that has imported Queuekeeper calls `queuekeeper.checkout.python_path(*modules)` for the
same value, or `python_roots(*modules)` for the folders.

## Apps, devices and simulators

The platform plugins add what an app project needs beyond lanes: reservations of physical devices and
simulators, runs that take a Mac's screen, kept builds of the app, and Unity editors. Each plugin's README
says what it adds: [Apple](../plugins/apple/src/queuekeeper_apple/README.md),
[mobile](../plugins/mobile/src/queuekeeper_mobile/README.md) (the device record and device pass, which
the Apple and [Android](../plugins/android/src/queuekeeper_android/README.md) plugins share),
[Mac desktop](../plugins/mac-desktop/src/queuekeeper_mac_desktop/README.md) and
[Unity](../plugins/unity/src/queuekeeper_unity/README.md).

Everything about physical devices below applies to an Android phone too, except that it is named by its
adb serial rather than a UDID, and its notifications are silenced with Do Not Disturb over adb, with no
shortcuts to set up.

### Physical devices

A paired iPhone or iPad, a simulator pool's members and a Mac's foreground are used only under a
reservation in the Mac's one **device record**:
`~/Library/Application Support/queuekeeper/device-handoff.json`, outside every repository.
`qk devices` reads and changes it. The Mac desktop plugin provides it, so every project that
takes a Mac's foreground has it, a Unity project included, with `take` for the foreground; the Apple
and Android plugins let `take` reserve physical devices and add the other actions for them (`declare`,
`defer`, `import`, `notifications` and `run`).

```sh
qk devices status                 # every entry, overdue ones, declarations and what each Mac reaches
qk devices status --mine          # only the reservations you hold; --owner NAME, those NAME holds
qk devices show iPhone            # one entry and its revision (0 if new)
qk devices reserve iPhone --owner SESSION --revision N --device UDID \
  --purpose "…" --release-by 2026-10-21T18:00:00Z
qk devices update iPhone --owner SESSION --revision N --own PID --launched BUNDLE
qk devices release iPhone --owner SESSION --revision N --outcome "…" --restoration "…" --apps-quit "…"
```

- **Every change names the revision you read.** A change is refused if the entry has moved on or is
  no longer yours; a refusal changes nothing, so read the entry again and decide afresh. Each change
  prints the new revision for your next one.
- **Name a device by its uppercase UDID**, never by a name or `booted`.
- **Record what you start.** `update --own PID` records a process you launched, and `release` waits
  until it has exited. `update --launched BUNDLE` records an app you launched on the device; releasing
  then requires `--apps-quit` saying how it was quit.
- **`--owner` names your session.** Where it is optional (`take`, `run`, `check`, the notification
  commands), it defaults to `QUEUEKEEPER_DEVICE_OWNER`, then the agent's session.
- **Find what a session holds** with `status --owner NAME`, or `status --mine` for that same default
  owner, as `apple simulator-pool release --mine` resolves it. Either lists only the entries the owner holds,
  held, orphaned or uncertain, never a released one that names it as last owner, and says so when it
  holds none; the record's line and what each Mac reaches are printed as without it. A subagent that
  reserved under another name is found only by naming that name.
- **If the project doesn't enable `qk devices`**, the command names the missing plugin and exits 2.
  Use `qk --project PATH devices status --mine` with a project that loads `queuekeeper_mac_desktop`
  directly or through another plugin. You can also use Queuekeeper's own checkout, as its recovery messages do:
  `python3 ~/Development/queuekeeper/bin/qk --project ~/Development/queuekeeper devices …`.

#### Taking a device

`qk devices take` waits in line for a physical device already in the record, or for
[this Mac's foreground](#attended-sessions-on-this-mac), first come first served, one holder at a time. It reserves the device until `--release-by`. Quote a key that
contains spaces, such as `"iPhone Duo"`.

```sh
qk devices take iPad --purpose "…" --release-by 2026-10-31T09:00:00Z
```

- It says who holds the device and until when while it waits, and gives up after `--wait` seconds (an
  hour by default), reserving nothing. Run it in the background when the wait may be long.
- It refuses a device the record has never seen (its first `reserve --device` records it), an
  uncertain entry, and an orphaned one Queuekeeper cannot recover by itself (see
  [Restoring, releasing and recovering](#restoring-releasing-and-recovering)).
- **The owner's declared use is shown and never enforced.** The record checks no approval: it refuses
  no take for want of one. The owner declares each device's use himself
  ([Declared devices](#declared-devices)). `take` prints it first, and `status` lists it. A device declared
  `standing` may be taken whenever it is free. For one declared `ask`, or one whose use he has not
  declared, `take` prints a one-line reminder instead: ask the owner first, and set `--release-by` to the
  end of the time agreed. It takes the device either way. `qk devices pass` and `qk devices run` print the
  same line, and the take's JSON carries the field `use`.

**The reservation is the window.** A device is held until `--release-by` and no longer for running
work, but it is released only explicitly: a passed release time, an idle screen or a silent session
proves nothing. `status` reports an overdue entry and never releases it; only the owner's notifications
are put back once it is well overdue ([An overdue silencing](#notifications-during-a-run)). Release yours
rather than holding it through offline analysis.

#### Bounded runs on a device

Run a command on a device you hold through `qk devices run`, which stops it before the reservation
ends:

```sh
qk devices run iPhone --owner SESSION --revision N --limit 180 -- \
  xcodebuild test-without-building … -destination "platform=iOS,id=UDID"
```

- It requires that you hold the entry with no run active, and refuses a command that names any other
  device, running nothing.
- The bound is the reservation's remaining time, less 105 seconds for the run's own end and
  `--restoration` seconds (60 by default) for your restoration checks, and at most `--limit`. A bound
  under 30 seconds is refused. The bound counts `xcodebuild`'s start-up and any time the Mac sleeps.
- It records the run's process and outcome in the entry: `exit N`, a timeout (status 124), a stop, or a
  command that did not start.
- A command that exits 0 having run no test (every one skipped, or a count of zero) returns 3,
  unmeasured. `--no-tests` keeps 0 for a run meant to select none.
- It never releases the device, changes VoiceOver, uninstalls apps or deletes data. Read the new
  revision with `qk devices show KEY` before your next change.

When the device command runs Gradle, pass `--no-daemon` to avoid the 60-second wait for a reusable daemon
started by the command. See the [Android plugin example](../plugins/android/src/queuekeeper_android/README.md#physical-devices).

A project's own launcher can do the same from Python with `devices.BoundedRun`.

#### Restoring, releasing and recovering

- **Before releasing**, verify the original accessibility and keyboard settings, that none of your
  test processes remain, and remove only your own app and runner bundles. An interrupted test skips
  its own restoration, so query the settings yourself. If you cannot, record the restoration as
  unverified and leave the entry for recovery.
- **On an Android device**, never do a factory reset, and put back every setting you changed, such as one you
  set with `adb shell settings put`. Read its value before you change it. Queuekeeper restores only the
  Do Not Disturb mode it set itself.
- **`release` refuses while a run is active.** Record the run's end first.
- **A run whose process is gone is recovered by itself.** A run whose recorded process has ended, or
  whose PID now names a process with another start, is an orphan. Queuekeeper ends it without being
  asked: it stops the command the run recorded if it still runs, puts the owner's notifications back if
  a restore is pending, ends the run, and records each step in the entry's `runRecoveries`. The
  reservation stays with its holder. The next pass or `devices run` on the device, `devices take`,
  `devices release` by its holder, `devices status` and `qk doctor` do this first, and so does an
  upkeep that the commands reaching the hosts (`qk run`, `admit`, `queue` and the like) start apart from
  themselves when one is due. Apps the run launched are left for the holder's release to quit, and a
  pass on a held device silences the notifications again before it runs.
- **Orphaned and uncertain entries.** An entry marked `uncertain` or `restoration-unverified` is
  uncertain. It, and an orphan whose end cannot be proven (no process or start recorded, a run sent to
  another Mac) or whose automatic recovery failed at a step, which `status` names with its command,
  cannot be reserved again until its owner releases it or someone the owner agreed records an attended
  recovery, once the work has stopped and the device is verified:

  ```sh
  qk devices recover iPhone --by SESSION --revision N --verified "WHAT WAS CHECKED"
  ```

  Recovery refuses while the recorded process still runs. For a run sent to another Mac, it first asks
  that Mac and refuses while any process there names the device's UDID or was left over from the run.
  An unreachable Mac keeps the device until the owner recovers it with `--offload-unchecked REASON`.
- **A project without the device's platform plugin** recovers and releases a physical device with the
  same checks, the other Mac's among them. It cannot put the owner's notifications back, so while a
  restore is pending `release`, `recover` and `notifications restore` refuse, name the missing plugin
  and change nothing; `notifications silence` refuses too. Add the plugin to the project's
  `queuekeeper.json`, or run the command from a project that has it
  (`qk --project PATH devices …`).

#### Devices and another Mac

**Physical devices are reserved in one Mac's record only**, the keeper's. A paired device can be
reachable from more than one Mac, so a shared reservation prevents two runs from using it at once.
The keeper is the Mac that sends work, unless its `farm.json` names another:

```sh
qk farm device-record              # which Mac keeps it
qk farm device-record NAME         # a Mac of the farm keeps it; this Mac's record then defers to it
qk farm device-record here         # this Mac keeps it again
```

Set this on a Mac that sends work but should not hold reservations, naming the Mac that does. The
command refuses while this Mac's record holds a physical device, since a live record is moved by hand
and only while it holds no reservation. It then says the `qk devices defer` command that brings this
Mac's record into line; it changes no record itself.

Every `qk remote` run first makes the other Mac's record defer physical devices to the keeper's
(`qk devices defer MAC`), and changes nothing on the keeper itself; a deferring record refuses to
reserve one. `qk doctor` reports each Mac's record and calls it an error for the keeper's record to
defer, or any other Mac's to hold a device or defer elsewhere.

A run on another Mac uses a device only under a reservation held here, which it carries:

```sh
qk remote admit --device iPhone -- COMMAND
qk remote run --device iPhone LANE -- ARGUMENTS
```

- `--device KEY`, repeatable, makes the dispatch a bounded run of the reservations you hold, with the
  same checks as `qk devices run`. The bound starts when the dispatch does, so sending the commits and
  waiting for admission there count against it.
- There, `qk devices run KEY -- COMMAND` reads its reservation from `QUEUEKEEPER_DEVICE_LEASE`.
- The device stays reserved after the run; restoring and releasing it is yours, from this Mac.
- Without `--device`, a command or lane arguments that name any hardware UDID are refused. `qk run`
  keeps a lane that names one of this record's devices on this Mac, and a lane that needs a device says
  so with `"here"`.
- A 40-digit hash that names a commit rather than a device can trip the check. Declare it with
  `qk remote admit --git-commit /path/to/repository=FULL_SHA -- COMMAND FULL_SHA`, as its own argument.

The records bind only work that goes through Queuekeeper: `xcodebuild`, `devicectl` or Xcode run by
hand on another Mac reach the devices without them.

#### Notifications during a run

A notification read out by VoiceOver in the middle of a session spoils it, and the paired devices get
the owner's notifications. So reserving or taking a physical device silences them, and releasing or
recovering it puts back what was there.

**The owner's one-time setup.** On each device, the owner makes three shortcuts in Shortcuts with
exactly these names:

1. **Vocaro Silence Notifications**: Get Current Focus; If Current Focus does not have any value: Set
   Focus, turn Do Not Disturb on until turned off, then Text `eng` and Save File to the Shortcuts folder
   with Subpath `silenced.txt` (Ask Where to Save off, Overwrite If File Exists on); End If; Go to Home
   Screen.
2. **Vocaro Restore Notifications**: Get File `silenced.txt` from the Shortcuts folder (Error If Not
   Found off); Get Text from Input; If Text is `eng`: Set Focus, turn Do Not Disturb off, then Text
   `off` and Save File as above, its input the `off` Text; End If; Go to Home Screen.
3. **Vocaro Test Notification**: Show Notification "Vocaro test".

Where an action takes a value, pick the earlier action's output with Select Variable, not Shortcut
Input. The marker file means a Focus the owner already had on is left alone, and running either
shortcut twice changes nothing. The owner runs each once by hand from no Focus, answering every prompt
with Always Allow: Silence, Restore, then Restore again. In Settings, Focus, Do Not Disturb, turn off
Intelligent Breakthrough & Silencing, allow no people and no apps, and turn off Time Sensitive
notifications and repeated calls. With Share Across Devices on, Do Not Disturb follows to the owner's
other devices, Macs included, for the run. Then a session holding the device records the owner's word,
once per device:

```sh
qk devices notifications setup iPad --by owner --at 2026-11-04T09:00:00Z --words "the shortcuts are on the iPad"
```

To use different names, add both `--silence-shortcut NAME` and `--restore-shortcut NAME`. Queuekeeper
records the restore name with each pending restoration, so later setup changes do not change it. Older
Queuekeeper versions always use the legacy names shown above, even for a reservation made by a newer
version. Keep working shortcuts under both legacy names until every Mac and session that can recover
the device uses a version that understands the recorded names. Both pairs must operate on the same
marker file and implement the same actions.

**What a run does.**

- Reserving or taking the device runs Silence and records each step in the entry's `notifications`.
  Nothing returns the shortcut's result to the Mac, so the silencing is recorded as requested, never
  confirmed.
- Without the recorded setup, nothing runs, and the command says what to ask the owner: to turn on Do
  Not Disturb himself. Record that with `qk devices notifications by-owner KEY --owner SESSION
  --revision N --by owner --at TIME`.
- A silencing that fails, for example on a locked device, stays pending. Try again once the device is
  unlocked: `qk devices notifications silence KEY --owner SESSION --revision N`.
- `qk devices run` warns before starting when the device has no current silencing on record,
  including after notifications have been restored while the reservation stays held. Silence
  notifications before capturing a transcript or recording.
- `qk devices run` watches the device's log for a banner while its command runs, over USB or the
  network (`idevicesyslog`, from `brew install libimobiledevice`). A run a banner reached is unmeasured
  and runs once more; if a banner reaches the rerun too, it exits 3, so ask the owner to check Do Not
  Disturb. A run whose log could not be read is recorded as not watched and keeps its status: read its
  transcript for a notification. Only the count of banners is kept, never what one said.
- The iPhone's log reaches the Mac over Wi-Fi; the iPad's does not, so plug the iPad into this Mac for a
  watched run. Runs sent with `qk remote --device` are watched from this Mac the same way.
- `qk devices release` runs Restore first and records whether it worked; a failed restore is reported
  for the owner and the release goes on. `qk devices notifications restore KEY --owner SESSION
  --revision N` puts them back without releasing.

**An overdue silencing.** A held device past its release time that still has a restore pending may keep
Do Not Disturb on the owner's devices. `qk doctor` warns of it and `qk devices status` prints an
`Overdue silencing:` line naming the holder, the restore command and when Queuekeeper will restore it.
Fifteen minutes past the release time, Queuekeeper runs Vocaro Restore Notifications itself, records it
in the entry (`silence: put back`, with `putBack` saying when, why and how the owner was told) and tells
the owner with a banner on this Mac. The reservation stays held, so nothing is taken from the session;
a run on it afterward says the notifications are not silenced, and `qk devices notifications silence
KEY` silences them again. A restore that fails stays pending, is tried again every ten minutes, and the
owner is told of the first failure. `doctor`, `status`, a waiting `take` and the upkeep that the commands
reaching the hosts start each do this when it is due. `QUEUEKEEPER_DEVICE_RESTORE_GRACE` sets the grace
in seconds for a check that cannot wait fifteen minutes.

In a project that leaves out the device's platform plugin, `doctor` and `status` still give this notice.
They say that this project cannot put the notifications back, name the plugin and promise no restore
of their own.

#### The device pass

A project's physical-device checks run as one release lane whose command is `qk devices pass`. It runs
the command once on each device named, in turn:

```json
"device-voiceover": {
  "command": ["python3", "scripts/qk", "devices", "pass", "--device", "iPad", "--device", "iPhone",
              "--", "python3", "scripts/run-device-voiceover.py", "--device", "{udid}"],
  "resource": "heavy", "here": "physical devices, reserved in this Mac's device record",
  "timeout": 7200, "minimumTests": 2
}
```

- **It runs here.** The lane is heavy and says `"here"`, since devices are reserved only in this Mac's
  record. `qk doctor` warns of a `devices pass` lane without `"here"`, and of a `gate` that runs one.
- **Any device key.** `--device` takes any key in this Mac's device record, as `qk devices` does: `iPad`, `iPhone`, or a second phone's such as `"AndroidPhone 2"`. A key the record holds no device for is refused before any device is taken, with exit 2 and the keys the record holds.
- **Devices in turn.** For each device, in order, the pass uses your own reservation if you hold one and
  leaves it held; otherwise it takes the device in turn, silencing notifications, and releases it
  afterward. A device whose turn does not come within `--wait` is not run. The pass refuses no device for want of
  approval. It prints each device's declared use as `take` does, with the reminder to ask the owner first for
  one declared `ask` or not declared, so run a lane that names such a device only once the owner has agreed.
  Name first a device whose window is shorter than the others' wait.
- **Each run is a bounded run**, as with `qk devices run`, watched for banners and rerun after one.
  `{udid}` and `{key}` become the device's UDID and entry key, which the command also finds in
  `QUEUEKEEPER_DEVICE_UDID` and `QUEUEKEEPER_DEVICE_KEY`. `--launched BUNDLE` and `--apps-quit` say what
  the command launches and how it quits it. A script that builds first can call `device_pass.run(KEYS,
  COMMAND)` from Python.
- **Admission waits only as long as the window allows.** A lane on a device you already hold waits until
  the latest start that leaves room for its run and the reservation's cleanup; past it, it returns busy.
  Set `deviceRunMinutes` to the lane's whole time (build, every device, cleanup). Queuekeeper uses the
  larger of that and the median of its last five passing runs. A lane whose script calls
  `device_pass.run` names its devices in `"devices": ["iPhone"]`. A foreground lane under your
  `mac-foreground` reservation waits the same way ([attended sessions](#attended-sessions-on-this-mac)).
- **Verdict.** The pass exits 0 only when every device passed. A failure on any device fails it; a
  device not run, a run its bound stopped or one a banner reached twice leaves it unmeasured. Each
  device's outcome is in the lane's `device-pass.json`. A device it took and could not release stays
  held, with its release command, and the pass exits 2.

#### A stuck CoreDeviceService

CoreDeviceService on a Mac can get stuck while `devicectl list devices` still lists its devices: every
command to one then hangs until its timeout. So before each device's run in a pass, and before each
notification shortcut, Queuekeeper asks `xcrun devicectl --timeout 30 device info details --device UDID`,
which a healthy service answers in well under a second.

- No answer within about 45 seconds, for a listed device, is a stuck service: that device's part is
  unmeasured, saying so.
- A refusal, such as a device not unlocked recently, is reported as the device's, in `devicectl`'s words.

The fix is to restart the service, once no other device run is in progress on that Mac: quit Device Hub
and run `pkill -x CoreDeviceService`; launchd starts a new one at the next request. It breaks every
device session on the Mac, so Queuekeeper names it and never runs it.

#### Declared devices

A device belongs to the farm, not to a Mac: one on Wi-Fi is reachable from every Mac, one on a cable from
one. The owner declares what should be true of each device, and Queuekeeper reports what each Mac
actually reaches. Declarations change no entry. Reach and absence decide where a run on the device may start, as
described below; the use decides nothing.

```sh
qk devices declare iPad --by owner --reach network --absent error
qk devices declare iPad --by owner --reach cable,network --cable-on studio --absent error
qk devices declare iPhone --by owner --reach cable,network --absent offline
qk devices declare iPad --by owner --use standing
qk devices declare iPhone --by owner --use ask
qk devices declare iPhone --by owner --clear
```

- **`--reach`** lists the ways a Mac may reach it, in order of preference: `cable`, `network` or both.
  A way not listed counts for nothing. `--cable-on` names the Mac its cable is expected on.
- **`--absent`** says what it means when no Mac reaches it: `error` for a device that should always be
  there, `offline` for one that may be away.
- **`--use`** is the owner's word on whether a session may take it without asking. `standing` means
  whenever it is free. `ask` means ask the owner first, and reserve only until the end of the time agreed.
  It may be given alone or with the other options, replaces an earlier use, and is optional: a declaration
  without it stays valid. A device with no declared use is treated as `ask`, with a reminder.
  The use is shown and never enforced: `status` lists it (`status --json` carries it as `use`),
  `take`, `devices pass` and `devices run` print it, and none of them refuses a device for it. `--clear`
  removes the use with the rest. `qk doctor` notes, as information and not as a finding, a physical
  device in the record with no declared use.
- A device is declared under its entry's key, once its first reservation has recorded its UDID, and only
  in the record that holds physical devices.

`qk devices status` lists each device and declaration with what each Mac reads now: reached by a way,
by a way not declared, or not listed. A device is **unreachable** once no Mac has reached it by a
declared way for 300 seconds, counted from the first reading that missed it. Then a device declared
`error` is an error in `qk doctor`, in `qk queue health`'s Devices sign and in `status`; one declared
`offline` is reported as offline, with no error or alert. If a Mac could not be read, the device is
"not known" rather than unreachable.

A device declared `error` that stays unreachable reaches the owner too. With the
[notify feature](#the-notify-feature) on and its `stuck` rule on, the scheduled check reads the errors
`qk doctor` would fail on, and once one has lasted five minutes it tells every channel that is on,
once, as "Doctor reports an error" with the device's words and how long it has been unreached. It tells again
only if the device is reached and goes missing again. Without notify, the error shows only where someone
looks: `qk doctor`, `qk devices status` and `qk queue health`.

**A platform's plugin that the project leaves out.** A device is read and recognized by its platform's
plugin, `queuekeeper_apple` or `queuekeeper_android`. In a project whose `plugins` omit the one a
recorded device needs, `qk devices status` says that the plugin is missing and names it, and that the
device's reach was not read, rather than calling it offline. `status --json` gives that device
`unrecognized`, with `platform`, `plugin` and `text`, an empty `seen` and no `absence`. `take`,
`reserve` (with or without `--device`), `declare` and `devices run` still refuse the device, naming the
plugin, and reserve nothing. A project with no platform plugin at all refuses to reserve a physical
device too. A lane that names it is not run as for an unreached device (exit 78 for `error`, 75 for
`offline`), `qk doctor` reports it (an error for `error`, a warning for `offline`), and the Devices
sign warns. If no installed plugin identifies the device, the platform is reported as unknown. Add the
plugin to `queuekeeper.json`. Declarations, uses and reservations are unchanged. Releasing and recovering
such a device still works, except over a pending notification restore
([Restoring, releasing and recovering](#restoring-releasing-and-recovering)). Queuekeeper does not end
its orphaned run by itself there.

**Where a run on a declared device starts.** A lane whose `devices`, or device pass, names a declared
device runs only on a Mac that reaches every such device by a declared way. Before it is admitted,
`qk run` reads every Mac and prints the Mac and the way to each device. Its receipt keeps them as
`deviceReach`:

- **This Mac reaches them.** The lane runs here, where its reservations are. When this Mac reaches a
  device only by a way declared later than the first, the run prints `falls back:`. It also names any
  Mac that reaches the device by the earlier way.
- **Only another Mac reaches them.** The lane is not run (exit 75, no verdict). It names the Mac and
  the command that sends the lane there with its reservations: `qk remote run --device KEY --host MAC
  LANE`.
- **`qk remote run --device` and `qk remote admit --device`** go to a Mac that reaches the devices.
  With `--host`, the named Mac must reach them, or the command is refused (exit 75). Without `--host`,
  Queuekeeper chooses the farm's Mac that takes work now and reaches them by the earliest declared
  ways. The farm's order breaks ties.
- **A drop is not a fallback.** A run waits when an earlier declared way was seen recently but has been
  missing for less than 300 seconds. It also waits while a device is settling or a Mac could not be
  read. It reads again every 15 seconds for at most 315 seconds; if the device is still unsettled, the
  lane is not run.
- **No Mac reaches it.** A device declared `error` stops the lane with exit 78, which a merge queue
  holds for, saying why. A device declared `offline` leaves the lane not run (exit 75), with no verdict
  on any commit.

A device that is not declared, or declared wrongly, leaves the lane where it was placed before. `qk
doctor` also warns when the cable a declaration expects on a Mac (`--cable-on`) has not answered there
for 300 seconds while the device is reached another way.

`qk doctor` warns, too, when a lane a landing runs (the gate, `queue.lanes`, a lane run before them or
for a docs-only batch, or a member of a group among them) needs a device declared `--absent offline`.
Whenever no Mac reaches that device, such a lane gives no verdict, and after three no-verdict runs the
queue sends the batch back. Move that check to a lane the queue does not gate on, such as one of
`release.lanes`, or declare the device `--absent error` if it should always be there.

### The simulator pool

Scripts that pick a simulator by name, or use `booted`, end up on Xcode's default simulators or on one
another agent is using. A project's pool gives each run its own: simulators named `POOL LABEL N`, such
as `Example iPhone 17 Pro 2`, where `simulatorPool` in `queuekeeper.json` names the pool. A member's
*kind* is its device type and runtime. Each Mac has its own pool and record, so a lane on another Mac
takes members there.

`qk apple simulator-tests` takes one member per device type, builds the tests once while they boot, and runs
them side by side. A project's own runner takes members itself:

```sh
udid=$(qk admit --here -- qk apple simulator-pool take --device iPhone-17-Pro --runtime iOS-27-2)
qk apple simulator-pool extend UDID [--hold MINUTES]
qk apple simulator-pool release UDID
qk apple simulator-pool release --mine     # your members and unfinished reservations that ended
qk apple simulator-pool check [--held] UDID
qk apple simulator-pool list
```

- **A take** reserves a shut-down member of the kind, or creates the next one, resets it, boots it and
  prints its UDID. It exits 3 when the boot reaches its limit, and the run is unmeasured, not failed. A
  member that fails to boot is passed over for another, twice by default (`--boot-attempts N`). Booting
  is heavy work, so outside an admitted lane take a member under `qk admit --here`, as above.
- **A failed boot is logged** on one `BOOT FAILED` line: the simctl command, its exit status or that
  it reached its limit, its seconds against that limit, the member's state just after it, and
  simctl's error text, which names the error's domain and any underlying error.
- **A member is held for an hour** (`--hold MINUTES`). Extend it if you need longer; once its time has
  passed and its session has gone, it may be reaped. Session closeout runs `release --mine`. If a take
  was interrupted during template warming or member creation, this command also checks its unfinished
  reservations and releases them once it confirms the holder has ended and the simulator is shut down
  or absent.
- **A creation simctl refuses**, as for a runtime that is not installed, releases its reservation at once.
  One whose outcome is unknown, such as a creation that reached its time limit or was ended by a signal,
  stays reserved, since the simulator may still appear. Once the take or run that asked for it has ended,
  `release --mine` checks it the same way.
- **`check UDID`** exits 1 for anything but a pool member, so a script that takes a UDID from its caller
  fails loudly rather than filling a default simulator with apps. `check --held` also requires that you
  hold it. `qk doctor` and `qk disk --delete` delete Xcode's default simulators when they are shut down
  and unused.
- **Agents take from the pool too.** `qk agents setup --guard` [tells them so](#tell-your-agents), and its
  [guard](#claude-codes-hooks) refuses `simctl create` and `simctl clone` in a project with a pool.
- **`qk doctor` notes the simulators in no pool** it knows of, that no device record names and that are not
  Xcode's defaults. It knows the pools of the projects in `~/Development` and those a take logged. It cannot
  tell yours from one a script or agent left, so it deletes none of them.
- **Before releasing**, copy evidence off: the next session resets the member.
- Keep the names of a configured pool's members and leave their deletion to pruning.

**Reset, keep or erase.** By default a take resets the member from its kind's *warmed template*, a
simulator that has finished its first boot and first used VoiceOver and the system voices, so the member
and `xcodebuild`'s clones of it start in seconds rather than minutes. Resetting keeps the member's UDID,
and with it the simulator tool's approval.

- `--keep-state` (`qk apple simulator-tests --keep-state`) boots the member as its last holder left it: apps,
  data and settings included. Use it only for tests that depend on none of that, and still set what you
  rely on, such as appearance or volume.
- To discard a member's apps and data as you release it, run
  `qk admit --here -- qk apple simulator-pool release UDID --reclaim`. Copy any evidence you need first.
  The command resets the named member from its current warmed template and keeps its UDID. It
  releases the member and exits 1 if the template is unavailable. If a reset begins and cannot be
  confirmed, the reservation stays for recovery. A reclaimed member's next `--keep-state` take
  finds the template's state.
- `--erase` gives pristine data instead of the template's. A take also falls back to erasing when no
  template can be copied, and says why.
- `qk apple simulator-pool template --device TYPE --runtime RUNTIME [--refresh]` warms a kind's template with
  generous limits. Run it before lanes on a new runtime, or when a take reports that a template needs
  remaking. A take makes a missing template itself, within shorter limits.

**Space recovered by a reset.** On a default take or a release with `--reclaim`, the `RESET` line
shows how much the member's volume gained or lost in free space during the reset. APFS clones share
blocks, so a large member can give back little space. Other work on the volume can even make the
change negative. If either reading fails, the line shows `unknown` and the reset still counts.

**A template whose warm-up fails is out of use.** A warm-up fails when the boot does not finish,
VoiceOver stays silent, or the voice lists do not answer both before and after a reboot. A template
that failed is never cloned into a new member or copied into a taken one, since it gives failures the
code did not cause. The member is erased or created instead, and the take says why. The next take or
creation deletes the template and makes it again, once per take. After three failed warm-ups in a row
on the same installed runtime builds, takes stop remaking it for 24 hours and say it needs remaking.
`qk apple simulator-pool template` remakes it whenever you run it. New runtime builds start the count again,
and a warm-up that passes clears it. `qk apple simulator-pool list`, `qk apple simulator-pool check` given the
template's UDID, and `qk disk` show a failed template as out of use, with the count, the time of the
last failure and why it failed.

**Checking a template after refresh.** On the affected Mac, read the command's result or the
template's line in `qk apple simulator-pool list`. Check the reported runtime build, whether VoiceOver
spoke, and whether the voice lists answered both before and after reboot. The command exits 1 when
the warm-up fails, and the template stays out of use. To verify recovery, check that the next default
take of an existing member reports a reset from that template. For a lane that exercises VoiceOver,
verify the speech probe separately.

**App accessibility.** A hosted test that reads UIKit's and SwiftUI's own accessibility in process, such
as an accessibility snapshot of system views, asks for it with `--app-accessibility` on
`qk apple simulator-tests` or `qk apple simulator-pool take`. Queuekeeper sets it after each boot and reads it back,
trying again for up to a minute; each try that did not hold is an `APP ACCESSIBILITY` line with both
commands' exit status, seconds and error. If it still does not read back, the device is unmeasured (exit 3),
since no test ran. It does nothing for a hostless test bundle.

**Spotlight at a member's boot.** On a busy Mac a booting iOS simulator can start its Spotlight in the
background role, and every test process's first use of UIKit then waits for it, for minutes. Queuekeeper
watches the member it boots and gives that member's own Spotlight its normal role back. The `SPOTLIGHT` line,
which follows `BOOTED` by some seconds, says what was done; nothing it says changes a result.
`qk apple simulator-pool take` waits for it before it prints the UDID, about 10 seconds on an idle Mac and at most 60.

**VoiceOver.** Tests that switch VoiceOver on, such as a speech probe's, run with `--voiceover` on `qk
apple simulator-tests`, which hands each member's probe to [AXVerify](https://github.com/vocaro/AXVerify)'s simulator
runner (`axverify.voiceover.simulator_runner`). Name the tests with `-only-testing:` (or `--only` with `--repeat`).
For one `TARGET/CLASS/METHOD` the runner confirms that exactly that test ran. Several tests, or
a whole `TARGET/CLASS`, run together under the runner's `capture_tests`: every selected test must run and pass,
a selection that matched no test fails the run, and at least one test must record speech through its `finished:`
line. The runner reads XCTest's output, so a Swift Testing suite selected this way counts as not run.
A run that names no test, or names a whole target, exits 2 and says what to name. Queuekeeper keeps admission, leases, the
template, the boot, the build, the result bundle and the lane's records; the runner switches the member's
VoiceOver sound cues off and holds its volume at 0 before the probe, watches the volume while the probe runs,
switches off a VoiceOver it left on, and classifies the run. The probe's `VOICEOVER_` lines are printed,
`KIND.log` is the probe's output, and `KIND.transcript.txt` beside it is the runner's transcript, merged by
time, with `TEST` lines around each of several tests. A member that could not be silenced runs no probe and
fails, and one that was heard fails. A probe that skipped with an `Unmeasured:` reason, or that the
`--test-timeout` stopped with nothing else wrong, is unmeasured (exit 3); a stop signal (SIGTERM, SIGINT,
SIGHUP) stops the probe's process group, switches off its VoiceOver and ends the run by that signal as before.
The hold counts readings of 0 only once the member's SpringBoard has published its volume, which each
SpringBoard does at 60 when it starts, sometimes well after the boot has finished. A template's warm-up holds
the mute the same way before it switches VoiceOver on, with Queuekeeper's own helpers, so ordinary runs and
warm-ups need no AXVerify.

Only `--voiceover` imports AXVerify, and it does so before any member is taken. If AXVerify is not importable, or its
runner's `API_VERSION` is not the one Queuekeeper was written for (1), or it is too old to have the
`capture_tests` that several tests or a whole class need, the run prints what to do and exits 2.
AXVerify is found as any plugin of a project's own is: list its extension in the project's
`queuekeeper.json`, `{"module": "axverify.queuekeeper_extension", "path": "../AXVerify/src/python"}`, which puts
AXVerify's `src/python` on the import path of every `qk` command of the project. On a farm Mac the same entry
works from that Mac's own checkout of AXVerify, linked beside the project and brought up to date before each run
as every plugin's folder is; a project without the entry can export `PYTHONPATH` to that folder instead.
`--voiceover` runs one test process on each member, so it does not combine with `--workers`, `--shards`
or `--build-only`.

`--voiceover-log`, given with `--voiceover`, also keeps VoiceOver's own log of each member.
XCTest's `currentSpeech()` gives only the latest utterance, and VoiceOver's `vot` process logs every
speech request at debug level. That log reads only while the member is booted. So the runner streams
`xcrun simctl spawn UDID log stream --level debug --style compact` for the `vot` and `MauiAUSP`
processes from just after the member's boot until its tests end, and writes it to
`KIND.voiceover.log` in `--logs`, beside `KIND.log` (in a series, `KIND-runN.voiceover.log`). It
streams only members the run holds, and it ends each stream before the member goes back, however the
run ends; a stream that would not end fails the member. The whole stream is kept by default, about
7 MB a member for three minutes. Since the logs folder is overwritten by the next run, that size does
not build up. `--voiceover-log speech` keeps only the entries of speech requests, those with `SEND req:`,
`OutputRequest:`, `Action:` or the speech extension's `Processing markup for voice locale`, each with
its continuation lines, and the stream's first lines.

**Cleanup.** `qk apple simulator-pool reap [--dry-run] [--here]` shuts down a member or template left booted
for two hours that nothing accounts for; it also runs before work goes to another Mac and in
`qk doctor`. It also releases a reservation whose process is gone, by PID and start, and whose release
time has passed, once its simulator is shut down, or once simctl lists other devices but not it and its
CoreSimulator folder is gone. Anything it cannot prove, it leaves held and names with a `qk devices recover`
command. At critical space, `qk disk` waives the idle waits below. A member unused for an hour may be deleted, except each kind's lowest-numbered one that can boot, which
goes only when you ask (`qk apple simulator-pool prune` or `qk disk`) and every member of the kind has been
unused for 7 days, or for as little as a day when `qk disk` finds the volume
[short of space](#when-space-is-short) (`prune --kind-idle-hours HOURS`). `qk apple simulator-pool list` shows each member and template and whether it may be pruned.

When `simctl` cannot delete a member or template, the pruning command says so once, with the space it
occupies, and records the failure. The take that found it goes on. A deletion refused for want of
permission, with `NSCocoaErrorDomain` 513 or `Operation not permitted`, is not tried again by later takes,
which only name the member in one line and never hand it out, since `simctl` then refuses to boot it,
even after an erase. Any other failure, such as a time limit, is tried again by a take
after an hour, then two, four and so on up to a day. `qk apple simulator-pool list` and `qk doctor` on this
Mac, and `qk disk` as an owner decision when permission was refused, show the error, the time, the number of
failures and the command that tries at once, `qk apple simulator-pool prune UDID`. The record clears when the
deletion succeeds, or when a take resets or erases a member whose deletion failed otherwise.

A simulator in which an app registered a File Provider domain cannot be deleted or erased as it stands: macOS
refuses to move the folders above the domain's, and a refused deletion leaves the simulator marked
deleted, so it never boots again. Before pruning deletes a member it has reserved and found shut down, or a
take resets or erases one, Queuekeeper therefore removes the domain folders under the member's
`data/Library/CloudStorage`, and says so. A take never hands out a member marked deleted. It leaves it to
pruning, which deletes it after an hour unused even when it is its kind's lowest-numbered one, and
`qk apple simulator-pool list` and `qk doctor` name it until then. A take that could not erase a member does not count as a use of it, so its hour runs on. Do not have
the app remove its domain first (`NSFileProviderManager.remove`): that moves the folder to where Queuekeeper
does not remove it, and the member then stays, shown as above. Uninstalling the app does not help either.

**Renaming a pool.** Changing `simulatorPool` in `queuekeeper.json` leaves the old pool's members and
warmed templates on each Mac. The project owner can remove them once the rename has landed, no
project or script still selects the old pool, and all runs that used it have finished.

1. On each Mac that hosted the old pool, run `qk apple simulator-pool list --pool "OLD POOL"`. Identify the
   old pool's numbered members and its `OLD POOL LABEL template (RUNTIME)` templates by full name
   and UDID. Check ownership carefully if other pools share the same name prefix.
2. Check each device is `Shutdown`. Read that Mac's device record (`qk devices path` gives its path)
   and check every entry keyed by the simulator's full name or naming its UDID has been released.
   If a simulator is still held, have its holder finish and release it before continuing.
3. The owner runs `xcrun simctl delete UDID` for each confirmed device on its Mac. Run the old
   pool's list command again on each Mac and confirm that none of the old members or templates remain.

**Stale explicit modules.** Derived data reused across a dependency change can fail with `has been
modified since the module file`. `qk apple simulator-tests`, and any Apple lane's `xcodebuild` or `swift`
called by name, removes the stale module cache inside the checkout and runs once more, saying `STALE
MODULES`. It never runs a third time. A script that calls `/usr/bin/xcodebuild` by path, through `xcrun`,
or with PATH cleared bypasses this.

**An earlier farm checkout path.** Before a dispatched build, Queuekeeper can set aside an explicit,
Git-ignored cache under the checkout's `.build` when its package state still names this same checkout
under the farm's old root. It says `REFRESH MOVED BUILD CACHE` and preserves the old directory beside
the configured path. For Xcode it sets aside only what Xcode wrote there (`Build`, `Index.noindex`,
`SourcePackages` and the like) and leaves anything else the project keeps in that folder, such as a
generated `.xcodeproj`. The build recreates the cache at that configured path, including the build plan
that also contains absolute paths. This applies to explicit Xcode build, build-for-testing, test and
archive actions using `-derivedDataPath`, and SwiftPM build and test actions using `--scratch-path` or
`--build-path`.

When recovery cannot establish that a cache can be rebuilt, a build failure can still report
`STALE PACKAGE PATHS`. For `xcodebuild`, the warning reads the state selected by
`-clonedSourcePackagesDirPath` when given, otherwise the `SourcePackages` directory in the explicit
`-derivedDataPath`. For `swift`, it reads the state selected by `--scratch-path` or `--build-path`
when `SWIFTPM_BUILD_DIR` is unset.

To check for reused build state, rerun the same revision on the affected Mac, through admission,
with fresh, unused paths for the build. For Xcode, give it a fresh `-derivedDataPath` and, if the
command sets `-clonedSourcePackagesDirPath`, give that option a fresh path too. Changing only
DerivedData leaves an explicit package directory in use. For SwiftPM, use a fresh `--scratch-path`
or point `SWIFTPM_BUILD_DIR` at the fresh directory if the launcher sets it. Keep the old paths
available for diagnosis. If the lane uses `test-without-building`, first produce its test build in
the fresh directory. A passing fresh build is evidence that reused state contributed to the
failure. The warning reports a stale reference and leaves the cause of the failure open.

**A replaced Metal Toolchain mount.** macOS mounts the Metal Toolchain at a path with a random suffix,
`/var/run/com.apple.security.cryptexd/mnt/com.apple.MobileAsset.MetalToolchain-VERSION.SUFFIX/`, and can
mount it again at a new one. A build folder reused from before keeps the old path in its build plan, and
compiling a `.metal` file fails with `unable to spawn process '.../metal' (No such file or directory)`
though `xcrun -f metal` finds it. The same wrapper removes each `Intermediates.noindex/XCBuildData` inside
the checkout that names the old mount and runs once more, saying `STALE TOOLCHAIN`, and records it in the
lane's `results/stale-toolchain.log`. A build that fails so again, or whose plan is outside the checkout,
such as in `~/Library/Developer/Xcode/DerivedData`, leaves the lane unmeasured, not failed: nobody's entry
is sent back, and the hold quotes what to remove ([No verdict is not a failure](#no-verdict-is-not-a-failure)).
A build that says `missing Metal Toolchain` is another fault: the wrapper says `MISSING TOOLCHAIN` and does not
run it again.

### Simulator hardware helpers

Two helpers in the toolkit's `scripts` folder give a simulator input that `simctl` and XCTest do not.
Each takes the simulator's own UDID, never `booted`, so use a pool member you hold. Each builds a small
native tool into the toolkit's ignored `.build` the first time, signs it ad hoc and rebuilds it only when
its source, flags or SDK change. Both drive private, undocumented simulator API: they are development
tooling, never part of an app, a package or a gate, and any Xcode can break them. A sent event does not
prove the app acted on it, so confirm the result from the app.

- **`scripts/duo-pose UDID DEGREES`** or **`scripts/duo-pose UDID orientation NAME`** folds, opens or
  turns an iPhone Duo simulator, as Device Hub's controls do. It runs its helper inside the simulator.
- **`scripts/sim-key UDID KEY...`** presses keys on the simulator's hardware keyboard, as a Mac keyboard
  attached to Simulator.app does. No Simulator window is needed. It runs its helper on the Mac, through
  CoreSimulator and SimulatorKit, as Meta's idb does. The keys reach whatever has keyboard focus, in order,
  each pressed down and let go.

```sh
scripts/sim-key UDID pagedown pagedown pageup home end
scripts/sim-key UDID 0x4b              # a keyboard usage (HID usage page 7), here Page Up
scripts/sim-key UDID shift+right       # holds Shift, presses Right Arrow, lets go of Shift
```

A KEY is one of these names, or a keyboard usage from `0x01` to `0xff` in hexadecimal. Names are lowercase:

| Names | Keys |
|---|---|
| `pageup`, `pagedown`, `home`, `end` | Page Up, Page Down, Home, End |
| `left`, `right`, `up`, `down` | the arrow keys |
| `return`, `escape`, `tab`, `space`, `delete`, `forwarddelete` | `delete` is Backspace |
| `a` to `z`, `0` to `9`, `f1` to `f12` | letters, digits and function keys |
| `control`, `shift`, `option`, `command` | the left-hand modifiers |

`sim-key` exits with one of these codes:

| Exit | Meaning |
|---|---|
| 0 | Every key was sent. |
| 1 | The helper could not be built, signed or run in time. |
| 2 | UDID is not a booted simulator of the selected Xcode's default device set. |
| 3 | The simulator's HID service cannot be reached: a framework, class or symbol is missing, the HID session did not open, or a send failed. Report the measurement as unmeasured, not failed. |
| 64 | An argument it does not take. Nothing was sent. |

**Checking `sim-key` on a new Xcode.** `scripts/sim-key-smoke` checks that its keys reach an app. Run it
on each new Xcode or simulator runtime, through admission, since either can break the private API:

```sh
qk admit --here -- scripts/sim-key-smoke                         # the newest iOS runtime, on iPhone-17-Pro
qk admit --here -- scripts/sim-key-smoke --device iPad-Air-13-inch-M4 --runtime iOS-27-2
qk run sim-key-smoke                                             # Queuekeeper's own lane, never in its gate
```

Its default runtime is the newest iOS runtime installed. A take of a kind the pool has no member of
creates one and warms its template, so name `--runtime` to reuse a member `qk apple simulator-pool list` shows.
It takes one pool member with `qk apple simulator-pool take` and serves a page with an autofocused text field
from 127.0.0.1 on a free port. It opens the page in the member's Safari with `simctl openurl`, then sends
`q k pageup pagedown home end right left up down 0x4b shift+right` with `sim-key`, one key at a time. The
page reports each `keydown` and `keyup` back to the server. Each key must arrive, down and up, within
`--deadline` seconds (15 by default). `openurl` often exits with a timeout (NSPOSIXErrorDomain 60) while
Safari loads the page anyway, so the check waits for the page to report rather than trusting that status.
It opens the page a second time before giving up. No Simulator window opens.

It prints `PASS KEY` or `MISS KEY: why` for each key and a verdict line. It releases the member however
it ends, after Ctrl-C or SIGTERM too, and prints whether it did. With `--results DIR`, by default the
lane's `QUEUEKEEPER_RESULTS_DIR`, it writes `sim-key-smoke.json` there, with the member, the runtime, the
Xcode version and every event the page reported.

| Exit | Meaning |
|---|---|
| 0 | Every key arrived. |
| 1 | A key was sent and did not arrive, `sim-key` failed, or the member could not be released. |
| 3 | Unmeasured: no member could be taken, the page never reported back, or `sim-key` exited 3. Not a failure. |
| 64 | An argument it does not take. Nothing was taken. |
| 128+N | Stopped by signal N, once the member was released. |

### Foreground runs

The Mac desktop plugin, which the Apple and Android plugins load, adds the foreground options and
`qk remote foreground`. A project that loads none of them does not have them.

A lane that needs a Mac's screen, keyboard, pointer, focus or speech, such as Mac VoiceOver or Mac
XCUITest, is marked `"foreground": true` with a heavy or exclusive resource. `qk run LANE` sends it to
another Mac whose settings take foreground work (`qk farm foreground NAME`), never to this one, and stops
with what the owner must change if that Mac is not ready.

```sh
qk remote foreground                     # report foreground settings, holder and waiting order
qk remote run LANE -- KEY=VALUE ...
qk remote admit --foreground -- COMMAND  # one command, under that Mac's foreground and admission
qk admit --foreground -- COMMAND         # on that Mac itself
```

Keep `osascript`, and any other command that sends Apple events to an app, inside a foreground run. macOS can
ask on that Mac's screen whether the sender may control the app, and the command waits for an answer that
nobody may be there to give.

`--exclusive` with `admit --foreground` holds the whole Mac for a timing measurement. `--app NAME` names
the app under test, as a lane's `"apps"` does.

Named foreground lanes and ad hoc foreground runs join the same FIFO reservation queue on the receiving
Mac once eligible. An earlier live waiter keeps its place even if another process polls the free
lease first. Cancellation and timeout remove that waiter's place; a proven ended process is omitted.
An unverified process keeps its place until its state can be established. `qk remote foreground`
reports the holder and waiting order without changing them. A run using an older toolkit that
started waiting before it could join the queue has no recorded place. If refused by the reservation
queue, follow its terminal result and submit the run again with the updated toolkit.

`qk remote foreground` exits 0 when the host is configured and reports whether new runs must wait for
a holder. A Local Network consent prompt can still block a configured host. Have the owner review
the prompt on that Mac before retrying. The name shown in the prompt is a display name. If the
requester is unclear, identify the app that asked before granting access.
Python's own local DNS lookups can need a separate grant even over SSH; see
[macOS Local Network privacy](#macos-local-network-privacy) for the identified requester, setup and
first-use check.

The report exits 78 when host settings need attention. An uncertain or orphaned lease exits 2 even when
the host is configured. The next foreground run there recovers it by itself when it can (see
[Recovering the foreground](#recovering-the-foreground)). The report gives the attended recovery
command, with the lease's revision, for when it cannot. It also exits 2 if the lease or its recorded
process cannot be verified.

#### Setting up a Mac for foreground work

These are the owner's settings, made once; Queuekeeper changes none of them. Every foreground run checks
them first and stops with exit 78 while one is missing.

1. **The account is logged in on the Mac's own screen**, with no other account switched in.
2. **The screen stays unlocked.** In Lock Screen settings, the screen saver and display sleep are never,
   with no password after either.
3. **Accessibility for commands over SSH.** In Privacy & Security, Accessibility, add and turn on
   `/usr/libexec/sshd-keygen-wrapper`, and System Events (`/System/Library/CoreServices/System Events.app`)
   too, since it posts the keys a run sends. `qk remote foreground` checks both grants. If it cannot
   read the System Events grant, check that Remote Login's commands can read the system TCC database.
4. **Screen recording for commands over SSH.** Add `sshd-keygen-wrapper` to the Screen Recording list.
   macOS also asks separately, per app path, to let an app "bypass the system private window picker",
   and may ask again once an approval's recorded date passes. So launch capturing runners from one stable
   path per Mac, under `~/Library/Application Support/queuekeeper/foreground-runners`, and have the owner
   allow it when macOS asks; `qk remote foreground` lists when each approval lapses. A lapsed approval
   does not always bring the prompt: macOS may extend it at the next capture without asking. A run that
   meets the prompt is unmeasured.
5. **XCTest automation without a password:**
   `sudo automationmodetool enable-automationmode-without-authentication`.
6. **No VoiceOver welcome dialog:**
   `defaults write com.apple.VoiceOverTraining doNotShowSplashScreen -bool true`.
7. **No Dictation offer:** `defaults write com.apple.HIToolbox AppleDictationAutoEnable -int 0`.

XCTest's "Automation Running" banner cannot be turned off with System Integrity Protection on. A session
VoiceOver stops at the banner is unmeasured, and a project's session runner runs it again a bounded
number of times. Builds signed ad hoc are unmeasured there; signing with a team needs that Mac's keychain.

Before dispatching a capture, look for the exact runner path in `qk remote foreground` on the intended
Mac. The stable path includes the project directory and the runner's `.app` name. A line for the SSH
command host covers that host's own captures. A line for a different runner path is a separate record.
If the runner's line is absent, plan an attended first capture so the owner can review the macOS prompt.
If it is lapsed, the next capture may raise the prompt or may not, so no attended run is needed first; if
that run ends unmeasured, look for the prompt on that Mac's screen. If the approval record cannot be read, its status is unknown. The foreground readiness
verdict covers the host settings and lease, while the approval lines report the recorded prompt dates.

To check the runner before a build, set `runner_path` to its absolute stable path on the receiving
Mac, then use the same host for both commands:

```sh
qk remote foreground --host HOST --capture-runner "$runner_path" &&
  qk remote run --host HOST LANE
```

The check exits 78 when the exact runner's record is absent or cannot be read. A lapsed record passes,
and its line gives the date. The check reads recorded prompt dates and leaves the macOS consent decision with the owner.

#### Running and waiting

- **Results.** A lane writes what must come back, transcripts included, in the folder named by
  `QUEUEKEEPER_RESULTS_DIR`. However the run ends, it comes back to
  `.build/queuekeeper/remote/LANE/results/` here. In a lane group each lane has its own folder, so read
  the variable rather than a fixed path. `qk remote admit` brings no files back: write outside the
  checkout and copy them, or make the work a lane.
- **Arguments** after `--` reach the lane's command. Check a session's steps here first with the
  project's own check; the lane checks them again there only after waiting for the screen.
- **One run holds a Mac's foreground at a time.** Requests wait in the foreground reservation's order,
  and a waiting run says who holds it and until when. It waits for up to the 5,400 seconds `qk run` waits
  for admission. A holder
  expected to finish after that deadline is judged at once: the waiter looks for 180 more seconds in case
  it ends early, then exits 75 naming the command to run again.
- **A hold's expected release is what the run can take.** An ad hoc `qk admit --foreground` or
  `qk remote admit --foreground` run expects to release its hold by its own `--time-limit` (2 hours
  by default), and a lane by its `timeout`; only a lane with no timeout falls back to 3 hours. A waiter
  judges the holder by that. The time counts from acquisition and can move later at the end of guard setup,
  so a driver that stops at its lease's release has its whole limit to work in. An agreed window on this Mac
  never moves. `qk remote foreground` and a waiting
  run say how long a holder has run past its expected release.
- **Keep one hold short.** A hold expected to last over an hour (`--time-limit` or a lane `timeout`
  above 3,600 seconds) prints a warning at admission, since every other foreground run on that Mac waits
  behind it. Nothing is refused, so recipes keep working. Do work that never uses the screen, such as
  builds, before taking the screen, or lower `--time-limit` or the lane's `timeout`, or give the
  reason, which silences the warning: `--hold-reason TEXT` for an ad hoc run, and for a lane
  `"holdReason": "TEXT"` beside its `timeout` in `queuekeeper.json`. A Mac whose Queuekeeper is older
  than this one refuses a configuration that sets `holdReason`, so update every Mac of the farm first.
- **A long hold that opens no app is reported.** When a run releases the foreground after over an hour
  and Queuekeeper saw no new app, and the session recorded no launched app, it prints a warning that the
  hold probably never used the screen and records it in the release's restoration. It is a sign, not
  proof: a run can use an app that was already running. Nothing is refused.
- **The foreground and heavy admission are coordinated.** A request eligible for the foreground waits
  for heavy admission in the ordinary admission queue while the screen remains free. A request waiting
  for another run's screen holds no heavy slot or place in the heavy queue. Once capacity is available,
  Queuekeeper claims the screen and retains both resources for the run. If the screen's reservation changes,
  Queuekeeper returns the capacity immediately and retries with the original arrival. The lease's expected
  release counts from acquisition, and its guards run only under the acquired lease. Builds and background
  tests keep running beside a foreground session under the usual admission rules.
- **Build before the screen.** A lane holds the foreground for its whole command, so a slow build
  belongs in a lane of its own first.
- **When the other Mac cannot be reached**, ask the owner for a window on this Mac's foreground (see
  Attended sessions, below) rather than ending on the stop.

#### What a foreground run cleans up

- **VoiceOver** is put back exactly as the run found it, however the run ends. VoiceOver on at the start
  is a valid state, not a sign of a failed run. A restoration that cannot be verified leaves the
  foreground uncertain, and Queuekeeper recovers it as
  [Recovering the foreground](#recovering-the-foreground) says.
- **Apps the run opened** are asked to quit before the screen is released, and never forced. On another
  Mac that means new apps from the Applications folders, built in the run's checkout, or recorded with
  `qk devices update mac-foreground --launched BUNDLE`; on any other Mac only the last two. Anything
  else new is left running and reported in the log and the entry's `appsQuit`. Windows the run opened in
  apps already running stay.
- **Windows created by a driver** can be recorded on its foreground lease. Capture the lease revision,
  application PID and process start, and an app-specific window token from the creation call. Use
  `qk devices record-window --owner SESSION --revision N --pid PID --start START --token TOKEN`.
  Use the process start from `ps -p PID -o lstart=`, stripping surrounding whitespace. Keep window
  titles and content out of the token. A successful recording advances the lease revision and does
  not close the window. If the revision is stale, verify that the same lease and window still belong
  to the run before using a newer revision.
- **Finder windows created through Queuekeeper** are closed before the foreground run releases the
  screen. Use `qk devices finder-window FOLDER` inside a foreground lane or a command admitted with
  `qk remote admit --foreground`; a Python driver can call
  `queuekeeper_mac_desktop.finder_windows.create(folder)`. The resident creator observes the window's
  destruction, closes only its own creation results, and verifies each close. It logs the result and
  records it under `finderWindows` on the lease. A window already destroyed stays retired even if a
  replacement has the same numeric ID. An unrelated window is left alone. If the observer or Finder
  process is lost, or the lease changes, cleanup reports what it left; persisted tokens are never
  replayed by a new observer. `record-window` alone still records evidence without closing a window.
  Windows with a tab bar, unlisted inactive tabs, or full-screen windows are left alone, with a
  reason, because their close button may affect other tabs or their chrome cannot be completely
  checked. Use standalone windows.
  A close dispatched without a verified destruction leaves the foreground uncertain and held.
- **Crash-report alerts** ("APP quit unexpectedly.") would take the run's clicks. For every foreground
  run Queuekeeper turns crash dialogs off and puts the exact setting back afterward, and clears any crash
  report on screen with Ignore or OK before and during the run. It never presses Reopen or Report…, and
  never touches a password or permission prompt. An alert it may not clear stops the run unmeasured
  (exit 3), naming it and where it sits. A failed run is unmeasured when a cleared alert for another
  process stood longer than one look; a crash of the app under test stays a failure. A driver can look
  between its own steps by running the desktop plugin from Queuekeeper's import path.

  ```sh
  PYTHONPATH="$(qk python-path queuekeeper_mac_desktop.crash_alerts)" \
    python3 -m queuekeeper_mac_desktop.crash_alerts check
  ```

  If crash dialogs are off with no run holding the screen, the owner puts them back with
  `defaults delete com.apple.CrashReporter DialogType`.
- **Notification Center windows** sit over every app. Under the foreground lease on another Mac,
  Queuekeeper closes each banner or alert with its own Close action before the run starts, never pressing
  one, clearing a stack or touching a permission request; one it cannot close stops the run unmeasured.
  It closes nothing on this Mac. `qk host notifications` lists them, exiting 0 when none is and 3 when one
  is; `qk host notifications --dismiss` closes them under a lease you hold.

#### Temporarily changing VoiceOver cursor tracking

The keyboard command VO-Shift-F3 switches temporary cursor tracking independently of the
stored VoiceOver Utility preference. A foreground driver must use an independently qualified
standalone helper to observe the effective state. `qk apple cursor-tracking read --helper PATH` reads and
records the original without changing tracking. `qk apple cursor-tracking set --helper PATH on|off`
registers that executable under the currently held Queuekeeper foreground lease, reads the
original state and journals the intended change before invoking the helper. It requires an
active run with the original VoiceOver enablement recorded. The helper accepts `read` and
`set on|off`, reporting exactly `CURSOR TRACKING on` or `CURSOR TRACKING off` on success.
Before each global input the helper calls `qk apple cursor-tracking check` using the exact loaded
Queuekeeper entry point and interpreter named in `QUEUEKEEPER_CURSOR_TRACKING_QK` and
`QUEUEKEEPER_CURSOR_TRACKING_PYTHON`, with the owner and authorization inherited from Queuekeeper. It sends a toggle only when its effective-state
observation proves a change is needed, and verifies the result. An unknown observation fails.
Exit 1 means the helper could not measure the state; exit 65 specifically reports contradictory
state evidence, such as a verified observation disagreeing with the requested transition. After a
pending change, this exit or a contradictory successful set/readback taints the journal: the helper
loses authorization to act, and automatic restoration cannot rely on it. The recorded original,
helper digest and pending intent remain for attended recovery, even if the same detector would
subsequently report the original.

The executable is retained with a digest beside the foreground record for recovery if the
checkout or run goes away. The foreground guard restores and independently verifies the
recorded effective state before restoring VoiceOver enablement. Abandoned foreground
recovery likewise restores tracking before enablement. If the helper is missing, changed or
unable to verify restoration, the lease remains held for recovery. A helper must be reviewed
and qualified on actual tracking-on and tracking-off controls before using this command on
a shared Mac. The journal's offline tests do not qualify a particular helper.

To run an experiment from a freshly enabled VoiceOver session, a different, qualified helper can
observe and change the synchronization checkbox in VoiceOver Utility. `qk apple cursor-tracking
configured-read --helper PATH` records the actual configured value; `qk apple cursor-tracking
configured-set --helper PATH on|off` requires original and current VoiceOver off, so a prior
active transient setting is never destroyed. Its helper accepts `read` and `set on|off` and
returns exactly `CURSOR TRACKING CONFIGURED on` or `CURSOR TRACKING CONFIGURED off` on success.
Both configured and effective journals retain separate helper digests, tokens, original values,
and transition intents. A configured helper calls `qk apple cursor-tracking configured-check` before
launching Utility, and `configured-check --utility-pid PID` before each action on that process.
The foreground run must be on an unattended farm Mac, with a known app baseline that did not
include Utility. The PID must identify the one running Apple Utility at its system bundle path.
This also lets recovery reuse and close the run's Utility after an interruption, without taking
one that was open beforehand. An unverifiable owner or process stops the helper.

Recovery restores the configured checkbox through its separate helper with VoiceOver off before
attempting any journaled effective-state restoration. Contradictory effective observations do
not prevent recovering that configured value; an unresolved effective state still keeps the
foreground lease held. A restored checkbox does not establish effective cursor tracking. Run
behavioral on/off controls in the freshly enabled VoiceOver session before claiming that result.

#### Recovering the foreground

A lease left orphaned or uncertain is held back from the next run for two reasons. No run may drive
the screen while an earlier run's work may still act on it. And what the earlier run changed must be
put back to the state it recorded at its start, and seen to hold, before another run starts. Otherwise
the next run would take, say, VoiceOver left on as its own baseline and keep it on. Queuekeeper checks
both by itself, so nobody needs to look at the Mac:

- **While the run lives, it puts right its own sessions' restorations.** A session whose restoration
  to VoiceOver's original state is not seen in time marks the lease uncertain. The run's own guard,
  which holds the lease, then restores that original over it, with up to three settled attempts,
  clears the uncertainty and releases. A session runner may also do this between sessions
  (`voiceover.state.recover_restoration`). A run waiting for the screen keeps waiting while the
  holder's process lives, whether the lease is uncertain or not.
- **Once the run's process is gone, the next foreground run recovers it.** The lease must have been
  held by a Queuekeeper run on that Mac, and its work must be proven stopped. That means its process
  has ended, no process it recorded as its own runs, and no process of the account still carries its
  lease in `QUEUEKEEPER_DEVICE_OWNER`. Any uncertainty must be an unverified VoiceOver restoration and
  nothing else. The next run then claims the lease at its revision. It reads VoiceOver, sets it back to
  the original that the dead run recorded under the same lease, and watches it hold. It quits the apps
  the run opened since its start, as the run's own release would have. Then it releases the lease,
  recording each check in the entry's `recovery` and its claim in `automaticRecovery`, and takes the
  screen itself. `qk remote foreground` keeps exiting 2 until that run comes.
- **Each VoiceOver transition is watched for a measured time.** The wait is five seconds stretched by
  the host's load (its highest in the last two minutes), or three times the slowest of the last 50 transitions to the same state on that Mac
  if that is longer, and at most 120 seconds. Each transition that is seen is added to
  `voiceover-transitions.jsonl` beside the device record.

Attended recovery remains only for what Queuekeeper cannot prove or put back. That covers a lease that
is not a Queuekeeper run's, any other uncertainty, a process still carrying the lease, an original not
recorded under the same lease, and a recovery that already failed. The next run refuses with the reason,
and `qk remote foreground` shows a failed automatic recovery. On that Mac, once the run's work has
stopped:

1. Put VoiceOver back as the run's `host.txt` recorded it, with Command-F5. If VoiceOver was quit
   through AppleScript, also run `defaults write com.apple.universalaccess voiceOverOnOffKey -bool false`
   and check that it reads 0.
2. Record it: `qk devices recover mac-foreground --by SESSION --revision N --verified "WHAT WAS
   CHECKED"`. From another Mac, add `--host HOST` after `recover`.

#### Attended sessions on this Mac

Foreground work runs on another Mac by default. A session on this Mac's screen happens only within a
window the owner agreed beforehand, under a reservation of `mac-foreground`:

```sh
export QUEUEKEEPER_DEVICE_OWNER=SESSION
qk devices take mac-foreground --owner SESSION \
  --purpose "Mac XCUITest of …" --release-by 2026-10-23T18:00:00Z
qk devices check      # at the start and before each action
qk devices update mac-foreground --owner SESSION --revision N --own PID
qk devices release mac-foreground --owner SESSION --revision N \
  --outcome "…" --restoration "…" --frontmost restored
```

- **`qk devices take mac-foreground`** reserves the screen until the end of the window agreed. It names no
  device, and prints the entry with the revision that `update` and `release` need. The foreground is always
  ask-first and takes no declaration: `take` reminds you to ask the owner, and cannot check that you did.
  It waits up to an hour while another session holds the screen, or for `--wait` seconds, and reserves
  nothing once `--release-by` has passed.
- **`qk devices check`** refuses unless the session holds the entry, it is neither orphaned nor
  uncertain, and its release time has not passed. A driver calls it, or `devices.require_foreground`,
  before each key, activation or focus change. `qk run --here` and `qk admit --foreground` check the same
  way.
- **Admission waits only as long as the window allows.** A foreground lane run with `qk run --here`,
  or a command with `qk admit --foreground`, waits for admission until the latest start that leaves
  room, before `--release-by`, for its run and the 165 seconds a run keeps for its end and
  restoration. Its run is the median of its last five admissions here, or before it has any the
  `timeout` its lane sets; a run with arguments, or with neither, counts as 30 seconds. Past that
  start it exits busy (75), saying when the window ends, and nothing runs, even on a free Mac.
- **A passed release time releases nothing.** The check refuses further work, and the session stops,
  restores and releases.
- **A new window is a new reservation.** Never extend one yourself.
- **The screen and the CPU are separate.** A timing measurement needs the reservation and exclusive
  admission; a functional UI test needs only the reservation.
- Record each app and runner you launch with `--own PID`. The release says whether the previous
  frontmost app was restored (`restored`) or the session no longer owned the screen (`not-ours`).
- Announce each start and when the owner can work again, guard every action by the exact app path and
  PID, and restore the original settings before handing back.

### Kept app builds

`qk apple app` keeps the last good build of a project's app on this Mac and runs it. After the merge queue
pushes a gated batch, it starts `qk apple app keep --after-landing` in the background, which builds the pushed
commit with `xcodebuild build` and keeps the product. The gate's own builds are test builds in a
checkout that is reused, possibly on another Mac and never for a device, so none of them is kept. A
build that fails keeps nothing, and a docs-only or ungated landing keeps no build.

```sh
qk apple app run              # open the newest kept Mac build, building origin/main first if it is newer
qk apple app run --device KEY # install and launch on a registered device
qk apple app run --ipad       # install and launch the device build on the paired iPad (or --iphone)
qk apple app keep [--commit SHA] [--platform mac]   # or ios
qk apple app status           # the kept builds, and how far each is behind origin/main
```

- `qk apple app run` refuses while another copy of the app runs from somewhere else, such as a gate's test
  host, and names it; `--replace` quits it, which fails that gate's run. `--no-build` runs the kept build
  as it is. It uses the owner's screen, so run it only when asked.
- `--device KEY`, `--ipad` and `--iphone` run as a device pass. The latter two select the keys `iPad` and
  `iPhone`; use `--device KEY` for another registered key. When the command takes the device, it does not silence its
  notifications, so no notification shortcut runs around the install and launch, and the launch leaves the app in
  front. When it uses your reservation, it leaves your reservation held, with whatever notification state it has. The app is left running in front for the owner. Use `--iphone` only when the owner has
  asked or agreed.

**Probe builds.** A diagnostic may need a build that never lands, such as the app with one added
logging line or a dependency pointed at a local copy. Build and run it from the worktree that holds
the change:

```sh
qk apple app build [--platform ios]      # build this working tree as it stands; prints the .app's path
qk apple app run --ipad --app PATH       # install and launch that .app (or --iphone)
qk apple app run --ipad --here           # both in one command
```

- `qk apple app build` runs the project's `prepare` steps and the platform's `settings`, such as
  `DEVELOPMENT_TEAM`, in the environment `qk` gives its lanes (folders such as
  `APPLE_ENGINEERING_ROOT` included). The build runs through `qk admit --here` into a build folder of
  that checkout's own in the store, so it never touches the kept builds, and nothing is kept.
- `--app` takes any `.app` built for the platform: for `--ipad` or `--iphone`, a device build (for
  `generic/platform=iOS`), not a Simulator or Mac build. Its bundle identifier must be one the project's
  kept or probe builds have; otherwise it is refused, with the reason.
- A probe build runs under the same device pass as a kept build: the take, the silenced
  notifications, the launched-app record and the release.
- `qk disk` lists each checkout's probe builds as a cache, deletable once idle.

Configure it with `app` in `queuekeeper.json`:

```json
"app": {
  "project": "Name.xcodeproj",
  "configuration": "Debug",
  "prepare": ["xcodegen", "generate", "--quiet"],
  "mac": {"scheme": "Name"},
  "ios": {"scheme": "Name", "settings": {"DEVELOPMENT_TEAM": "TEAMID"}}
}
```

- `project` or `workspace` (one of them) is a path inside the checkout; `directory` is where the build
  runs, by default the checkout's top. `prepare` is a command run there before each build, as an argument
  list, or a list of argument lists run in order, such as
  `[["xcodegen", "generate"], ["pod", "install"]]`; the first to fail stops the rest and the build. Each
  command's output goes to its own log beside the build's.
- `mac` and `ios` each name the `scheme`, and optionally the `product` (when the build makes more than
  one app) and `settings` for xcodebuild's command line. `configuration` defaults to Debug.
- `afterLanding` on each platform says whether the queue keeps it after each landing: by default the Mac
  build yes, the device build no (it is built when a device asks). Each keep is one admitted build on
  this Mac.
- **Signing.** The device build uses `-allowProvisioningUpdates`, which needs the signing team, an Apple
  Account signed in to Xcode on that Mac, and every target, extensions included, signing automatically.
  XcodeGen writes no `CODE_SIGN_STYLE`, so set `CODE_SIGN_STYLE: Automatic` in the spec; choosing the team
  in Xcode does not survive `prepare`.

Everything lives under `~/Library/Application Support/queuekeeper/apps/NAME/`: a locked `source/`
worktree, each platform's DerivedData in `derived/` (kept warm, listed by `qk disk` once idle), the
newest two builds per platform in `kept/`, and each build's log in `logs/`. `NAME` is the `name` in
`queuekeeper.json`, so [a renamed project](#changing-a-projects-name) gets a new folder.

### Private GitHub release archives for SwiftPM

GitHub answers the download URL of a private repository's release archive with 404, even with a token,
so SwiftPM cannot fetch a binary target from one. The Apple plugin fetches such archives through
GitHub's API and puts them in SwiftPM's artifact cache, where SwiftPM finds them. Name the packages in
`queuekeeper.json`:

```json
"githubArtifacts": ["StaticSVG", "."]
```

Each entry is a dependency's identity in the project's `Package.resolved`, or `.` for the project's own
`Package.swift`. Before each admitted lane, group or `qk admit` command, on the Mac that runs it,
Queuekeeper reads the package's manifest at the exact commit that `Package.resolved` pins, as text and
without running it, and downloads each release archive it names. A `self` lane prepares nothing, since it
is not admitted. A project without the key is unaffected.

- **What is checked.** Each archive must match the SHA-256 that the manifest pins before it enters the
  cache, and one already there is checked again. Bytes that do not match stop the run and are left as
  they are. No manifest, pin or published archive is ever changed.
- **What the manifest must say.** The target gives its `url` and `checksum` as literal strings, one after
  the other, and the URL is a `.zip` of a github.com release. A named package with no such target stops
  the run.
- **Credentials.** `GH_TOKEN` or `GITHUB_TOKEN`, then `gh auth token`, then Git's credential helper for
  github.com, never with a prompt. The token needs read access to the repository, on every Mac that
  builds. It goes to GitHub's API alone, not to the storage GitHub redirects to, and is never printed.
  An archive already in the cache needs none.
- **When GitHub cannot be reached.** A request whose connection fails, also partway through a download,
  is made again up to three times, after 2, 5 and 10 seconds, and the output says so. No try starts more
  than two minutes after the first, since the run holds its slot meanwhile. An HTTP error such as 401 or
  404 stops the run at once.

To prepare them by hand, as for a build started outside admission, or one that keeps its packages in a
cache of its own (SwiftPM's `--cache-path`, Xcode's `-packageCachePath`):

```sh
qk apple github-artifacts                      # what githubArtifacts lists
qk apple github-artifacts StaticSVG --cache-path .build/packages
```

SwiftPM names a cached archive by its URL in a way it does not document, read from SwiftPM 6.2 to 6.4.
After a new Xcode, resolve once with an empty cache: a warm cache does not show that a download works.

### Unity editors

A project that lists the Unity plugin runs its editor unattended. Unity's lock, `Library/`, `Temp/` and
its Pipeline server are all per project path, and each Git worktree is a separate path, so each worktree
may have its own editor open. The cost is a cold `Library/`: a new worktree's first editor imports every
asset and compiles every shader. Reuse worktrees, and let `qk disk` reclaim idle ones.

What sessions on one Mac share:

- **The GPU.** A time measured while another run uses it is void, so run measurements in an exclusive
  lane.
- **An editor in Play mode**, which keeps simulating unfocused and which admission cannot see. An
  exclusive `"unity": true` lane ends unmeasured while one plays on that Mac.
- **The licensing helper**, which the plugin stops when no editor is running before it starts one.
- **Pushes.** A pre-push hook that runs the tests starts a batch editor, so ask a session that is
  measuring to hold its pushes too.

A batch run needs the project lock, which an open editor holds:

```sh
qk unity closed -- ./tools/verification/check.sh --gates
```

closes the project's editor, runs the command, and opens the editor again. It never force-kills; an
editor that will not close, say for unsaved changes, ends the run unmeasured. A lane that runs the editor
says `"unity": true`, and Queuekeeper checks on the Mac that runs it that a batch run can start; when it
cannot, the lane ends unmeasured rather than failed.

`qk unity ready`, `test`, `closed` and `run` check the batch license in the session that runs the
command. If the editor's licensing client cannot confirm the batch entitlement, they exit 3 with
the reason before starting work. To check a receiving Mac without starting Unity, run
`qk remote admit -- qk unity ready -- true` ([Batch licensing](../plugins/unity/src/queuekeeper_unity/README.md#batch-licensing)).

To restrict placement to Macs with verified batch licensing, add `"labels": ["unity-license"]` to
the named lane. Verify licensing with an admitted batch run in the session context the lane uses
before [labeling the Mac](../plugins/unity/src/queuekeeper_unity/README.md#lanes). For a one-off
command that starts Unity, use `qk admit --label unity-license -- COMMAND` so admission can place
it on a verified Mac. Add `--here` to keep it on this Mac, or use
`qk remote admit --label unity-license -- COMMAND` for an explicit dispatch. Plain admission
cannot tell which commands start Unity.

A second session on a Mac:

1. Create the worktree, and open its editor with `qk unity open --ensure` when needed, expecting a cold
   import the first time.
2. Run `qk host editors` before driving any editor, to see which are open and which is in Play mode.
3. Keep at most one editor in Play mode, and run measurements alone, in an exclusive lane.

## For agents

Most of Queuekeeper's users are AI agents, so its output is written to be acted on without a
person reading it. Nothing prompts: commands are meant to run in the background and be followed
to their result.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Passed or landed; for `queue result` and `queue logs`, the read succeeded |
| 1 | Failed or came back; for `queue logs`, the log is unavailable or the cursor is stale |
| 2 | Usage or configuration error |
| 3 | Unmeasured |
| 4 | Failed before any test started |
| 70 | Queuekeeper itself could not start (a plugin did not load), so nothing ran |
| 75 | Busy, held, or the wait reached its limit; from `qk queue status --idle`, the queue is not idle. From `qk land --wait` it does not say that the commit is queued: read the last line or `queued` in `--json` |
| 78 | A Mac is misconfigured or no executor can meet the requested isolation |
| 127 | A lane's command could not start, or `qk unittest --python` named no usable Python |

### Output

- **Every run ends with fixed status lines**: the verdict, test counts, up to twenty failing
  tests with file and line, and the path of the full log. A run that failed without naming a test
  also quotes its command's last lines.
- **Refusals** say what did not run and the command to run next.
- **JSON** is available from `land`, `queue add`, `queue wait`, `queue result`, `queue status`,
  `queue inbox`, `queue confirm`, `queue logs`, `queue doctor`, `queue health`, `queue placement`, `queue events`,
  `queue estimates`, `queue activity`, `queue log-summary`, `queue trends`, `admissions now`, `checkpoint-hold` and `doctor`.
- **`qk queue status --idle`** answers by exit status: 0 only when nothing is queued, testing or
  passed and no worker runs, or the one that runs only waits to move the shared checkout, and 75
  otherwise.

An agent that cannot keep a command running in the background can use the
[MCP server](../plugins/mcp/src/queuekeeper_mcp/README.md) instead, which offers `land`,
`queue wait`, `queue result`, `queue status` and `queue logs` as tools, with progress while it
waits.

### Following a landing

`qk land --wait` follows a commit to its result, so start it in the background and let its end
wake you.

- **While it waits**, it prints a line each time the entry's situation changes: waiting behind a
  round, gating on a Mac, a failed gate's tests rerunning alone (each rerun, its log and what it
  waits for), halved in a bisect, passed and waiting for the push. When nothing changes, a
  `heartbeat:` line comes at most every five minutes. Each progress line includes the same
  landing range as `qk queue status` or the reason an estimate is unavailable. With `--json`,
  these lines go to stderr.
- **A send-back ends the wait within seconds**, naming the conflicting files and entries, or the
  failed tests and the log.
  When a failed `gate` and the passing queue gate that tested and published its exact
  `origin/main` base identify different clean Queuekeeper revisions, the send-back names both.
  Without that queue evidence, it can compare a kept passing run of the same lane at that base.
  Use the difference as a lead when investigating the failure.
- **A gate running past its usual time** shows `timing: warning: ...` in these lines. A lane stopped
  by a limit prints a `queuekeeper notice:`. Do not raise a `timeout`, stall bound or timing threshold
  just to make the gate pass; find what made it slower, or after a deliberate change to the lane's
  work run `qk timing stale LANE --reason WHY` ([Time limits](#time-limits-and-the-gates-budget)).
- **A repository with no `main` yet** takes its first landing the same way, and that landing
  creates `main`. A commit the queue cannot use for it is refused with exit 1, saying why
  ([A project's first landing](#a-projects-first-landing)).
- **An interrupted wait withdraws nothing that was queued.** Once the output says `queued ID` or
  `ID already holds COMMIT`, the worker tests and lands the entry whether or not anyone is
  waiting. Pick up the result with `qk queue wait ID`, which behaves like `qk land --wait`, or
  find it in `qk queue status`. Queue the commits again only after confirming the entry came back
  or was never queued.
- **A commit refused for entries ahead is not queued while `qk land --wait` waits for them.** Every
  line of that wait says so, for example
  `heartbeat: COMMIT is not queued; it waits for ID, which waits behind round ...`. Once those
  entries settle, it checks again and queues the commit by itself. If the wait ends first, with exit
  75 or by a signal, the last line begins `COMMIT is still not queued` and gives the command to run
  again. `qk queue wait` on the entry ahead follows that entry only, and never queues yours.
- **Running `qk land BRANCH --wait` again** while the branch's entry is still queued adds nothing:
  it prints `ID already holds TIP (STATE)` and follows that entry. A branch with new commits
  replaces its earlier entry instead.
- **A refused entry because the queue is closed** gets `state: refused` and
  `reasonCode: "queue-closed"` in `--json`. Wait for the queue to reopen, then land again.
- **A branch behind `main`'s configuration** is refused with exit 1 when `origin/main`'s
  `queuekeeper.json` changed after the branch left `main`, and the branch's Queuekeeper can't read
  the new file, for example because it uses a key added since. `--json` gives
  `reasonCode: "behind-main"`, `action: "rebase"`, `retryable: true` and the suggested command
  `git rebase origin/main`. Rebase, then land again
  ([When main's configuration can't be read](#when-mains-configuration-cant-be-read)).
- **A branch built on a rewritten `main`'s old history** is refused with exit 1. `--json` gives
  `reasonCode: "rewritten-main"`, `responsibleParty: "session"`, `action: "rebase"`,
  `retryable: true` and the suggested `git rebase --onto origin/main COPY BRANCH`. Run it,
  cherry-pick any of your commits the refusal lists, then land again
  ([Checks before queuing](#checks-before-queuing)).
- **A branch holding commits that already landed**, whose other commits conflict with
  `origin/main`, is refused with exit 1. `--json` gives `reasonCode: "already-landed"`,
  `responsibleParty: "session"`, `action: "rebase"`, `retryable: true` and the suggested
  `git rebase --onto origin/main LANDED BRANCH`. Run it, settle the conflict, then land again.
  Without a conflict, `qk land` leaves the landed commits out by itself.
- **A landing deletes its branch** when it can prove the branch landed, and says
  `queue: deleted branch NAME at TIP: ...; restore with git branch NAME TIP`, or
  `queue: kept branch NAME: WHY`. The usual reason to keep it is that your worktree has it
  checked out. `qk land --wait --detach-landed` deletes it anyway once it is proven landed, by
  detaching your worktree without changing a file. Otherwise the next worker to
  start deletes it once no worktree has it checked out. `--json` gives the same as
  `branchCleanup` ([Cleaning up after a landing](#cleaning-up-after-a-landing)).
- **Each project lands in its own repository.** To land a commit in another project's queue, use
  `qk land --repo NAME BRANCH --wait`.
- **`qk queue status` shows the whole picture.** For a gate on another Mac, read the lane's own
  log there before calling a landing stuck.

### Structured results and recovery

`qk land --wait --json` prints one JSON result on standard output, with progress on standard
error. `qk queue add --json` returns the new entry at once, and `qk queue wait ID --json` follows
an existing one. The results of `land` and `queue add` have `queued`: true when the queue took the
commit, with the entry's `id`, and false when nothing was queued, as for a refusal, an error or a
commit `main` already holds. A `qk land --wait` that ends while it still waits for entries ahead has
`queued: false`, `state: "waiting"`, those entries in `waitsFor`, and the command to run again last
in `recovery.suggestedCommands`. If a signal ended that wait, the result is still printed, with
`reasonCode: "wait-interrupted"` and an `exitStatus` of 128 plus the signal's number, before the
signal ends the command. With one ID, `qk queue wait --json` writes that entry's result; with several,
`{"schemaVersion": 1, "entries": [...]}`, one result each. Exit statuses are the same as in text
mode.

`qk queue result ID --json` reads any entry, including old ones, without starting a worker. It
exits 0 whenever the lookup succeeds, so check `state` and `terminal` for the outcome (an unknown
ID exits 2). Use `queue wait` when the exit status must reflect the verdict.

An entry's result names its `commit`, `landedAs`, failure details, the entries it fails together
with (`conflictWith`, empty for others), test counts, flaky tests (`flakes`), timing warnings and limit notices
from its logs (`timing`) and the run's artifacts. A missing or pruned artifact is listed with
`available: false`. Results carry `schemaVersion: 1`; tolerate added keys and unknown states.
When a landed entry has fresh, clean execution receipts from passing whole queue gate lanes,
`gateExecution` gives the `testedRevision` and the `toolkitRevision` for each recorded lane,
keyed by lane name. A tested revision can differ from the published commit when the queue
carries a verdict over a move of `main`. The field is absent when no execution receipt
establishes those revisions. For isolated lanes, `gateExecution` also holds the verified environment
receipt, and `environmentAttempts` identifies separate attempts, including failures, their physical
Macs and cleanup state.

Every result has a `recovery` object that says what to do next:

| Key | Meaning |
|---|---|
| `reasonCode` | A category such as `queue-held`, `wait-limit`, `wait-interrupted`, `entry-failed` or `publication-unverified` |
| `responsibleParty` | `owner`, `session`, `unknown`, or null when no action is needed |
| `retryable` | Whether the same operation can simply be repeated |
| `action`, `message`, `suggestedCommands` | The next step, with commands as argument lists |

A held queue suggests a diagnosis, never a blind resume. An expired wait leaves a queued entry
queued and suggests following it again; one that ended before the commit was queued (`queued: false`)
suggests landing it again.

A waiting entry whose push got no answer has `reasonCode: "publication-unverified"`, and its
`publication` object has `status: "unverified"` and the pushed `heads`. (`status: "pushing"`
means a push is in flight right now.) The worker settles the entry by fetching `origin/main`, so
follow it with `qk queue wait ID --json` and never submit it again. If the queue is held as well,
the advice is the hold's, since the next round can't check until the hold's cause is fixed.

### Claude Code's hooks

`qk agents setup` installs these in `.claude/settings.json`, and with `--guard` also
[for Codex](#codexs-hooks). Each reads the event's JSON on
standard input, answers in Claude Code's hook format, and exits 0 whatever goes wrong, so a hook
never stops a session.

**`qk hook session-start`** tells a starting or resumed session what became of the entries its
worktree or branch queued earlier. Of each branch's entries it reports the newest when it is
still waiting, with the hold when the queue is held, or came back in the last fourteen days and
is still in the queue's records. Each line gives the reason and the entry's
`recovery.suggestedCommands`. An entry queued from the same folder on another branch belongs to an
earlier session that used the folder, so it is left out unless the checkout is on no branch, as in
a rebase. It also adds one line when the `AGENTS.md` or `CLAUDE.md` block is intact but is not the rule this
version of Queuekeeper writes for the project's `integration`, naming `qk agents setup`. The line
tells a session not to run `setup` itself, as every session would at once, but to mention it to
the owner, and to refresh the block only if its task is agent setup. A block someone edited gets no
line, as `setup` leaves it alone. The comparison reads the two files and runs no extra command. It
says nothing otherwise, and never creates a queue.
`qk queue remove ID` silences an entry that came back and is no longer wanted. The hook is:

```json
{"SessionStart": [{"hooks": [{"type": "command", "command": "qk hook session-start", "timeout": 15}]}]}
```

**`qk hook pre-tool-use`**, with the matcher `Bash`, refuses a command that would land on `main`
by hand. It reads the target checkout's fetched `origin/main` configuration or, for a first
landing, the branch's configuration. It points the agent to `qk land --wait` or to the
configured pull request process. If the target checkout or its integration mode is unknown, the
guard refuses the detected change and asks a person to follow that repository's integration rules.

The hook checks these changes.

- `git push` to `main`: a refspec whose destination is `main`, `--all` or `--mirror`, or a bare
  push from `main` or from a branch whose push destination is `main`;
- `git merge` or `git pull` on `main`, except a fast-forward to the remote's `main`:
  `git merge --ff-only` to a commit that the remote-tracking `main` (its upstream, or else
  `origin/main`) already holds, such as `git merge --ff-only origin/main`, or `git pull --ff-only`
  from that remote's `main` (`--ff-only` may come from `pull.ff=only` instead). Options that change
  only what is printed or fetched may join them; `git merge --abort`, `--continue` and `--quit` also
  pass;
- moving `main` with `git update-ref` or `git branch -f`;
- `gh pr merge`;
- in a project with `"integration": "pull-request-queue"` and `local`
  [validation](#validation-modes), adding the queue's label to a pull request, the person's approval: `gh pr edit` or `gh issue edit` with `--add-label`,
  `gh pr create` or `gh issue create` with `--label`, and a `gh api` write to an issue's or
  pull request's labels or GraphQL's `addLabelsToLabelable`. Taking the label off passes. When
  `origin/main` says `hosted` or `combined`, adding the label passes; the guard does not check
  whose pull request it is.

It also refuses a `while` or `until` loop that runs `sleep` while it polls for a Queuekeeper run,
with `pgrep`, `ps`, `grep` or another check naming `qk` or `queuekeeper`, or for a Claude Code
background command's output file. Such a loop never ends when its check matches another
session's run. The refusal points the agent to `qk queue wait ID`, `qk progress`, and the
notice a background command gives when it ends.

It refuses `tail -f`, `-F` or `--follow` piped into a reader that stops at its first match or
after a few lines: `grep` (or `egrep`, `fgrep`, `rg`) with `-m`, `-q` or `-l`, `head`, `sed`
with `q`, or `awk` with `exit`. `tail` notices that its reader has gone only when it next writes,
so when the match was the file's last line, as a run's summary is, the command never ends and
stays a running background task in Claude Code, holding open the session or subagent that started
it. `tail -f` into a reader that keeps reading, such as `grep --line-buffered`, passes.

In a project that sets [`simulatorPool`](#the-simulator-pool), it refuses `simctl create` and
`simctl clone`, run through `xcrun` or not, since nothing reserves, accounts for or cleans up a
simulator made outside the pool. The refusal gives the `qk apple simulator-pool take` command to use. It
also finds them after `qk admit --`, in a command substitution, and in a script that a
here-document writes. Every other `simctl` command passes, as do Queuekeeper's own commands, which
create pool members themselves. `boot`, `erase` and `delete` on a device your session does not hold
pass too, because the guard sees a variable's name where the device will be. The guard reads only
the agent's shell commands: a simulator tool of an MCP server goes past it, so the
[rule](#tell-your-agents) tells agents to give such a tool the UDID that `take` printed.

It reads each command of a line, follows `cd`, `git -C` and `sh -c`, and judges a push or merge
after a `git switch` or `git checkout` in the same line by the branch switched to. Where it
cannot read that branch, it judges by the one checked out now, and says so. It skips redirections,
variable assignments and `sudo`. It is a guard rail against a mistake, not a security boundary,
and lets through what it cannot parse. Set `QUEUEKEEPER_GUARD=off` in the environment Claude Code or
Codex runs in to turn it off for a session.

### Codex's hooks

`qk agents setup --guard` merges the same two hooks into the project's `.codex/hooks.json`, after any
the project has there. Codex gives a hook the same input as Claude Code and honors the same refusal, as
its [hook documentation](https://learn.chatgpt.com/docs/hooks) says. In a live session of version 0.177.3,
the guard refused `git push origin main`.

**Codex skips the hooks until a person has done two things**, and the guard refuses nothing before that:

1. Trust the project in Codex.
2. Run `/hooks` in Codex, and review and trust each hook. Codex skips a hook that has changed since,
   such as after a setup with another `--launcher`, until someone trusts it again.

`qk agents check` shows whether the hooks are in the file. It can't see whether you trusted them.

- **In a linked worktree**, Codex reads the hooks from the main checkout's `.codex/hooks.json`, and only
  when the worktree has a `.codex` folder too. Land the file and update the main checkout before you
  rely on the guard.
- **What the guard sees** is each shell command Codex starts. It doesn't see text sent to a command that is
  already running.
- **If hooks are off** in Codex's configuration (`hooks = false` under `[features]`), these don't run either.
- **If the project keeps hooks in `.codex/config.toml`**, Codex runs both sets and warns as it starts that
  one file is better.

### Reading logs without losing earlier output

Agent tools often shorten terminal output, and `tail` hides the first failure. Keep the entry ID
and use `qk queue result ID --json` for the verdict and failure summary. To read the full log in
pieces, start at the beginning and pass each returned cursor back unchanged:

```sh
qk queue logs ID --json --limit 16384
qk queue logs ID --json --cursor CURSOR
```

- Each response has `content`, `nextOffset`, `nextCursor`, `hasMore`, `waitingForBytes` and
  `terminal`. Keep each chunk's `content` before moving on.
- **Read on while `hasMore` is true and `waitingForBytes` is false, then stop.** Do not stop on
  `nextCursor`: every successful read has one, at the log's end too, and passing it back at once
  returns an empty chunk at the same offset until the log grows.
- `hasMore` says that the file held bytes past `nextOffset`, the byte offset this chunk ended at.
  `waitingForBytes` says that all that is left is the start of a character that is not yet written
  in full, so reading again at once returns nothing.
- Stopping means you have all that could be read then, not that the log is finished: `terminal`
  says whether the entry has settled. While it is false, save `nextCursor` and pass it back later,
  as after `qk queue wait ID` returns, to read only what was added. Do not poll an unchanged log.
- A cursor fails with `log-cursor-stale` if the file is replaced or truncated; start over
  explicitly.
- `--artifact KIND` or `--artifact PATH` picks one of the entry's listed logs. A cursor stays with
  the log it was read from; a later round or rerun writes a log of its own, listed in `artifacts`.
- Isolated reruns are listed as `rerun-log` artifacts from when each attempt starts through
  settlement, including failed and unmeasured attempts. Select a full path when several are listed.
- A successful read is not evidence that the gate passed.

This appends what a log holds now, and returns where to read on from:

```python
import json
import subprocess

def read_available(entry, log, cursor=None):
    """Write what can be read now to log; return (cursor, whether the entry has settled)."""
    while True:
        command = ["qk", "queue", "logs", entry, "--json", *(["--cursor", cursor] if cursor else [])]
        done = subprocess.run(command, capture_output=True, text=True)
        page = json.loads(done.stdout)
        if done.returncode: raise RuntimeError(page["message"])
        log.write(page["content"])
        cursor = page["nextCursor"]
        if not page["hasMore"] or page["waitingForBytes"]: return cursor, page["terminal"]
```

### Next actions and the outcome inbox

`qk queue result --json` and `qk queue status --json` also carry `nextAction`: the single command
to run next, as `{"command": [...], "message": "..."}`, or null when nothing is left to do. For an
entry still waiting it follows the entry, or diagnoses the hold. One sent back reads its log
(`failed`) or rebases onto `origin/main` (`conflict`), and the message says to fix, commit and land
again. One landed or removed is confirmed, which takes it out of the inbox. Status's `nextAction`
is for the session asking: a hold comes first, then this worktree's or branch's unconfirmed
outcomes, then its entry still waiting.

`qk queue remove ID --why TEXT` records the reason as the entry's `removedWhy`, which
`queue result`, `queue wait`, `queue inbox` and the `recovery` message say. Give one whenever you
remove another session's entry.

#### The outcome inbox

A session that died, or lost its entry ID, recovers with `qk queue inbox --json`. It lists the
entries of this worktree or branch whose outcome nobody has confirmed: `landed`, `sent-back`
(failed or conflict), `removed`, and `held` for an entry waiting in a held queue. Only the newest
entry of a branch counts, since landing a branch again replaces its earlier entries, and a settled
outcome leaves the inbox after 14 days.

```json
{"schemaVersion": 1, "operation": "queue.inbox", "branch": "fix-parser",
 "nextAction": {"command": ["qk", "queue", "logs", "qk1093-fix-parser", "--json"], "message": "Read the failing run's log, ..."},
 "entries": [{"id": "qk1093-fix-parser", "state": "failed", "outcome": "sent-back",
              "subject": "Fix the parser", "branch": "fix-parser", "settled": 1795000000.0, "landedAs": null,
              "reason": "The gate failed", "recovery": {"reasonCode": "entry-failed"},
              "nextAction": {"command": ["qk", "queue", "logs", "qk1093-fix-parser", "--json"], "message": "Read the failing run's log, ..."}}]}
```

Both `nextAction` and `recovery` are abbreviated here; the real command also names `--project`.

`qk queue confirm ID` acknowledges one outcome and exits 0, or 1 for an entry still in the queue.
Confirm a landing or removal once you have acted on it; fix a send-back and land again, which
replaces it. Removing your own entry confirms it, since your session already knows.

The dashboard's Now tab with **All repositories** selected includes an **Owner inbox**. It
lists current queue holds and unconfirmed failed or conflicted entries across readable repositories,
prioritizing owner holds, holds of unknown responsibility, then session work. Each row names its
responsible party, says why in one sentence, and links to the queue, entry or log, which have the rest,
with the suggested recovery command to run from that project’s checkout. A
cleared hold disappears, and a send-back leaves when confirmed, replaced by a newer submission of
its branch, or 14 days old (the outcome inbox's retention). A queue that cannot be read is counted
separately; a flaky-test notice alone is not an outstanding outcome.

### Verifying

Every verification run goes through admission, so it takes a slot and shows in
`qk admissions now`:

- `qk unittest -s tests NAME...`, where NAME is a module, class or test;
- a lane, `qk run LANE -- FILTER`;
- any other command, `qk admit -- COMMAND`.

Never run `python3 -m unittest` directly, however small the run. It takes no slot, so other work
waits behind load nobody can see, and it misses `qk unittest`'s summary, logs, progress and the
suite's own setup. Only a test of a runner itself uses `--unadmitted`
([Admission](#admission)).

`qk run --expect N LANE -- FILTER` checks that exactly N tests *executed*. Skipped tests don't
count: if executed plus skipped make N, the run is unmeasured (exit 3), and any other count fails
(exit 2). The message says which N would count what ran.

### Stubbing Queuekeeper functions in tests

When you stub a Queuekeeper function in your tests, build its result with the type it exports (for example
`MuteHold(seconds=..., unmuted=..., published=...)`), never a bare tuple, so a renamed or removed field fails
your own tests.

### Long runs

Keep a long run's progress readable while it runs:

- **Write its output to a file**, `COMMAND > FILE 2>&1`, as a background command, and trim when
  reading. Never pipe a long run through `tail` or `head`, which print nothing until the end.
- **Run `qk land --wait` with no redirect or wrapper**, as a background command, whose output file
  and exit status already hold the result. A permission rule such as Claude Code's
  `Bash(qk land *)` may not match a redirected or wrapped land.
- **Give each run a file of its own.** Sessions or subagents that share a scratch folder must not
  share a file name in it: one that reads `gate.log` beside another's can take that run's result for
  its own. A landing's `--json` record names its entry in `id`; check it is yours.
- **`qk unittest` keeps its own progress.** Its first line names the folder, under
  `.build/queuekeeper/runs/`, where `progress.log` gains a line as each test process ends.
- **`qk progress`** reports on a run from another shell: what it runs, how long, the tests
  finished and failed, and when it last moved. `qk progress FOLDER` reads one run, and `--all`
  reads every one kept. A run on this Mac counts as running whichever of the Mac's names it
  recorded, with or without `.local`. When this Mac slept during a run, or since it last moved,
  the time beside it says how much of it was awake and how long the Mac slept.

`qk run` keeps each lane's log in `.build/queuekeeper/LANE/run.log`.

## Watch the queue

`qk queue status` says what is waiting and why. Three optional features show more. Each is off
until you turn it on, and each can be turned off without affecting the queue:

| Feature | What it gives you | Command |
|---|---|---|
| `watch` | A live view of the queue in the terminal | `qk watch` |
| `notify` | A banner, command or webhook when the queue needs you | `qk notify` |
| `dashboard` | A read-only web page of every queue and Mac | `qk dashboard` |

```sh
qk features status            # each feature, and whether it is on
qk features enable notify
qk features disable notify
```

These settings belong to you and your Mac, not a project, so they live in
`~/Library/Application Support/queuekeeper/visibility.json`. Setting
`QUEUEKEEPER_VISIBILITY=off` turns every feature off for commands that see it.

### The watch feature

`qk watch` redraws the queue in the terminal every two seconds: what it is doing, each running
gate, what waits, what settled recently and the latest events.

```sh
qk features enable watch
qk watch                  # live, until Ctrl-C
qk watch --once           # print once
qk watch --interval 5 --events 20
```

### The notify feature

Notify tells you when the queue needs you, without slowing the queue.

```sh
qk features enable notify
qk notify status          # each rule and channel, and whether it is on
qk notify test            # send a test notice through each channel
qk notify check           # look for a stuck queue now
```

**Rules** choose what you hear about:

| Rule | Tells you when | Default |
|---|---|---|
| `held-owner` | The queue stopped for a cause only you can fix | On |
| `held-session` | The queue stopped for a cause an agent fixes | Off |
| `main-broken` | The queue stopped because `main` itself fails a test, so nothing lands until it is fixed | On |
| `came-back` | An entry failed its gate or conflicts with `main` | On |
| `stuck` | A gate is stuck, the queue's doctor finds the queue stuck, or `qk doctor` reports an error, such as a [declared device](#declared-devices) no Mac reaches | On |
| `flaky` | A failed test passed alone | On |
| `ungated` | An entry landed without the gate | On |
| `landed` | An entry landed | Off |
| `resumed` | A hold was cleared | Off |

**Channels** choose how:

| Channel | What it does | On when |
|---|---|---|
| `banner` | Posts a macOS notification | On a Mac, unless turned off |
| `command` | Runs your command with the notice as JSON on standard input | Its `argv` is set |
| `imessage` | Sends an iMessage through Messages on this Mac | Its `to` address is set |
| `webhook` | Posts the notice as JSON (with a Slack-friendly `text` key) to your URL | Its `url` is set |

```sh
qk notify enable landed                     # a rule
qk notify disable banner                    # a channel
qk notify set webhook url -                 # asks for it, so your shell's history does not keep it
qk notify set command argv '["/usr/local/bin/tell-me", "--queue"]'
qk notify unset webhook url
```

Each channel turns on and off by itself. To hear about the queue at the Mac and on your phone,
keep the banner and add an iMessage to your own Apple ID:

```sh
qk notify set imessage to you@example.com   # the address Messages sends to
qk notify disable imessage                  # banners only, for now
qk notify enable imessage                   # both again
```

An iMessage reaches every device signed in to that address. Keep test iPhones and iPads off it,
or disable the channel while device lanes run: a message arriving mid-test can fail the run.

#### Check that an unattended alert arrives

`qk notify test` sends from your own session. To see an alert arrive the way a real one does,
from the [signed queue launcher's](#the-signed-queue-launcher) scheduled check with no session
open, leave a request for that check in the launcher's project. Run it from that project, whose
own `scripts/qk` already names the project, so add no `--project`. A `--project` given to a
project's `scripts/qk` names the project every command runs on, a plugin's too, and loads that
project's plugins in place of the launcher's own:

```sh
cd ~/path/to/project
scripts/qk notify test --scheduled                    # every channel that is on
scripts/qk notify test --scheduled --channel imessage
```

Within about two minutes the check sends one test notice and `notify.log` records which channels
took it. The first iMessage makes macOS ask whether Queuekeeper may control Messages. Allow it
at the Mac, or in System Settings, Privacy & Security, Automation, then request the test again.
Until you allow it, iMessage alerts do not arrive, and `notify.log` says why.

Good to know:

- A burst of more than five event notices is summarized. If a channel confirms it could not
  deliver a notice about a hold for the owner, the next check retries that channel once while
  the same hold remains. The check skips channels that reported success or uncertain delivery.
- A timeout or other error after a channel starts may follow delivery. Queuekeeper logs the
  uncertain outcome and skips that channel on later checks for the same notice.
- A failing channel never holds up the others; its errors go to `notify.log` beside
  `visibility.json`.
- Banners appear to come from Script Editor, so allow its notifications in System Settings.
- A stalled queue writes no event, so Queuekeeper looks for one, at most every two minutes,
  whenever a command such as `land` or `run` runs, or every two minutes with the
  [signed queue launcher](#the-signed-queue-launcher). A problem is reported once it has lasted
  five minutes. If no channel accepts the notice, the next check can retry channels with a
  definite failure while the problem is still present. Once a channel accepts it, the check
  considers it reported.
- If Queuekeeper cannot complete the check, `notify.log` records why. A failure that persists is
  eligible for its own notice, and the incomplete check leaves earlier findings as they were.

### The dashboard

The dashboard is a read-only web page of every queue and Mac, at `http://127.0.0.1:8750/`.

```sh
qk features enable dashboard
qk dashboard                  # serve, and open it in the browser
qk dashboard --port 9000 --no-open
qk dashboard ../other-project # show another repository too
```

From a Queuekeeper checkout, `python3 tools/dashboard-screenshots.py --demo --open` opens the
**Queuekeeper · Demo** in your browser. It has four fictional projects with queue entries, gates,
Macs, a hold and failed tests. Its interactive tabs and details use the dashboard’s own rendering.
The demo listens only on this Mac on a free port and needs no registered projects, enabled
visibility feature or Chrome installation. It reads no live queue, admission or farm data and
cannot change any queue. Omit `--open` to print the URL without starting a browser. Press Ctrl-C
in the terminal to end the demo.

| Tab | What it shows |
|---|---|
| Now | One health verdict across every queue, with only the signs that are not fine; what needs attention, a flaky test last as one line; the Queues picture; every run being tested and every entry waiting, with when each may land (a run says what its gate usually takes, as in `Usually 4m–7m (10:47 AM)`, with the time its high end is reached, and how far over it is once it passes that, as in `· 1m over`); an entry's own page adds the session that queued it and what its estimate is from, or why there is none |
| Farm | The Flow map of entries moving from agents through the queues and Macs to `main`; each Mac's slots and CPU, with its load, memory pressure and screen lock shown only when they hold work back, and what runs and waits there; each physical device's reservation and how the farm's Macs reach it, as `qk devices status` reads them: the Mac that reaches it when that is another, a run that ended holding it as needing recovery, and a declared device that may be away as offline, not as an error |
| Trends | The last 7 or 30 days: landings per day, how often entries came back, gate times and flaky tests, and each repository's day so far; today's lane runs on each Mac and how long passing gates took; folded under Lane timing, each lane's [timing baseline](#time-limits-and-the-gates-budget), its p90 and any fail threshold drawn over its recent passing runs, with where its history was marked stale, or how many more passing runs it needs |
| Activity | Each round, newest first, with how each entry ended and links to every lane's log |
| Logs | A log with its failures marked and its passing suites folded; reached from any lane, failure or entry |

For a [clean VM](#requiring-a-clean-vm), **Now** distinguishes a requested profile
from an observed attempt. Open the gate for its log, or select the VM line to see its guest on **Farm**.
Match the short attempt reference and parent Mac. The elapsed time beside the attempt is as of the
host reading. The gate clock includes waiting. `qk watch`, `qk dashboard now` and the Claude and Codex
panes use the same observations. The panes show attempt details for gates testing this chat’s entries
and recent isolated results for this chat. They need no running web server.

When slots are full, wait for admission. For a missing profile, failed probe or quarantined attempt,
follow the read-only doctor command in **Needs attention**. See [Diagnosing environments](#diagnosing-environments)
before attempting recovery. **Last seen** can describe an unreachable host. A missing guest or a zero
test exit cannot confirm disposal. **No verdict** means the gate still lacks a usable result.

After a run, open an entry or follow the lane in **Activity** to its log. Each attempt keeps its own
reference, physical Mac, profile generation and outcome when recorded. **Logs** and the run’s title
in **Trends** break out setup, tests, collection and disposal when measured. Isolated runs appear on
their physical Mac’s timeline and stay out of native gate timing samples.

On the Farm tab, a Mac with registered VM profiles shows the host's VM budget, each profile's
verification, contract and readiness, and its disposable guests. A guest's host slots are the same
slots already shown on the Mac. Select a guest in its card or the Flow map to see its opaque attempt
reference, phase, elapsed time and available admission, gate and log links. A gate waiting for a VM
has no guest destination yet. A quarantined guest retains its reservation until disposal is confirmed.
When a receiver is unreachable or its last inventory is stale, the tab labels its last-known guests
and usage accordingly. The latest reading also retains references to recent released attempts, which
no longer occupy slots. Check profile and budget refusals with `qk farm vm list --json`. These views
read the host's registration and journal without starting a guest or probing a desktop.

- It shows every repository whose queue has run while the feature was on. The picker in the
  header narrows any tab to one.
- It is light or dark as the browser's setting is.
- It only reads: it has no buttons that change the queue.
- It listens on `127.0.0.1` only. Every account on this Mac can read it there, with the queue's logs;
  on a Mac you share, stop it when you are done. `--bind ADDRESS` serves another address, with no sign-in, so
  anyone who can reach it can read the queue and its logs.
- Serving again replaces a dashboard already on the port; `--no-replace` refuses instead.
  An HTTPS dashboard must be stopped explicitly before its port can be used again.

#### Read the dashboard from a phone

For an opt-in authenticated dashboard, arrange a DNS name and a certificate trusted by your phone
with its corresponding private key. Keep the password in a file on the serving Mac, readable only
by your account (mode 600), containing one strong random password of at least 16 bytes.

```sh
qk dashboard --bind 192.0.2.10 --port 8750 --https CERT.pem KEY.pem \
  --password-file PASSWORD_FILE --host queue.example.com
qk notify dashboard-url https://queue.example.com:8750
```

Use your Mac's actual network address and certificate DNS name in place of these examples. Open
the HTTPS address on the phone and sign in as `queuekeeper` with the password. Keep certificate
verification enabled. The server still answers only read requests, including its log and event
details. Ordinary loopback serving stays available without a password; do not use bare
`--bind ADDRESS` for private remote access.

The optional notification origin adds a direct link to a journaled entry or stuck gate (the
repository's Now view for a hold), without putting the password in the link. The links remain
available while the event is in the retained journal. Older gate links lead to Activity after
the gate ends. `qk notify dashboard-url` removes the origin.

The Queues picture, on Now when every repository is shown, draws each repository's queue as a
column over a line for `main`. What is being tested sits at the bottom, filling as its run goes, with
a dashed amber outline while it waits for a Mac; what waits is stacked on top in the order it is taken,
each block taller the longer it is expected to take and marked with when it may land, or "time
unknown". Below `main` are the last five entries that landed, or came back in red, newest first, and
how many more settled today, which opens Trends. A held queue has a red outline and says "held"; a
queue with no worker says so. A column shows six blocks and folds the rest into one, such as "+20
more". A queue with nothing testing or waiting has no column; a line below names the idle ones. When
every queue is idle, the picture says so and lists the last five entries that landed or came back in
any repository, each with its repository. Past five columns, they wrap into rows of five.
Hover over a block for its whole subject; click it for its entry.

Where a landing time cannot be told, the lists say why in a few words, such as "time unknown: bisect
under way", with the whole reason on hover.

`qk view devices [--json]` prints the devices view every UI reads: each physical device's reservation, how the farm's Macs reach it and its standing, the same answer the Farm tab draws. `qk view macs [--json]` prints the macs view: each of the farm's Macs as admission reads it, with its slots, what runs and waits there, its condition, its standing and what holds work back there, the same answer the Farm tab's Mac cards and its Home line draw. `qk view fleet [--json]` prints the fleet view, the two read together as the Farm tab reads them, and keeps them for `qk dashboard now`. `qk view queue [--json]` prints the queue view of the project's queue: its snapshot with the verdict `qk queue health` gives, what needs attention, the range a gate usually takes (from five passing gate runs on, as the pace sign needs) and when each entry may land, the same answer the Now tab draws. `qk view activity [--json]` prints the activity view, what the queue did, newest first, round by round with the holds and closures among them, the same answer the Activity tab draws, and `qk view trends [--json]` the trends view, the queue's figures over time, the same answer the Trends tab draws. `qk view logs [--json]` prints the logs view, the queue's logs, newest first, each with how its run ended, the same list the Logs tab draws; `qk queue log NAME` reads one of them. `qk view place`, `qk view journal`, `qk view diagnosis` and `qk view doctor-errors` print what notify and watch read: where the project's queue is, its journal, what `qk queue doctor` finds, and the errors the plugins' checks fail `qk doctor` on. `qk view hold` prints the queue's hold now, or why it cannot be read. `qk view snapshot`, `qk view kept` and `qk view about` print the queue's snapshot, the readings `qk dashboard now` takes as last kept, and which Queuekeeper this is. The views are Queuekeeper's public read API ([the developer guide](developer_guide.md#views-the-one-way-a-ui-reads-the-core)).

`qk dashboard now --json` prints what the Now tab shows, its verdict, what needs attention and the
queue, as JSON for another program to draw, with no server running. It shows this project's queue,
`--repository NAME` another one the dashboard shows, or `--all` every repository's; `--session ID`
keeps one agent session's entries. It also lists the repositories, each with what its queue is doing.
It asks no Mac, device or doctor itself, which takes seconds: it judges the verdict by their last
readings, which Queuekeeper keeps for every process, and when those are over a minute old it starts a
new reading in the background for the next call. The dashboard's server keeps its readings there
too. Until the first reading is kept, the Macs and devices are unknown. The
[developer guide](developer_guide.md#the-now-tabs-sections) documents the JSON.

### The Claude pane

In Claude Code and the Claude desktop app's Code tab, a pane beside the chat shows the merge queue
without leaving the session: the queue's verdict and when it should clear, what needs attention,
this session's own entries with each one's place in line and when it may land, the round being
tested, and the line of entries waiting. It draws the dashboard's data and makes no model calls. If
you have the `claude` command, turn its feature on and install it once for your user, on releases newer
than v2.0.0 and on `main`:

```sh
qk features enable claude-pane
qk claude-pane setup
```

It does not need the dashboard. Until you turn `claude-pane` on or off yourself, it is on whenever the
dashboard is.

This prepares the current pinned copy and installs the pane from its moving link, or from the
release checkout when Queuekeeper is installed at a release tag. A Homebrew install has a moving link
too, so the pane follows `brew upgrade`. Run it again to move a marketplace
previously added from another folder. `qk claude-pane check` says whether it is installed, enabled, and
which copy it reads. If `claude` is absent, these commands say so and
change nothing. `qk claude-pane remove` uses a user-level receipt to undo only setup's additions,
restoring an earlier local marketplace and disabled state. It keeps plugin data and refuses to
undo a marketplace someone changed afterwards. Project-level `qk agents remove` leaves this shared
user installation alone. A failed or interrupted Claude command leaves its intent in the receipt;
removal refuses unconfirmed ownership and keeps the data for review. Setup retries a failed step
only when the inventory still shows that step did not happen.

On v2.0.0, which has no `claude-pane`, or as a manual fallback, add the pane by hand. If your
installed `qk` follows Queuekeeper's `main`, run it once to prepare the current copy, then install the pane from the link that follows that copy:

```sh
claude plugin marketplace add ~/Development/queuekeeper-pins/queuekeeper/current/plugins/visibility-claude-pane/claude-pane
claude plugin install queuekeeper@queuekeeper
```

If you already added the marketplace from the shared checkout, run the add command above to point
it at the current copy. Claude Code reads this local marketplace's plugin files at session start,
so new sessions use the files the link then points to. If your Queuekeeper checkout is at a release
tag, use that folder in `~/Development/queuekeeper` as the marketplace path to keep the pane on that
release too; in v2.0.0 it is `plugins/visibility-dashboard/claude-pane`.

Run `/queue` to open it. It never opens by itself; a session that reopens keeps it open where it was
open. In the desktop app it opens in the side panel, which you can dock above, below or beside the
conversation.

- **Queue** at the top chooses what it shows: this session's repository (the default), all
  repositories, or any other repository the dashboard shows. The choice is kept for later sessions.
- A gate being tested is a framed card: how long it has run across from its name, then a bar with its
  usual range shaded and labeled under it, such as "usually 18–20m". Under the bar are how far it has
  got, such as "simulator tests, 212 of 340", or "Waiting for a Mac", and when it should end, or how
  far over its usual range it is, in amber.
- What needs attention is a framed card each, with its repository, how long ago and any GitHub
  link. Flaky tests, which need no one now, fold into one closed line such as "3 flaky tests, each
  tracked by an issue"; open it for each test with its issue. The dashboard's own pages are not
  linked, since its server may not be running.
- The verdict is judged as `qk queue health` judges it, from the Macs', devices' and doctor's
  readings that Queuekeeper keeps, read again in the background when they are over a minute old.
  For a few seconds after the pane first opens, before any is kept, the Macs and devices are unread:
  an idle queue is then "All quiet", and one with work running says it can't tell.
- **Waiting** lists the entries waiting, one line each in the order they are taken, with this
  session's marked "yours"; past six, the rest are counted.
- In a terminal the pane draws the same sections as text, since a terminal draws no pictures.
- It runs `qk claude-pane read` every 10 seconds, which needs the `claude-pane` feature on and nothing
  of the dashboard's: the pane is the same whether or not the dashboard is on or open. It reads nothing while
  closed.
- It finds a repository by the name of its main checkout's folder, as the dashboard names it, so it
  can show the wrong one where two repositories' folders have the same name.

### The Codex pane

Codex Desktop can open Queuekeeper as a tab beside the chat. The pane is in Queuekeeper's `main` and
in releases newer than v2.0.0, not in v2.0.0. With `qk` installed locally, turn the feature on, then
add and install the plugin from your Queuekeeper checkout. It does not need the dashboard, and until you
turn `codex-pane` on or off yourself, it is on whenever the dashboard is:

```sh
qk features enable codex-pane
codex plugin marketplace add ~/Development/queuekeeper/plugins/visibility-codex-pane/codex-pane
codex plugin add queuekeeper-pane@queuekeeper
```

For a Homebrew install, use `"$(brew --prefix queuekeeper)/libexec/plugins/visibility-codex-pane/codex-pane"`
as the folder.

Otherwise use the checkout's own folder, not the `current` link of the pinned copies: Codex records the folder
a link points to, and Queuekeeper removes a pinned copy it no longer uses. Codex keeps its own copy of
the plugin, which runs the installed `qk`, so the pane follows the release or commit `qk` runs. If you
added the marketplace from another folder, first run `codex plugin marketplace remove queuekeeper`.
In a local Codex chat, open the right-hand panel's **+** menu and choose **Queuekeeper**. The pane
shows the selected queue's verdict, why it reports a problem, and the current round's gates.
**This session** shows only your chat's entries, with their place in line and landing estimate when
available. If Codex supplies no chat ID, use the chat's **Copy link** action and paste the link into
**Connect this chat**. The pane refreshes every ten seconds while visible. It reads
the local queue with no dashboard server running and makes no model calls.

### The event journal

Every change of queue state is appended to a journal in the repository's Git directory, which
the features above read. You can read it too:

```sh
qk queue events                       # everything, oldest first
qk queue events --follow              # then each new event as it happens
qk queue events --since 2026-11-12
qk queue events --kind entry.         # kinds that begin with entry.
qk queue events --json
```

The [developer guide](developer_guide.md#the-event-journal) lists the event kinds and their keys.

Three commands read the journal and the queue's logs as judgments, with no dashboard running:

```sh
qk queue activity                     # each round, newest first: its entries and how each ended, its lanes, flaky tests, holds
qk queue activity --rounds 200 --json
qk queue log-summary                  # each recent log and how its run ended
qk queue log-summary 20261210-101010-abcdef1-gate.log --json
qk queue trends                       # last 7 days compared with the 7 before
qk queue trends --days 30 --json
```

`activity --json` prints `{schemaVersion, total, feed}`: `feed` holds a `round` row (`round`, `head`,
`entries` with `state` of `landed`, `back`, `conflict`, `removed`, `testing` or `retested`, `lanes`
with `status`, `seconds` and `log`, and `flaky`) or a `notice` row (a hold, resume or closure), newest
first. `log NAME --json` prints the log's `outcome` (`passed`, `unmeasured`, `flaky`, `failed`,
`running` or `unknown`), its `failures` (each with `test`, `line`, the first line of its `reason`,
and whether it `passedOnRerun`), its `summary` and `tests`, and its `reruns`. NAME is a file name
in the queue's logs, as a lane's `log` in `activity` gives it; a name that is no log exits 1.

`trends` compares 7 or 30 local calendar days, including today, with the same period before. It
reports landings per recorded day, the percentage of settled entries that came back, gate time as
a percentage of the journal's usual passing gate time, and flaky tests found. Missing comparison
history is unknown. `--json` prints `{schemaVersion, asOf, today, daily, period, gateSeconds,
durations, baselines}`: `period` holds each measure's `value`, `before`, `change` and `daily`
values; `change` says `by`, `direction` and `tone`. `daily` covers at most 60 days, oldest first,
leaving out days before the journal begins. `gateSeconds` holds the newest 60 passing gate times,
and `durations` bins them in minutes (null with fewer than three). `baselines` holds each lane's
timing baseline and recent passing runs on this Mac, with stale marks and the oldest counted run.
Times are epoch seconds; days begin at local midnight. An unsupported `--days` exits 2.

## Troubleshooting

### Holds

When the queue stops, it *holds* with every entry still waiting, and the hold's reason begins by
saying whom it is for:

- **`for a session, not the owner`**: most holds. Any session that fixes the cause, or finds it
  gone, runs `qk queue resume` and says so in its report, without asking the owner. A cause a
  session cannot find is still a session's: say what was looked at.
- **`for the owner, since nobody else can fix it`**: the remote denied repository access,
  for example because it refused its key or token. Once the owner has fixed it, any session
  resumes. With the [notify feature](#the-notify-feature) on, you hear about these at once.

`qk queue status`, `qk land` and `qk land --wait` print the reason. A batch that passed before a
hold stops its push is kept; after `qk queue resume` it is pushed without gating again if nothing
changed.

Common holds:

- **Queuekeeper itself could not start** in a lane (exit 70). No commit was tested. Bring
  Queuekeeper and the folders the project's plugins load from to versions that work together.
  `qk queue resume` starts a worker from the current checkout, which is often the whole repair.
- **A lane's command could not start** (exit 127). Make the command start, or remove the entry
  that took away what it runs.
- **Out of disk space.** Free space with `qk disk --delete` and resume.
- **A refusal `qk unittest` gives every gate** with no entry to blame, such as a broken module
  that reached `main` past the queue. The reason quotes the line.
- **A plugin folder beside the project.** A run loads the folder at its declared revision, or
  follows its `origin/main` when it floats. Test a change with `qk run --sibling FOLDER=WHERE LANE`
  and land the sibling change before the project change that needs it.

### A queue that looks stuck

After a crash or restart, run `qk queue status` from the project. If entries are waiting or
still marked `testing` and there is no worker, check for a hold. If there is no hold, run
`qk queue resume`. It can say `worker not needed` before the new worker takes the lock, so check
`qk queue status` again. The worker recovers interrupted entries from the saved queue, and
`qk queue wait ID` follows the original entry to its result. See [State and
recovery](developer_guide.md#state-and-recovery) for how the worker handles each saved state.

- **`qk queue doctor`** reads the queue's records and says whether it is testing or stuck, and
  what would unstick it. It names a gate that has waited 15 minutes for admission on a Mac with
  spare CPU and what holds the slots. When a verified holder's current progress reading shows a
  lane has reached its configured stall bound, doctor names the lane and its measured quiet
  interval even when no gate is waiting.
  Doctor also names any Mac short of memory with its largest processes. It stops nothing itself.
  The process list describes one reading. A process outside the list has no reported size.
  To measure growth, compare separate readings of the same process instance on the same Mac.
  A PID can be reused after a process exits.

  To sample `fseventsd` without relying on its memory rank, run this on the affected Mac at each observation.

  ```sh
  date -u +%FT%TZ
  LC_ALL=C TZ=UTC ps -A -o pid=,lstart=,rss=,comm= | awk '$NF ~ /(^|\/)fseventsd$/'
  ```

  Keep the UTC time and the output together. Compare resident memory in KiB only for rows with
  the same PID and start time on that Mac. An empty reading supplies no measurement. Use
  separate writer or subscriber evidence for attribution.
- **`qk queue health`** gives one verdict on whether the queue is healthy and when the waiting
  entries should land, from five signs: progress of running gates, time since the last landing,
  each Mac's reachability and memory, connected devices, and how many recent entries came back.
  Retries of the same patch count as one change, including after a rebase. Older records use
  the commit or queue entry when the journal has no patch identity for them.
  A warning about entries coming back includes up to three recent commit IDs from the journal.
  It can distinguish verified test failures from confirmed Mac faults when every failed try
  of a patch gives the same evidence.
  It exits 0 when healthy or quiet, 1 when it needs attention, and 3 when it can't tell. The
  dashboard shows the same verdict.
- **`qk queue placement`** shows whether each Mac could start a gate now.
- **`qk admissions now`** shows who holds and who waits for slots on every Mac.

### Checking a project's setup

`qk doctor` checks a project's lanes and every Mac's setup. It also notes recent Python crash
reports on each Mac and reports this Mac's system-wide wired memory as `wiredBytes`, when readable.
Wired memory is a separate measurement from the resident memory reported for individual processes.
Neither observation changes the verdict.

Plain `qk doctor` also repairs what it can. Run `qk doctor --check-only` to report findings and make
no repair. It skips all of these:

- putting back what a run that died left changed on this Mac
- repairing Git hook configuration
- putting the device record right, such as an overdue notification silencing
- with the Apple plugin, deleting a [simulator runtime](#simulator-runtimes) that only one Mac has and
  nothing uses, shutting down stale pool simulators on them and deleting Xcode's default simulators on this Mac
- fast-forwarding each farm Mac's own Queuekeeper checkout, and checking that it has the
  [folders the project's plugins load from](#plugin-folders-beside-a-project)
- running toolchain verification commands; it reports the last evidence instead
- any plugin check that has not declared that it can run without repairing

Publication and gate send-backs that include diagnostics keep this report as `setup-doctor-log` and the
queue report as `queue-doctor-log` in `qk queue result --json`. Read either with `qk queue logs ID --artifact KIND`.

### Renaming or moving a project's folder

A project's linked worktrees, such as the sessions' and the queue's own checkout, each hold a `.git`
file that names the project's folder. After that folder is renamed or moved, Git finds no repository
in them: it says `not a git repository`, with `(null)` or the old path. `qk run` can still pass there,
while `qk land` and `qk queue status` exit 2. To rename the folder:

1. **Let the queue finish.** Run `qk queue close --why "renaming the folder" --for 2h`, then wait until
   `qk queue status --idle` exits 0 and `qk queue status` shows no worker. A worker that runs during
   the rename stops and its gate is lost. Its entries, and any others waiting, are kept in the
   project's `.git` folder and are tested again by the next worker.
2. **Remove the queue's LaunchAgent**, if it has one, as [Removing the launcher](#removing-the-launcher)
   shows. It is made for the old path.
3. **Rename the folder.** Do not run `git worktree prune`: it forgets the worktrees that were inside the
   folder, and a forgotten one cannot be repaired.
4. **Repair the links.** Run `qk doctor --check-only` in the renamed folder. It names each worktree with a
   broken link and the old path it holds, and prints the command that repairs them:

   ```sh
   git -C ~/Development/new-name worktree repair PATH PATH
   ```

   Without paths, `git worktree repair` mends only the worktrees that stayed where they were. One that
   moved too, as each under the project's `.claude/worktrees/` did, needs its present path. Doctor finds
   those that moved in the same rename. One you moved separately is in its `notes`, as having no
   folder: give its new path to the same command.
5. **Run `qk doctor --check-only` again**, which now names none, and `qk queue reopen`. If you removed the LaunchAgent,
   install it again from the new folder. If `isolation.json` names the project's
   [isolation requirements](#requiring-a-clean-vm), change the path there: requirements under
   the old path no longer apply. Doctor also warns of a `core.hooksPath` that names the old path.

The queue then makes a new checkout under `queuekeeper-workers/NEW-NAME/`, so its next gate builds
from nothing. The checkouts under `queuekeeper-workers/OLD-NAME/` are no longer used. Once they are
repaired and a day has passed, `qk disk --delete` removes them, and the folder with them, when it can
prove that they hold no work ([What may be deleted](#what-may-be-deleted)). When space is short, an
hour is enough, and a lane may start that cleanup itself. Keep any results you need from them before
you repair them, since the ignored files go too. To remove one yourself, run
`git -C REPOSITORY worktree remove --force --force PATH`, where REPOSITORY is the project, or
`~/Development/queuekeeper` for the copy of Queuekeeper there.

- **Queuekeeper repairs its own checkouts.** When the queue's checkout moved along, as when you rename the
  folder that holds both, its worker links it again and says so in its log. `qk apple app` does the same for
  the source it keeps. Each does so only when Git's record of the worktree, its lock and its path prove
  that it is that checkout, and changes no other worktree. Otherwise the queue holds and names the repair.
- **A copied project is not a renamed one.** Do not run the repair in a copy while the original is in use: Git
  would link the original's worktrees to the copy.
- **A worktree on a volume that is not mounted, or that was deleted**, is only in doctor's `notes`.

### Changing a project's name

`name` in `queuekeeper.json` is separate from the folder's name. On each Mac, Queuekeeper finds these by it:

- **The timing history**: each lane's and step's past durations, the marks `qk timing stale` made, and the
  measurements behind suggested lane widths.
- **The recorded results of toolchain checks**.
- **The kept app builds** of `qk apple app`, in `~/Library/Application Support/queuekeeper/apps/NAME/`.

Give each project a name of its own. Two projects with one name mix the histories of lanes that are called the
same, and share one store of app builds, whose source belongs to only one of them. Names that differ only in case
share a store too.

After you change `name`, all of these start again under the new one, and nothing is moved: lanes have no past
durations to compare with, and the next `qk apple app keep` builds from nothing. The old history stays in the log until it
ages out. The old app builds stay until `qk disk --delete` can prove that no project gives the old name
([What may be deleted](#what-may-be-deleted)). Until then `qk disk` says what keeps them, such as a
session's worktree or a branch from before the change: remove it, or bring it up to date.

### Disk space

Run `qk disk` to see what Queuekeeper may delete, and `qk disk --delete` to delete it. A lane that
waits on free space or stops with `queuekeeper: out of disk space:` is covered by
[Free disk space](#free-disk-space). The whole story is in
[Disk space and leftovers](#disk-space-and-leftovers).

## Disk space and leftovers

Queuekeeper keeps a Mac's disk and process table clean: `qk disk` deletes only what is provably
unused, two free-space floors protect a run, and leftover processes, pool simulators and Mac app
registrations are found and, where it is provably safe, cleaned up.

### Taking the inventory

`qk disk` takes the inventory and changes nothing:

```sh
python3 scripts/qk disk              # everything, with its status and why
python3 scripts/qk disk --dry-run    # only what --delete would remove
python3 scripts/qk disk --json
python3 scripts/qk disk --only derived-data --dry-run  # Apple plugin, just Xcode's default cache
python3 scripts/qk disk --only swiftpm-artifacts --dry-run
python3 scripts/qk disk --only android-test-avds --dry-run
python3 scripts/qk disk --only farm-copies  # what other Macs sent here, every size measured
```

- **What it reads.** Every project in `~/Development` (`--development` names another folder), and
  only what Queuekeeper and its plugins create: simulators and runtimes, DerivedData and SwiftPM
  caches, lane results kept in each Git directory, kept app builds, the checkouts runs were
  pinned to and Unity projects' generated folders. With the Apple plugin it also lists Xcode's
  device support folders and the system Python's bytecode for Queuekeeper's projects. Never the
  rest of the home folder or the volume, nor other tools' caches such as Homebrew's.
- **What it prints.** Each item's size, why it has its status, and the exact command that removes
  it. `--min-size-mb` lists small items only as totals.
- **Progress.** Stderr names each pass and removal as it starts. Stdout is written line by line,
  so output saved to a file shows how far it got.
- **What sessions leave.** Use the project's own cleanup process for linked worktrees, scratch
  builds and evidence. Then run `qk disk` again, since removed worktrees can make their DerivedData
  a candidate. The Android plugin recognizes the private test devices described below in scratch
  folders.

**Copies other Macs sent.** On a Mac that takes work, the inventory also lists each folder name's repository
(`queuekeeper-farm/repositories/NAME.git`) and checkouts (`queuekeeper-farm/checkouts/NAME`), those no
dispatch used for 30 days first, then by size. It says when a dispatch last used the name, whether a run
holds a slot now, where results are kept, the origin, and how many commits are not on origin's
branches as last fetched there, or that this is not known. It is only a listing: every copy is kept,
no command is offered, and `--delete` never removes one, however short the volume is. It does not look for
uncommitted changes, and it does not say that a copy is safe to delete. `qk disk` reads only the Mac
it runs on, so run it there. Measuring stops after 30 seconds in all, the longest unused first, and a
size that is incomplete is marked (`measured` is false in `--json`); `--only farm-copies` measures every one,
which can take many minutes. `--delete` and `--dry-run` leave these copies out of their report.

A copy left by a project that was renamed or is gone also refuses a new, unrelated project whose folder has the
same name, as "another project of the same folder name". The refusal names the old project's checkouts there.
Only if that project no longer uses that Mac, and its checkouts hold no results, changes or commits you need, run
this there for each one, then delete the record of whose repository it is. The next dispatch sets the new origin.

```sh
git --git-dir REPOSITORY worktree remove CHECKOUT
git --git-dir REPOSITORY update-ref -d refs/queuekeeper/origin-project
```

`git worktree remove` deletes ignored files, such as results under `.build`, without asking.

Use `--only` with one of the three plugin categories above to limit both the inventory and `--delete`.
Queuekeeper skips other inventories and the full process listing. It requests matching process
IDs for each candidate and checks for open files and working directories. If it cannot verify use,
the item stays. The free-space goal still applies.

- With the Apple plugin, `derived-data` checks Xcode's default cache, matching the folder's
  28-letter suffix in arguments. `swiftpm-artifacts` checks individual downloads by filename in
  `~/Library/Caches/org.swift.swiftpm/artifacts`. Manifests and unrecognized files stay.
- With the Android plugin, `android-test-avds` checks the StaticSVG runners' private API 35
  devices under `/private/tmp/agents/issue-*` and `/private/tmp/staticsvg-*/agents/issue-*`.
  It verifies the runner's launch arguments, local disk paths, file ownership, boot and shutdown
  log, process IDs, ports and device record. Links and unexpected device files block removal.
  Only the verified `.avd` directory and its matching `.ini` go. The log, Android user folder
  and other evidence stay.

### What may be deleted

Each item is one of three kinds:

- **Candidate**: proven unused by the rules below. `--delete` removes it without asking.
- **Owner item**: shows no sign of use, but only the owner can say whether it is still wanted,
  such as test results, a folder no repository registered, or a worktree outside the session
  folders. Its command is printed, never run.
- **Kept**: in use, owned, of unclear ownership, or holding work or evidence.

A path is **in use**, and kept, when any of the account's processes has its working directory, an
open file or an argument inside it. The rules for each category:

| Category | A candidate when |
|---|---|
| Pool simulators | The pool's pruning rule allows it; removed by `qk apple simulator-pool prune`. One that `simctl` was refused permission to delete is an owner item |
| Old disposable simulators (UUID in the name) | Shut down, idle, and named by no process and no device record |
| Xcode's default devices, unavailable devices, orphaned device folders | Always (`qk doctor` deletes this Mac's defaults itself). Any other named device is kept, since it may belong to a pool Queuekeeper cannot see |
| Simulator runtimes | No device uses it and it was last used over 14 days ago, or it is a superseded build of an identifier last used over 14 days ago. Kept if it came with Xcode, is [kept by this Mac's settings](#keeping-a-simulator-runtime), pinned by a plugin or named by a device record (such as a pool template's `runtimeBuild`), or another Mac still uses or keeps its copy |
| DerivedData | Idle for `--min-idle-hours` (24 by default), unused, and its `info.plist` names a missing project workspace as described below. A folder without an `info.plist` must also be idle and unused and hold only what a stray `xcodebuild` leaves (`Logs`, `SourcePackages`, `TestResults`, or a `Build` with only `ProfileData` or `Intermediates.noindex` or both). Shared folders such as `ModuleCache.noindex` stay |
| Xcode device support (`~/Library/Developer/Xcode/iOS DeviceSupport`, and watchOS, tvOS and visionOS) | Idle and unused, and for a beta build (its build number ends in a letter, such as `24B5110a`), or the same platform has a later release build for the same device model. A model's newest release build is an owner item. Xcode copies a folder again when a device on that build connects |
| Kept app builds under a name no project has (`~/Library/Application Support/queuekeeper/apps/NAME/`) | No project in the development folder gives that name in its checkout, in any worktree of its repository or at any local or remote branch, and every one of them could be read. The store's `source/` is locked by `qk apple app` in one of those repositories, with no changes and no commit that only it holds. No process uses the store, it holds no probe builds, and it has not changed for seven days unless space is critical. The whole store goes, and `source/` through Git, with its ignored files. A project in another folder is not seen. While any project gives the name, its kept builds stay |
| SwiftPM's cache | Unused clones and artifact folders. Individual downloads must also be private, single-link ZIP files with SwiftPM's encoded HTTPS names and idle for `--min-idle-hours` (24 by default) |
| Private StaticSVG test devices | Verified shutdown, idle for at least an hour, both emulator ports closed, and no process or reservation uses the device |
| The system Python's bytecode (`~/Library/Caches/com.apple.python`) | Idle and unused, for the folder of each project in `--development` that has a `queuekeeper.json` and of Queuekeeper's own checkout. The rest of that cache, and every other cache in `~/Library/Caches` (such as Homebrew's or VS Code's), is not Queuekeeper's and is not listed |
| Unity projects' `Library`, `Temp` and `Logs` | Idle, no editor has the project open, and Git ignores the folder and tracks nothing in it. Otherwise kept |
| Kept lane results | A passing run's, once a later commit's results for the same lane are kept and the process that kept it has ended; removed by `qk remote prune-results CHECKOUT`. A failed or unmeasured run's stay, as do results whose receipt names no process, which earlier versions kept. No age or count decides it. Receipts are never removed |
| A project's own queue worker checkout, and the queue's copy of Queuekeeper | Queue-owned, detached at a commit on fetched origin/main, clean of tracked changes and untracked work, with no process, running worker or waiting queue entry, and at least seven days idle (one day under low space, no wait at critical space). Ignored build files go with the checkout, which the queue recreates when needed |
| The spare queue checkouts beside it (`-beside`, `-docs`, `-isolation-stack`) | The same proofs, with two differences. Idle for `--min-idle-hours` (24 by default, and shorter when space is short), except that one holding files that the record of an entry that failed in the last seven days names, such as its gate's results, stays. And its commits need not be on origin/main when each one that is not came from an entry that has landed, come back or been removed: the queue's journal must name the entries it gated at that HEAD, and each commit must be one of theirs, or a copy with the same author, author date and subject. A commit that cannot be traced so keeps the checkout |
| Queue worker checkouts of a renamed project (`queuekeeper-workers/OLD-NAME/`) | The same proofs, with the running worker and waiting entries looked for in the queue under the new name, but idle only for `--min-idle-hours` (24 by default), since that queue never uses them again. No main checkout in the development folder has the old name, and the checkout is registered, with the queue's lock, in one that has another. The report names both. The project's own checkout stays while anything beside it does, and the folder goes with it |
| Copies other Macs sent | Never; they are only listed |
| Pinned checkouts | Unused by any run for a week and by any process, or a `COMMIT.ready` file with no checkout left beside it; removed by `qk disk --prune-pins` |

For DerivedData, Queuekeeper recognizes workspaces under the development and temporary folders.
For a main Git checkout named `PROJECT` with a `queuekeeper.json` in the development folder, it
also recognizes `.xcodeproj`, `.xcworkspace` and `Package.swift` paths under these folders,
including nested builds.

- `~/.codex/worktrees/SESSION/PROJECT/`
- `~/Library/Application Support/queuekeeper/apps/PROJECT/source/`

The workspace path only identifies the build. Queuekeeper skips unrelated workspaces and keeps
the cache if a link or read error prevents it from proving the workspace is gone. It keeps a
cache with a nested working tree unless it can verify a clean SwiftPM dependency checkout at its
recorded revision. Immediately before each removal it checks again, including whether the same
cache still names the same workspace. Only the DerivedData folder is removed.

**No runtime is removed while any simulator on this Mac runs or is reserved**, on any runtime: they
share one launch host, and deleting a runtime can crash it. An unreadable device record keeps every
device and superseded runtime it might name.

These are the standard limits. When the volume is short of space, `qk disk` shortens the idle ones,
as described next.

### When space is short

The standard limits suit a disk with room: a pool keeps a kind for a week after its last use, and an
unused runtime for two weeks. When the data volume has less than **50 GiB** free, `qk disk` shortens
these idle limits so that it can delete more, aiming for **100 GiB** free:

- **Everything up to the floors is a candidate.** Allocated size overstates what deleting a pool
  simulator frees, because clones share blocks with their template, so no sum of allocated sizes says
  when enough is listed. Under pressure every item past its floor (below) is a candidate, and the
  plan lists them all.
- **The likeliest to free space go first.** `--delete` removes DerivedData, caches, runtimes and a
  pool's whole kind (its members, then its template) before a lone pool member whose template stays,
  the longest idle first within each group.
- **`--delete` stops at the goal, measured.** After each removal it reads the volume's free space and
  stops once that reaches the goal, however much of the plan is left. If every candidate is gone and
  free space is still short, it says so with the measured numbers; free the rest by hand.
- **Only idle limits shorten.** Nothing that is in use, booted, reserved, named by a device record,
  required by an active run, an owner item or kept for any other reason becomes a candidate.
- **Below the low-space trigger and 20 GiB free,** idle waits drop to zero for regenerable items, including
  queue checkouts and unused app stores. The same checks for use, ownership and unique work still apply.
- **Otherwise each limit has a floor.** An unused runtime, a large download to restore, goes after at least a day
  idle; idle caches, DerivedData, disposable simulators and a pool's whole kind, which can always be
  remade, go after at least an hour. Under pressure a
  pool's template goes with its kind once every member of the kind is a candidate. Kept lane results
  keep their own rules. Pinned checkouts and app builds under a name no project has wait seven days
  unless space is critical. Primary queue checkouts wait one idle day under pressure.
  Spare and renamed checkouts wait at least an hour.
- **It says so.** The report starts with a `Short of space:` line giving the free space, the trigger
  and that limits shorten to their floors. It then gives the candidates' allocated size, says the plan
  lists everything up to the floors and that deletion stops when measured free space reaches the goal.
  The freeable size is unknown before removal. Each new candidate says `loosened:`.
  In `--json`, the `pressure` object's `basis` is `allocated`, and its sizes are in bytes.
- **`--delete` checks again at the same floors,** and skips a template already deleted with its kind's
  last member.

| Setting | Default | Effect |
|---|---|---|
| `--low-free-gb`, `QUEUEKEEPER_DISK_LOW_GB` | 50 | Shorten the idle limits below this much free space. 0 keeps the standard limits |
| `--goal-free-gb`, `QUEUEKEEPER_DISK_GOAL_GB` | 100 | The free space `--delete` stops at, as measured. Never less than the trigger |

The goal is above the trigger so that one run under pressure leaves the volume clear of the trigger,
rather than just under it again after the next build.

### Deleting

```sh
python3 scripts/qk disk --delete [--yes 'WHO ASKED']
```

- **Any session may run it** when the volume runs short. It removes every candidate without
  asking; `--yes` only records who asked.
- **Each removal is checked again** just before it, with a fresh census. It never removes through a
  link, nor inside a working tree, except a folder a tool generates there, such as a Unity project's
  `Library`, while Git ignores it and tracks nothing in it and no other repository is nested
  around it. It logs every decision to
  `~/Library/Application Support/queuekeeper/disk-reclaimed.jsonl`.
- **It measures the space it frees.** Sizes are allocated sizes from `du`, and APFS clones share
  blocks: a pool's members are clones of their template, so removing them can free far less than
  their sizes add up to, and other work may write meanwhile. `--delete` reads the volume's free space
  before and after each removal and records both, and the difference as `freed`, in its ledger
  entry. Its last line gives the signed change in volume free space across the whole run beside the
  allocated size removed. Other work can change the volume's free space during that interval. The
  dry run labels its totals as allocated sizes.

### Free disk space

A run that fills the disk is lost, and can hang while holding the queue and the Mac. Two floors, in
GiB free on the data volume and on the checkout's volume, prevent it:

| Variable | Default | Effect |
|---|---|---|
| `QUEUEKEEPER_DISK_LOW_GB` | 50 | Before such a lane reads its start floor, a data volume with less free than this runs `qk disk --delete` on that Mac first, at most once in 15 minutes, and a refusal for space says what the reclaim freed or why it failed (`cli.space_reclaimed`). `qk disk` also deletes more under it |
| `QUEUEKEEPER_START_FREE_GB` | 20 | A whole-host or exclusive lane, or one with `compileFirst`, waits for this much before asking for admission, holding no slot. `qk queue status` shows `waiting: free disk space: ...`, with the floor and where it comes from. Waiting longer than the lane's admission wait exits 75 and runs nothing. A project can set its own floor (below) |
| `QUEUEKEEPER_RUN_FREE_GB` | 2 | A running admitted command is checked every 10 seconds. Below the floor, or when a write finds the disk full, it is stopped as a timeout would stop it: unmeasured, exit 3, with a line starting `queuekeeper: out of disk space:`. The merge queue holds at once |

The lane reads the start floor again once admission gives it slots. If another run used that
space while it waited, it releases its slots and waits for space before asking for them again.

Both are environment variables inherited by child processes; 0 turns a floor off. Free space with
`qk disk --delete`.

If a running lane goes quiet, its `stall` setting can report the quiet interval once it exceeds
the configured bound. The lane's latest observation appears in `qk queue status` and in the
heartbeat of `qk land --wait` or `qk queue wait`. Use the volume reading from `qk disk` to check
available space. See [Quiet lanes](#time-limits-and-the-gates-budget) for setting a report-only bound.

The start floor's default suits a lane that writes little. A project whose builds and result
bundles take tens of GiB, such as a large Xcode project, sets a higher one in `queuekeeper.json`,
and a lane or lane group can set its own:

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "my-app",
  "plugins": [],
  "disk": {"startFreeGB": 30},
  "lanes": {
    "gate":  {"command": ["scripts/gate.sh"], "wholeHost": true},
    "timed": {"command": ["scripts/timed.sh"], "resource": "exclusive", "disk": {"startFreeGB": 12}}
  }
}
```

The floor in force is `QUEUEKEEPER_START_FREE_GB` when it is set, then the lane's
`disk.startFreeGB`, then the project's, then the default of 20. `qk doctor` reports it under
`startFree`: the project's floor and that of each lane that waits for one, each with where it
comes from.

### Processes left over from runs

Supervision can miss a child that moved to a session of its own and was orphaned between two
samples. So before work is sent to another Mac, `qk remote` and `qk run` search it and print what
they find, and `qk doctor` lists it for each Mac under `farm`, `leftovers`.

A process is a **leftover** when it is the account's, runs from a farm checkout
(`~/Development/queuekeeper-farm/checkouts`), the temporary folder or a simulator's device folder,
and no live run accounts for it. A live admission owner and its descendants account for their
processes, as do a simulator a live run reserved or names, and Xcode programs or built apps running
from the slot of a live admission that started before them. The dispatch and doctor reports omit
programs under `/System` and the account's default Android Debug Bridge server on TCP port 5037.
Android runs share that server even when it started in a checkout, and cleanup leaves it running.

Each leftover is listed with its PID, parent, start, command line, where it runs from, and the bytes
it and its descendants have written.

**The search only reports.** A failed search says why, and the work is sent anyway. A session may
stop a listed leftover without asking the owner once it has independently established that the
process belongs to ended work and that no active run or shared service depends on it. Gather and
retain the process identity (including the Mac and PID), start time, command line, ownership and
relevant dependency evidence. Recheck the process identity and ownership immediately before
stopping it. Report the action and its outcome. If attribution or dependencies remain uncertain,
ask the owner before stopping the process and give them the evidence gathered.

Queuekeeper cleans up two kinds of leftovers automatically:

- **What an ended run provably launched.** While a dispatch holds a slot, it records each process
  launchd starts from that slot's built executables in `SLOT.launched.jsonl`. Afterward, cleanup
  sends those processes SIGTERM, after checking everything again, and logs each stop in
  `leftover-stops.jsonl` beside the admission log. Anything it keeps is printed with the missing
  evidence (`did not stop PID …: …`). A session can investigate it under the policy above.
  `qk doctor` shows what Queuekeeper would stop.
- **Stale pool simulators**, below.

### Stale pool simulators

Any session may run this without asking:

```sh
python3 scripts/qk apple simulator-pool reap [--dry-run] [--here] [--pool NAME]
```

Queuekeeper also runs it before sending work to another Mac, in `qk doctor`, and once heavy work run
here by `qk run` or `qk admit` is admitted. With no options it acts on this Mac and then on another
Mac; `--here` leaves the other out, `--dry-run` says what it would do and why, and `--pool` looks
at one pool. It exits 1 when anything failed, including an unreachable Mac.

**It shuts a simulator down** (`xcrun simctl shutdown`) only when all of these hold, and still hold
at a second check just before the stop:

1. It is a member of a pool some project names, or that pool's warmed template whose creator no
   longer runs.
2. It is left over: the search above lists it, and no process outside it names its UDID.
3. No live reservation holds it.
4. It has run for 2 hours, unless the reservation that held it is proved dead: a run's whose
   processes are gone, as when a stopped gate's run was killed while it released its members, or one
   whose release is past and whose processes are gone. Such a member goes at once
   (`reap_host.observe`).

**A pool member with no live reservation goes after 2 hours, whoever booted it.** To keep one,
boot a simulator outside the pool, or reserve it with `qk devices reserve`. A member taken with
`qk apple simulator-pool take` is held for an hour (or `take --hold MINUTES`); extend it with
`qk apple simulator-pool extend UDID [--hold MINUTES]`.

**It is cautious.** It erases, deletes and kills nothing. It stops nothing when anything it reads
(processes, device record, admissions, simctl) is unreadable, or when its log, `simulator-reaps.jsonl`
beside the admission log, cannot be written. Before a run it spends at most 60 seconds. It takes the
device record's lock for its final check, so it cannot race a take.

**It releases dead reservations** of pool simulators, on any Mac, so nobody recovers them by hand.
It releases an entry only when every process the entry records is gone; the release is due, or
(for a run's own reservation, never a take) nothing alive names its owner or device; the entry is
certain and its run stayed on this Mac; and simctl shows the simulator shut down. Each release is
logged and printed (`released KEY (UDID), held for owner …`). An entry that is due but not provably
dead stays held, and reap, `qk doctor` and `qk devices status` name it with its exact recovery
command. It names the launcher of the Queuekeeper checkout that printed it, or the standard checkout
if Queuekeeper is running without one. It uses the checkout as its project so the device commands
load from any folder.

For another Mac's entry the command adds `--host HOST`, which runs the recovery through that Mac's
own Queuekeeper checkout under `~/Development/queuekeeper`, using its login shell.

### Cleaning up after a landing

Once an entry lands, its local branch and the worktree that held it are left behind. Queuekeeper
deletes the branch when it can prove it landed, and reports the worktree without removing it.

**The branch is deleted only when all of these hold:**

- The queue's newest entry from that branch has landed, and `origin/main`, freshly fetched, holds
  the commit it landed as.
- The branch's tip is exactly the tip that entry queued (or, for a branch refreshed by merging
  `main`, the tip the queue replayed). Otherwise the branch has no merge of its own, and every
  commit of it that `origin/main` lacks has an equal patch there (`git cherry`, which compares
  patch IDs), since the queue may rebase what it lands.
- It is not `main`, `master` or origin's default branch, and no worktree has it checked out or is
  rebasing or bisecting it.

It is deleted with `git update-ref -d` naming the tip that was checked, so a branch that moved
meanwhile stays. Each deletion is written to the queue's journal as `branch.deleted` and printed
with the command that restores it. Anything else is kept with the reason.

`qk land --wait` does this for its own branch once the entry lands. With `--json`, the result's
`branchCleanup` holds `branch`, `tip`, `entry`, `outcome` (`deleted` or `kept`), `why`, and for a
deletion `how` (`exact`, `contained` or `patch-equivalent`) and `restore`. A branch kept because a
worktree has it checked out also gives that worktree as `heldAt`. A failure here never changes
the landing's exit status. `qk land --repo` leaves the other repository's branches alone.

**A branch checked out in your own worktree** is kept, since you usually land from the worktree
that has it checked out. You can have it removed in either of two ways:

- **At landing:** `qk land --wait --detach-landed`. After the branch passes every other check above,
  it detaches the worktree you ran `qk land` in, and only that one, then deletes the branch.
  It uses the landed commit if its tree matches the branch tip's, and the original tip otherwise,
  so no file changes. When the original tip is outside `origin/main` and the worktree stays
  there, some clients may warn when archiving it. Detaching requires the branch checked out at
  its tip, a clean tracked tree, no merge, rebase, cherry-pick, revert or bisect under way, and
  no other worktree holding the branch.
  Untracked and ignored files are not touched, and the worktree is never removed. The message
  gives the commit where the worktree is detached. In `branchCleanup`, `detached` names the worktree,
  `detachedAt` names that commit, and `detachWarning` carries the archive warning when applicable.
  To undo, run `restore` and then `reattach` (`git -C WORKTREE switch NAME`). If Git refuses the
  deletion, the worktree goes back on the branch. Use it only when you don't need that branch checked out after landing;
  some clients track the session's branch by name.
- **Later:** each worker, when it starts, deletes every branch the queue proves landed that no
  worktree has checked out, using `origin/main` as last fetched. Each deletion is printed in the
  queue's log and journaled as `branch.deleted`. A branch whose worktree has since been removed,
  or switched away from it, therefore goes with the next `qk land` without anyone running
  `qk queue reclaim`.

**Repository-wide**, `qk queue reclaim` deletes every branch that meets the rules above and
reports each linked worktree that holds only landed work: its branch passes the same checks, or it
is detached at a commit `origin/main` holds. A reported worktree is **disposable** when it has no
change, untracked file or operation under way, no process has its working directory, an open file
or an argument inside it, and it holds no ignored files except caches (`__pycache__`,
`.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.hypothesis`, `.DS_Store`, `*.pyc`). Any other
ignored file, such as results, receipts, logs or captures under a build folder, may be evidence,
and keeps it.

**No worktree is removed**, disposable or not: `git worktree remove` deletes ignored files without
warning. Remove one through the project's documented disposal path. A locked worktree is never
listed: the queue worker's checkout, a retired one `qk disk` lists, and qk land's own scratch
worktrees, which `reclaim` handles as the next section says.

```sh
python3 scripts/qk queue reclaim --dry-run
python3 scripts/qk queue reclaim --json
```

`--dry-run` deletes nothing and says what it would. `--json` adds `branches` (as `branchCleanup`
above) and `worktrees` (`path`, `branch`, `head`, `entry`, `disposable`, `why`, and the first few
`evidence` paths with `evidenceCount`) to the scratch-worktree result. Kept branches and worktrees
are a report, not a failure, and do not change the exit status.

### Scratch worktrees an interrupted landing left

`qk land` checks a new entry, and replays a branch, in a locked scratch worktree of the repository
in a temporary folder, removed when it ends. A process killed in between leaves it, locked, and Git's
own pruning never takes a locked worktree. So each scratch worktree has a record, written before it
is added, under the queue's folder in the Git directory: the repository, the path, this Mac, the PID
and start of the process that made it, and what it was for. Its lock's reason names the record.

Each worker removes what it can when it starts, and any session may run:

```sh
python3 scripts/qk queue reclaim [--dry-run] [--json]
```

It removes a scratch worktree only when its record names this repository and this Mac, its maker
has ended (its PID is gone, or runs a process started at another time), the registration's lock
names the record, no process uses it, it holds no change, untracked or ignored file and no
operation under way, and each commit of its HEAD that no ref holds has an equal patch on
origin/main. It removes it without `--force`, and its folder only when nothing else is in it, since
a preflight lane's log there is evidence. A registration whose folder has gone is forgotten alone,
never by a `git worktree prune` of every registration. Anything else is kept with why. It exits 0
when nothing is left but worktrees whose makers still run, and 1 otherwise.

**Older scratch worktrees** were locked with `qk land's trial integration of a new entry, removed
when it ends` (or `eng land's`) and no record. Nothing proves who made them, so `reclaim` lists them
as `legacy` and removes none. The owner resolves each by hand, by its path, never by unlocking or
pruning every worktree:

1. `lsof +D PATH` and `ps -Aww -o pid,args | grep PATH` find no process using it.
2. `git -C PATH status --porcelain --ignored` prints nothing.
3. `git -C REPOSITORY cherry origin/main HEAD_SHA` prints no `+` line, for the HEAD that
   `git worktree list` shows.
4. `git -C REPOSITORY worktree unlock PATH` and `git -C REPOSITORY worktree remove PATH`, without
   `--force`, then remove its empty temporary folder.

**A queue's checkouts whose folder was deleted.** A worker keeps its checkout of the project, and
a project's worker its copy of Queuekeeper, as locked worktrees, of the project and of the
Queuekeeper checkout it loaded. A queue in a temporary folder, as a test project's or a
rehearsal's, left these registered when that folder was deleted, and Git's pruning keeps them. A
worker forgets each such registration of the repository it places one in, and `reclaim` each of its
own repository, when the lock reads `the merge queue's checkout` or `the merge queue's copy of the
toolkit`, the folder has gone, its HEAD is landed and the registration has not changed for an
hour. It removes exactly that registration's folder under `.git/worktrees`, and `--json` lists
each under `gone`. One kept, for a HEAD not landed, makes `reclaim` exit 1.

### Registered Mac builds

Xcode registers a Mac app when it builds it, and macOS when it launches it, and neither is undone.
Stale registrations make the system run an old build's plugins, document types or URL schemes.

So when `qk run` or `qk admit` ends, however it ends, Queuekeeper unregisters each Mac app
(`lsregister -u`) and app extension (`pluginkit -r`) under the derived data its xcodebuilds named,
read from their `-derivedDataPath` or `-xctestrun` while the run goes. A lane needs no option, but:

- **Give each lane its own `-derivedDataPath`.** An xcodebuild without one is not covered (the run
  says so), and a folder another live run uses is left until it is free.
- **Nothing else is touched**: nothing outside the folder or through a link, no iOS app, and never
  a folder that cannot be derived data, such as the home folder, a checkout or Xcode's shared
  default.
- **A killed run** leaves a journal that the next run on that Mac sweeps.

The run prints one line on stderr saying what it unregistered and what it left. A problem here never
changes the run's result.

## Further reading

- [Related tools](related_tools.md) compares Queuekeeper with other merge queues.
- The plugins: [Apple](../plugins/apple/src/queuekeeper_apple/README.md),
  [Android](../plugins/android/src/queuekeeper_android/README.md),
  [Mobile](../plugins/mobile/src/queuekeeper_mobile/README.md),
  [Unity](../plugins/unity/src/queuekeeper_unity/README.md) and
  [Mac desktop](../plugins/mac-desktop/src/queuekeeper_mac_desktop/README.md).
- The [developer guide](developer_guide.md) for how each part works inside.
