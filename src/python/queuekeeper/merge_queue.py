"""A local merge queue for a direct-main repository: `qk queue add`, and a session moves on.

One worker per repository takes everything waiting, cherry-picks it onto origin/main in a checkout
of its own, runs the project's queue lanes there once, and pushes on a pass. When the lanes fail on
a batch it halves the batch until it finds the commit to send back, landing the rest, with each bisect's two halves
gated together, the newer waiting for admission on another Mac (Beside), and the entries that arrive during a
gate gated stacked on its tip on another Mac, landing once it has (Stack, historical issue 241); first, when the lane is
qk unittest, it reruns the failed tests alone, and a batch whose failed tests all pass alone and that changes none
of the files they import lands, with the flakes recorded, and a batch whose real failures
all point at one entry, by a path their output names or a file they import, sends that entry back and gates the
rest at once instead of bisecting, even beside flakes, which it files (Worker.blame, vocaro/queuekeeper#88), as
does a failed test that passed alone but that one entry adds or whose body one entry alone changes
(vocaro/queuekeeper#129). Only a lane's
verdict blames a commit: a run the host left unmeasured runs again, each time once the host has settled,
until queue.noVerdictRuns runs in a row (3 by default) have given none and the batch is sent back. A run a
locked screen voided has its own cap, and its lane runs next only on an unlocked Mac. A batch whose lanes
passed is recorded as passed before its push, so a hold the push meets keeps that verdict, and
`qk queue resume` pushes the commit that passed instead of gating it again. Each round the worker moves to
the toolkit at origin/main, starting itself again from its copy, so that it judges main with the toolkit the
lanes run rather than the code it was started from. A hold says whom it is for: the
owner only for a cause nobody else can fix; a session for every other, which resumes the queue itself once the
cause is dealt with or gone, after the tries a cause that clears by itself gets (worded, run).

The state is in the repository's common Git directory, so every worktree shares it, and a ref holds
each waiting commit, so a branch that moves or goes takes nothing with it:

    <common>/queuekeeper-queue/entries/ID.json   one commit range and its state
    <common>/queuekeeper-queue/logs/             what each round's lanes printed
    <common>/queuekeeper-queue/hold              why the queue stopped, until `qk queue resume`
    <common>/queuekeeper-queue/closed.json       who closed the queue to new entries, why and until when, until `qk queue reopen` or then
    refs/queuekeeper/queue/ID                    the range's tip, until it lands or is removed
    refs/queuekeeper/landed/OLD                  a branch commit a landing replaced under a new hash, kept, and pushed
    ../queuekeeper-workers/NAME/NAME            the worker's checkout, in a folder beside the main checkouts
    ../queuekeeper-workers/NAME/TOOLKIT         its copy of the toolkit, which ../TOOLKIT names from the checkout
"""
import ast
import collections
import contextlib
import copy
import errno
import fcntl
import fnmatch
import functools
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from typing import NamedTuple
import urllib.request
from xml.etree import ElementTree

from . import budgets, disk, plugins, farm, host_health, lane_results, landing_estimate, landing_proofs, lane_progress, lane_report, lane_timing, lane_wait, offload_host, parallel, pins, processes, remote, \
    resources
from . import failure_evidence, failure_trace, interpreters
from .failure_evidence import Evidence
from . import function_map, isolated_execution, isolation, isolation_receipts, lane_width
from . import packaged, plugin_approval, postflight
from . import add_only_json, copies, count_history, events, gate_reuse, git_state, health, landed_cleanup, pre_push, recovery, restartable, \
    stopped_lane, worktree_links, worktree_ownership
from .queue_order import put_first, round_order
from . import config as configuration
from .config import PULL_REQUEST_QUEUE
from .config import DOCS, IMPLICIT_DOCS, NOT_PREFLIGHT, PREFLIGHT_LIMIT, QUICK_LIMIT, quick, quick_check, \
    PROJECT_CHECKOUT_VARIABLE, PROVISION, TOOLKIT_ROOT, admission, implicit_command, launched, queuekeeper_at, \
    lane_to_run, load, names_path, needed_labels, needed_toolchains, parse, preflight, project_checkout, \
    project_siblings, qk_said, sibling_revisions, siblings_in, stays, toolkit_command, full_run, affected_by, affected_lanes, gate_lanes, lane_inputs, matches, member_inputs, selected_members, selects_by, skips_by_inputs, unlocked_screen, unread, unread_declared, unread_lanes, unread_named

MAIN = "refs/remotes/origin/main"
# Where a landing keeps each branch commit it replaced under a new hash, and pushes it beside main (#368).
LANDED_REF = "refs/queuekeeper/landed/"
FETCH = ["fetch", "--no-tags", "origin", f"refs/heads/main:{MAIN}"]
LAUNCHER_BUNDLE = "com.vocaro.queuekeeper.launcher"
LAUNCHER_PROGRAM = "QueueLauncher"
LAUNCHER_REQUIREMENT = f'-R=anchor apple generic and identifier "{LAUNCHER_BUNDLE}"'
# The signed launcher's executable at the start of its arguments, and the app that holds it.
LAUNCHER_ARGUMENTS = re.compile(rf"^(/.+?\.app)/Contents/MacOS/{LAUNCHER_PROGRAM}(?: |$)")
LAUNCHER_INTERVAL = 120
# What runs the worker from a toolkit: `qk queue run` for the main checkout, from the toolkit's src/python.
WORKER_SCRIPT = ("import sys; sys.path.insert(0, sys.argv[1]); from queuekeeper.cli import main; "
                 "sys.exit(main(['--project', sys.argv[2], 'queue', 'run', *sys.argv[3:]]))")
# The signed launcher's default command (Queue.launcher_command): it starts the worker from the queue's own copy of
# the toolkit, and from the shared checkout only while that copy cannot start it, saying why in worker.log when its
# choice changes. It imports nothing of Queuekeeper's and replaces itself with the worker's own command, so that the
# worker's arguments name only the toolkit it runs from (vocaro/queuekeeper#179). Given --which last, it prints its
# choice as JSON instead, for `qk queue launcher-plist` and `qk queue doctor` (Queue.launcher_loads).
LAUNCHER_FIRST_LINE = "# queuekeeper launcher: the queue's toolkit copy first"
LAUNCHER_SCRIPT = LAUNCHER_FIRST_LINE + f"\nWORKER = {WORKER_SCRIPT!r}" + """
import json, os, subprocess, sys
copy, shared, record, *rest = sys.argv[1:]
which = rest[-1:] == ["--which"]
if which: rest = rest[:-1]
def read(where, *words):
    done = subprocess.run(["git", "-C", where, *words], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=60)
    return done.stdout.strip() if done.returncode == 0 else None
def unusable():
    if not os.path.exists(os.path.join(copy, ".git")): return "the queue has no copy of the toolkit yet"
    try:
        mine = read(copy, "rev-parse", "--path-format=absolute", "--git-common-dir")
        theirs = read(shared, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not mine or not theirs or os.path.realpath(mine) != os.path.realpath(theirs):
            return f"its copy at {copy} is no checkout of {shared}'s repository"
        if read(copy, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal") != "":
            return f"its copy at {copy} has uncommitted changes"
        tried = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                                "import queuekeeper.cli, queuekeeper.merge_queue", os.path.join(copy, "src/python")],
                               cwd=copy, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError) as error: return f"its copy at {copy} could not be checked: {error}"
    said = [line.strip() for line in tried.stderr.splitlines() if line.strip()]
    if tried.returncode: return f"its copy at {copy} does not import: {said[-1] if said else 'no output'}"
    return None
why = unusable()
toolkit = shared if why else copy
if which:
    print(json.dumps({"toolkit": toolkit, "copy": copy, "shared": shared, "why": why}))
    sys.exit(0)
choice = json.dumps([toolkit, why])
try:
    with open(record) as kept: known = kept.read()
except OSError: known = None
if known != choice:
    if why: print(f"queue: the signed launcher starts the worker from {shared}, since {why}", file=sys.stderr)
    else: print(f"queue: the signed launcher starts the worker from the queue's copy of the toolkit at {copy}",
                file=sys.stderr)
    sys.stderr.flush()
    try:
        with open(record, "w") as kept: kept.write(choice)
    except OSError: pass
os.execv(sys.executable, [sys.executable, "-c", WORKER, os.path.join(toolkit, "src/python"), *rest])
"""
LAUNCHCTL = "/bin/launchctl"
QUEUED, TESTING, PASSED, LANDED, FAILED, CONFLICT, REMOVED = \
    "queued", "testing", "passed", "landed", "failed", "conflict", "removed"
# Passed is a batch whose lanes passed and whose push has not landed it: Worker.keep and Worker.push_passed.
WAITING = {QUEUED, TESTING, PASSED}
# A waiting entry whose push may have landed, cut off before its answer came by a timeout, a dropped connection or
# the worker's death: its record keeps the push (publishing) until a fetch of origin/main says (Worker.reconcile).
PUBLICATION_UNVERIFIED = "publication-unverified"
# What an entry's record gives the event of its final state (Queue.settle), where it has them. The patch ID lets
# health.came_back count one change added again as one even after a rebase (vocaro/queuekeeper#219).
EVENT_FIELDS = ("tip", "patchId", "why", "log", "landedAs", "landedTip", "landedCommits", "docsOnly", "docsNamed", "ungated",
                "partialGate", "reusedGates", "conflictWith", "failureKind")
# What Worker.older returns for a batch whose lanes gave no verdict, which is no entry's state.
NO_VERDICT_OUTCOME = "no verdict"
# What a lane exits with when it says nothing about the commits: unmeasured, no admission, a
# shared host's configuration, and a worker that lost Local Network access (Worker.older).
NO_VERDICT = {lane_results.UNMEASURED, resources.BUSY, remote.MISCONFIGURED, remote.LOST_ACCESS}
UNITTEST_RERUN_NO_VERDICT = NO_VERDICT | {lane_results.NOT_STARTED, lane_results.TOOL_NOT_STARTED}
# Of those, the exits of a lane that did not run: no Mac admitted it, a shared host's configuration stopped it, or this
# worker can no longer reach another Mac.
UNRUN = {resources.BUSY, remote.MISCONFIGURED, remote.LOST_ACCESS}
# Whom a hold is for, in its reason's first words (worded): the owner only for a cause nobody else can fix, a
# misconfigured shared host, a refused push or credentials; a session for every other, and the session that deals
# with the cause, or finds it gone, clears it with `qk queue resume` itself, never asking the owner (owner's
# decision, 2026-11-04, historical issue 173). CLEARS, a cause that clears by itself, is tried again first (run).
OWNER, SESSION, CLEARS = "owner", "session", "clears"
# Seconds a whole lane may take with its wait for admission: a lane's own limit is 2 h by default
# (processes.DEFAULT_LIMIT), and this allows another two of them in the host's queue.
LANE_LIMIT = 3 * processes.DEFAULT_LIMIT
# How many runs in a row may give no verdict before the batch comes back, unless main's queue.noVerdictRuns says
# otherwise: a busy host clears, so each run after the first waits for it to settle. On 2026-11-04, 8 of 12 of
# ExampleLibrary's gates on another Mac gave none, as the simulators' voices were not ready in time (ExampleLibrary#946),
# and with one retry each pair held the queue until a person resumed it. A third run costs at most one gate and
# one settle wait more, and still bounds retries for a cause that does not clear.
NO_VERDICT_RUNS = 3
# How many runs in a row may end behind a screen that locked during them before the batch comes back: the runs
# queue.noVerdictRuns does not count, which would otherwise retry without end a lane whose screen locks during every
# run. The number is the owner's judgment, accepted on 2026-11-09, not a measurement.
LOCKED_SCREEN_RUNS = 5
# How many runs of one retry series may give no verdict for a verified fault of the other Mac that ran them (an exact
# terminal receipt for a recognized host cause, gate_host_fault with its receiver) before the batch comes back: the
# runs queue.noVerdictRuns does not count, as the owner decided on 2026-11-27 (vocaro/queuekeeper#68), matching the
# locked screen's rule and its number, which would otherwise retry without end a lane
# whose Mac faults on every run.
HOST_FAULT_RUNS = LOCKED_SCREEN_RUNS
# Seconds each retry waits for the host to settle, by admission's load and memory test (resources.pressure), and
# between its looks. A retry started at once met the load that voided the run it repeats, and each such run cost
# example-project's queue a gate of about an hour (#124); a wait no longer than that run costs no more than the retry it saves.
SETTLE_LIMIT = 3600
SETTLE_POLL = 15
# Seconds between the wait's lines in the worker's log while the host stays busy.
SETTLE_REPORT = 600
# queuekeeper's reading of a Mac's screen in a lane's log (cli.screen_reading, offload_host.screen_line).
SCREEN_LINE = re.compile(r"^queuekeeper: (screen: .*)$", re.MULTILINE)
# The line in which a lane says it was not run on a Mac, and why, such as a locked screen, as qk run writes it before
# exiting 75; indented where a group quotes its member's log (parallel.lanes).
NOT_RUN_LINE = re.compile(r"^[ \t]*queuekeeper: (\S+ not run on .+)$", re.MULTILINE)
# The most of an unmeasured test's line a hold's reason quotes.
UNMEASURED_SHOWN = 300
# Times main may move past a passed batch, in carried-over steps, before the batch is gated again.
CARRIES = 3
# What git says, over HTTPS or SSH, when it never reached the remote or the connection ended: a name that did
# not resolve, a connection refused or timed out, one that dropped. It says nothing of the commits, and a brief
# outage clears by itself.
UNREACHED = re.compile(r"Could not resolve host|Temporary failure in name resolution|Failed to connect|Couldn't connect|"
                       r"Connection (refused|reset|closed|timed out)|Operation timed out|Network is unreachable|"
                       r"No route to host|hung up unexpectedly|Could not read from remote|send disconnect|early EOF|"
                       r"unexpected disconnect|SSL_ERROR_SYSCALL|Recv failure|Send failure|Empty reply from server")
# What says the remote answered and refused, which no retry changes: an authentication failure, a missing
# repository, a rejected push. SSH ends a refused key with the "Could not read from remote" of a dropped connection.
REFUSED = re.compile(r"denied|Authentication failed|could not read Username|returned error: 4\d\d|not found|"
                     r"rejected|Host key verification failed|does not appear to be a git repository")
# Seconds before each further try of a fetch or push that did not reach the remote; after the last, the round fails.
BACKOFF = (10, 30, 90, 270)
# What git says of a fetch whose ref another process, such as another queue's fetch of the same sibling checkout, moved
# between this fetch's reading it and locking it (vocaro/queuekeeper#434). A fetch again reads the ref afresh. No other
# reason a ref cannot be locked, such as a lock file left behind or a ref where a directory must be, clears so, and
# remote.RACED is a push's race.
LOST_RACE = re.compile(r"^error: cannot lock ref '[^'\n]+': is at [0-9a-f]+ but expected [0-9a-f]+$", re.MULTILINE)
# Seconds before each further try of a fetch that lost such a race: short, since the winner has finished with the ref.
RACE_WAITS = (1, 2, 5)
# Seconds before the round runs again after a cause that clears by itself, a remote out of reach past its backoff:
# one, five and fifteen minutes, about an hour with the backoffs, no longer than the gate a hold costs; after the
# last, the queue holds for a session (run).
CLEARING_WAITS = (60, 300, 900)
# What a remote says when it refused the key or the token. During GitHub's incident of 2026-11-04 its SSH said so of
# the owner's key from one second to the next, for over an hour, while the same key fetched.
# A push refused so, seconds after a fetch from the same URL went through, is tried again (Worker.push_again).
AUTHENTICATION = re.compile(r"Permission denied \(publickey\)|Authentication failed|Invalid username or token")
# What git says when origin has no main at all, as a repository just created empty has until its first landing, which
# then creates main (fetch_main, Worker.first_landing, #10).
NO_MAIN = re.compile(r"couldn't find remote ref refs/heads/main")
# What git says when a push's --force-with-lease found the ref other than expected: main created meanwhile.
STALE_LEASE = re.compile(r"\(stale info\)")
# A destination ref the server explicitly declined, as Git prints it on stderr.
REJECTED_MAIN = re.compile(r"^\s*!\s+\[remote rejected\][^\n]* -> main(?=\s|$)[^\n]*", re.MULTILINE)
# GitHub's status page, and its component for Git over SSH and HTTPS, which says whether a refusal may be GitHub's.
GITHUB_STATUS = "https://www.githubstatus.com/api/v2/components.json"
GIT_OPERATIONS = "Git Operations"
OPERATIONAL = "operational"
# Seconds between the tries of a refused push while GitHub says Git Operations is not operational, which go on for
# up to SETTLE_LIMIT: as long as a gate, which a hold would cost again.
REFUSAL_POLL = 60
POLL = 5
# Seconds between the worker's tries to bring the shared checkout to origin/main once nothing waits, while only a
# process running from it kept it behind (Worker.catch_up). The tries go on until it moves, with no bound
# (owner's decision, 2026-11-11, historical issue 384): a test sets FOLLOW_LIMIT, in seconds, to end them.
FOLLOW_POLL = 30
FOLLOW_LIMIT = None
# What `qk queue status` says under the worker's wait to move the shared checkout (Worker.catch_up), which leaves
# the queue idle (reading, vocaro/queuekeeper#285).
CATCHING_UP_WORDS = ("this waiting does not block maintenance: no entry waits or tests and no push is pending, so "
                     "`qk queue status --idle` exits 0")

# How Worker.stays begins the reasons catch_up tries again, and how many of the processes it names.
IN_USE = "a process started from it may still run its toolkit"
UNKNOWN_USE = "whether a process started from it still runs is unknown"
SHOWN_USERS = 5
# The record of the shared checkout that follow last left behind origin/main, in queuekeeper-queue, which `qk queue
# status` and `qk queue doctor` show until a follow moves it or it is found at origin/main (Queue.left_behind). From
# 2026-11-23 to 2026-11-25 a hand edit held a shared checkout seven commits behind, and only worker.log said so
# (vocaro/queuekeeper#357). How many of its changed or untracked paths they name.
LEFT_FILE = "shared-checkout.json"
SHOWN_PATHS = 3
# Where the Claude app keeps a project's session worktrees, inside its main checkout (Worker.stays, changed_paths).
SESSION_WORKTREES = ".claude/worktrees"
# Why a queue that does not follow left its main checkout behind (Worker.unfollowed).
UNFOLLOWED = "this queue does not fast-forward it after a landing: its main sets queue.followLandings to false"
# The causes of a checkout left behind that follow itself settles once the runs from it end (left_next); any other is
# a person's to settle.
LEFT_BY_ITSELF = ("running", "unknown")
# What a process that holds the shared checkout is, by its arguments, for checkout_holder: a queue worker started from it
# (Queue.command) and the project it serves, the Apple plugin's build-tool wrapper and the tool, and a qk command.
WORKER_OF = re.compile(r"'queue', 'run'.*?/src/python (\S+)")
SHIMMED = re.compile(r"/_shims/([\w.-]+)(?:\s|$)")
QK_COMMAND = re.compile(r"/(?:bin|scripts)/qk\s+([a-z][\w-]*)")
# What a project's launcher reads first to find the toolkit.
TOOLKIT_VARIABLE = "QUEUEKEEPER_ROOT"
# What carries a worker's bisect progress to the worker that replaces it on a newer toolkit (Worker.move_to).
PROGRESS_VARIABLE = "QUEUEKEEPER_QUEUE_PROGRESS"
# The worker's lock, as a descriptor the worker that replaces it inherits (Worker.move_to, kept_lock).
LOCK_VARIABLE = "QUEUEKEEPER_QUEUE_LOCK"
# The file in the queue's directory that names the toolkit commit a worker moved to (Worker.move_to) until the
# worker started from it finishes a round (Worker.arrived): one that died or held first is not moved to again.
MOVED = "moved"
# In a queue's directory: the last pin set its worker started Queuekeeper with (Worker.pin).
PINS_STARTED = "pins.json"
# Seconds the toolkit at origin/main has to import what a worker runs before a worker moves to it (starts).
STARTS_LIMIT = 120
# How many of a failed run's last lines qk land's refusal quotes (preflight_before_queued, historical issue 283).
PREFLIGHT_SHOWN = 40
# qk land's ordering options, by the entry field each sets. Its emergency options are an entry tested next as a batch
# of its own, and one landed alone on the preflight lanes without the gate, whose written reason --why gives (owner's
# decision, 2026-11-04, historical issue 163). --alone keeps its normal place and reserves its paths (#194).
OPTIONS = {"front": "--front", "noGate": "--no-gate", "alone": "--alone"}
# The trailer an ungated landing adds to its tip, so that main's history says so (Worker.mark_ungated).
UNGATED = "Landed-without-gate"
# While a bisect goes on, the newer half of its suspects gates beside the older half, at once, in a second checkout,
# the two on different Macs (owner's decision of 2026-11-07, historical issue 241): the older half is offered as any
# gate is, and the newer goes to any Mac but the one that admitted the older, if one can start it now (apart). A newer
# half no Mac starts now waits, as before. Until vocaro/queuekeeper#211 the older half ran only on this Mac
# (`qk run --here`) and the newer never on it (`--offload-only`). The second checkout sits beside the worker's, with
# this suffix (Beside), and the newer half looks this often for the Mac that admitted the older.
BESIDE_SUFFIX = "-beside"
# A completed isolation stack keeps its tree here while later probes reuse both other checkouts.
ISOLATION_STACK_SUFFIX = "-isolation-stack"
BESIDE_POLL = 2
# When both halves of a bisect pass outright, though together they failed, no entry fails alone: the worker gates
# subsets of them, one at a time in the newer half's checkout, each subset's verdict kept, and drops entries greedily
# while the rest still fail, down to the fewest that fail together; it sends each of those back naming the others,
# by ID and commit (conflictWith), and the rest gate again (Worker.together). Until then the older half landed and the
# newer gated again on top of it, to come back alone with no word of the entry it fails with. The search follows
# mergetrain's minimize_joint_failure (yongjip/mergetrain, src/mergetrain/git_runner.py, MIT License; see
# THIRD_PARTY_NOTICES.md).
TOGETHER = "fails together"
# While a batch gates, the entries that arrive behind it gate stacked on its tip, on another Mac, in the checkout
# its gate does not use; the batch's push makes that tip origin/main, so the stacked gate's pass lands, and its
# failure or no landing throws the stacked gate away (owner's decision of 2026-11-07, historical issue 241). The
# worker looks for them this often (Worker.watched).
STACK_POLL = 30
# A busy Mac can stay busy over many polls. Wait four polls before reintegrating a declined stack (#348).
STACK_ADMISSION_BACKOFF = 4 * STACK_POLL
STACK_ADMISSION_DECLINED = "queue: no Mac admitted the last lane of this stacked gate"
# Most stacks used to wait to be declined (exit 75) on a busy farm. A stack starts only when a Mac it may go to has
# spare capacity for its final lane by placement's test (Worker.stack_room), and else backs off as a declined one.
STACK_ROOMLESS = "no room for a stack"
NO_ROOM = "no Mac but the batch's"
# A docs-only entry never rides a code gate (owner's rule of 2026-11-11, historical issue 394). Queued beside code
# entries, it lands first in a round of docs entries alone (Worker.docs_ahead); while a code batch gates, it lands
# beside the gate in a checkout of its own with this suffix (Worker.docs_beside), and the code batch's pass carries over
# the documents main gained (Worker.carry). It goes ahead of an older entry only when the two change no path in common.
DOCS_SUFFIX = "-docs"
# The seconds a preflight lane, `qk docs check` or a quick check (config.quick_check: a lane queue.quick lists or a
# light docs lane of its own, since vocaro/queuekeeper#255) may run unadmitted, in the worker's checkout, as a batch's
# lane (Worker.quick): a docs-only batch's since historical issue 394, and a code batch's since vocaro/queuekeeper#169,
# whose round of 2026-11-15 waited 34 min 33 s for admission to check spelling and 8 min 3 s to check docs. The spelling and docs checks took 0.2-1.3 s on this Mac at a load of
# 15-44 on 2026-11-11; one that reaches this limit runs again admitted, as any lane, so a slow check is never a failure.
DOCS_CHECK_LIMIT = QUICK_LIMIT
# The seconds Queuekeeper may take to start in the worker's checkout, loading the project's plugins and running no
# lane, when the worker asks whether a batch's commits are why it could not start (Worker.starts,
# vocaro/queuekeeper#158). A start that reaches this limit says nothing, and the queue holds as it would unasked.
START_LIMIT = 60
# What a gate's lanes return when `qk queue remove` took an entry it tests out of the queue, which stopped them by the
# cancel a thrown-away stacked gate's lanes end with, here or on another Mac, freeing their admission there: no
# verdict on anything, and what is left of the batch gates again (Worker.gate, historical issue 247). The gate looks
# for such a removal this often, and records it on the entries it tests, for `qk queue remove` to say (stopping). A gate
# whose lane still waits to start is stopped the same way for an entry qk land --front --no-gate put first, which then
# lands ahead of it (Worker.first_ungated, vocaro/queuekeeper#26).
WITHDRAWN = "withdrawn"
# What a gate records, in each entry's logs and its gate.ended event, for a lane its own cancel stopped: a stacked gate
# thrown away (Stack.drop) or a lone entry's probe on the main before a bisect's landings once the entry passed
# (Beforehand.finish). Neither reached a limit nor left anything unmeasured, so neither is recorded as unmeasured, though
# the gate still returns no verdict (Worker.gate, vocaro/queuekeeper#302).
CANCELED = "canceled"
# A gate's status for a lane that passed but changed the tracked tree it tested (Worker.unaltered): a failure of the
# batch, which no rerun clears.
ALTERED = 1
REMOVAL_POLL = 5
# A failed qk unittest gate's failed tests are each rerun alone on the batch's commit this many times before a
# bisect, and any rerun's failure makes the failure real; a gate that failed more tests than RERUN_MOST bisects at
# once, as that is no flake (Worker.rerun, owner's decision of 2026-11-07, historical issue 231).
RERUNS = 3
RERUN_MOST = 5
# How long tracing a failure to its entry (Worker.trace) waits for admission, and then runs, before the batch bisects.
TRACE_LIMIT = 1800
TRACE_SCRIPT = ("import sys; sys.path.insert(0, sys.argv[1]); from queuekeeper import failure_trace; "
                "raise SystemExit(failure_trace.main(sys.argv[2:]))")
# The trailer a landing whose gate failed only flaky tests adds to its tip, one per test (Worker.mark_flaky).
FLAKY = "Flaky-test"
# What qk unittest prints last (parallel.unittest_main), each failed process in its verdict as `NAME (RESULT)`,
# each process's output under `== NAME: RESULT (N tests, S s)`, and unittest's line for each failed test.
UNITTEST_SUMMARY = re.compile(r"^queuekeeper unittest: \d+ tests \(\d+ skipped\) in \d+ processes, \d+ at a time, "
                              r"[\d.]+s: (.*)$", re.M)
# What qk unittest prints when it refuses a suite before running anything (parallel.refusals).
REFUSAL = re.compile(r"^queuekeeper unittest: .*; nothing ran$", re.M)
# A line by which qk run, or a dispatch, fails a lane whose tests all passed, as it ran too few of them: fewer than the
# lane's last passing whole run on main on the same Mac, or on any Mac where it has none (count_history.dropped), or than
# its minimumTests (lane_results.require_tests). It is not the line for a fall that a trailer, main or a lane within it
# explains, which starts with the same words, offers no remedy and fails nothing (vocaro/queuekeeper#727).
COUNT_REFUSED = re.compile(r"^(?:queuekeeper|remote|  why): (?:\S+: )?"
                           r"(\S+(?: on [^\n]+?)? executed \d+ tests, \d+ fewer than the [^\n]*"
                           r"\. If tests were removed on purpose, [^\n]*"
                           r"|Expected (?:at least|exactly) \d+ executed tests; observed[^\n]*)", re.M)
# Such a line when main took commits since that run, one of which may have removed the tests the gate lacks
# (count_history.MAIN_MOVED, vocaro/queuekeeper#446): the queue blames no entry for it.
COUNT_SHORT_MAIN_MOVED = re.compile(r"\S+ executed \d+ tests, \d+ fewer than the \d+ its last passing whole run[^\n]*"
                                    r"\. Since that run " + re.escape(count_history.MAIN_MOVED) + r" \d+ commits?[^\n]*")
# Where a count line names the run it is held to: the short id after "executed at" or "'s at".
COUNT_BASELINE = re.compile(r"(?:executed at|'s at) ([0-9a-f]{7,40})\b")
# A test's definition in any language a lane may test, as a diff line adds or removes it: Python's def test, Swift's
# func test, Kotlin's fun test, Java's void test, and an @Test annotation (moved_count).
ANY_TEST_DEFINITION = re.compile(r"^([-+])[ \t]*(?:@Test\b|(?:async\s+)?(?:def|func|fun|void)\s+test\w*\s*\()", re.M)
# A test method's definition a commit removes or adds, in a diff of a suite's Python files (removers).
TEST_DEFINITION = re.compile(r"^([-+])\s*(?:async\s+)?def test\w*\s*\(", re.M)
# How many of the newest gate logs `qk queue doctor` reads back to the last that gave a verdict, and how many of
# them in a row with no verdict make a finding (doctor).
DOCTOR_LOGS = 12
DOCTOR_NO_VERDICTS = 2
FAILED_SHARD = re.compile(r"(\S+) \(((?:[^()]|\([^()]*\))*)\)")
SHARD_HEADER = re.compile(r"^== (\S+): .* \(\d+ tests, [\d.]+s\)$", re.M)
FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^()\s]+)\)", re.M)
# {option: (whether a rerun keeps it, whether it takes a value)} of qk unittest's options, read from its own parser
# by their roles (parallel.UNITTEST_ROLES, vocaro/queuekeeper#259): a rerun keeps the suite and its shape, and drops
# its pace and selection, as it names its own test and runs one process at a time, verbose. An option with no role
# is left out, so a command with it is not rerun, and the worker says so.
RERUN_OPTIONS = {option: (parallel.UNITTEST_ROLES[action.dest] in ("suite", "shape"), action.nargs != 0)
                 for action in parallel.unittest_options() if action.dest in parallel.UNITTEST_ROLES
                 for option in action.option_strings}
GH_TIMEOUT = 60
# Seconds between readings of the CPU busy share of the Mac a gate lane runs on, which the gate's record keeps
# beside its wall time, so that the budget's median can leave out runs made on a loaded host.
# Only readings taken once the lane is admitted count (vocaro/queuekeeper#112).
BUSY_SAMPLE = 60
# Seconds between readings of a gate lane's wait record until it says the lane was admitted (Admission).
ADMISSION_POLL = 1
# How many failed tests, and changed files, a rejection names (Worker.touched_words).
REJECTION_SHOWN = 5
GH_ENV = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
# The worker's account of the round it runs, in queuekeeper-queue, which `qk queue status` shows so that nobody has to read
# worker.log to learn why entries wait: the bisect's halves, each gate's lane, Mac and start, and what each waits for
# (Queue.note, GateWatch). Each running gate's wait record (lane_wait) is read for that this often.
ROUND_FILE = "round.json"
# The lanes that passed in a round another lane of which gave no verdict, for the next round alone (gate_reuse).
PASSES_FILE = "round-passes.json"
# A lane that a locked screen voided this many times in this many days, with no "unlockedScreen" in its settings, is one
# `qk queue doctor` suggests declaring (screen_hints, vocaro/queuekeeper#383). Twice is no coincidence of one lock.
SCREEN_HINT_RUNS, SCREEN_HINT_DAYS = 2, 14
WATCH_POLL = 10
# The most of a lane's results folders that the line naming them lists (result_files): a gate's suites write a few.
RESULT_FOLDERS_NAMED = 8
# A gate whose wait is on a dead or uncertain guard entry that admission has not recovered (resources.Admission's
# stranded refusal, which its wait record says) is stuck, not waiting, once it has waited this long: on 2026-11-07
# ExampleApp's gate waited 86 min behind three dead entries while status said only "waiting" (#315).
STUCK_SECONDS = 15 * 60
# A gate that has waited this long for admission on a Mac whose CPU busy share is under its limit is held back by
# what holds admission there, not by load, and `qk queue doctor` names the holders (idle_waits). On 2026-11-11
# ExampleApp's gate waited 45 min on this Mac, 83% idle, behind one slot held by an iPad Quick Look run at about 3% CPU
# (vocaro/queuekeeper#89). The bound is STUCK_SECONDS's: once a slot frees, an idle Mac admits within
# HEAVY_SETTLE_SECONDS (30 s), so a quarter hour's wait is no settle and no short lane ahead, and it is already three
# quarters of the owner's 20-minute gate goal; a shorter bound would name holders running an ordinary short lane.
IDLE_WAIT_SECONDS = STUCK_SECONDS
WAIT_LIMIT = 6 * 3600
# While nothing about an entry it follows changes, `qk land --wait` and `qk queue wait` say what it still waits for
# this often, the gate's own heartbeat cadence (Follow). On 2026-11-12 an entry's wait printed nothing for 90 minutes,
# behind a failed round and then in its own gate on another Mac (vocaro/queuekeeper#41).
HEARTBEAT = 5 * 60
KEPT_LOGS = 200
GIT_TIMEOUT = 600
# How often Worker.reconcile looks whether a gone worker's push still runs, and how long it gives one it ended to go
# and the remote to apply what it had taken, before its fetch (Worker.outlive).
PUSH_POLL = 2
PUSH_SETTLE = 5
# The folder, beside the main checkouts and outside every repository, that holds each queue's checkouts as
# another Mac holds a run's (offload_host, checkouts/NAME/N/...): QUEUES/NAME/NAME and, beside it, the
# toolkit's copy, so that a project's relative sibling path finds that copy (owner's decision,
# historical issue 104). The folders beside the main checkout it replaces, NAME-queue and NAME-queue-toolkit,
# move there once nothing uses them.
QUEUES = "queuekeeper-workers"
# What locks qk land's scratch worktrees while its trial integration (trial) or its replay of a branch's own
# commits (linear) lasts, so that no sweep takes them.
TRIAL_REASON = "qk land's trial integration of a new entry, removed when it ends"
# The locks of a worker's long-lived worktrees (Worker.place), which outlive the queue's folder when that is deleted.
CHECKOUT_REASON = "the merge queue's checkout"
BESIDE_REASON = "the merge queue's checkout for a bisect's newer half or a stacked gate, beside its own"
TOOLKIT_REASON = "the merge queue's copy of the toolkit"
QUEUE_REASONS = (CHECKOUT_REASON, TOOLKIT_REASON)
# The file whose conflicts the queue may settle, by its name in any directory and in any case.
CHANGELOG = "changelog.md"
HEADING = re.compile(rb"#{1,6}\s")
# The first line of a Markdown list item: a changelog entry.
ITEM = re.compile(rb"([-*+]|\d{1,9}[.)])\s")
# Long enough that no line of a changelog reads as one of `git merge-file`'s markers.
MARKER_SIZE = 32


def shortened(said):
    """said as a hold's reason quotes it: at most UNMEASURED_SHOWN characters."""
    return said if len(said) <= UNMEASURED_SHOWN else said[:UNMEASURED_SHOWN - 3] + "..."


def environment():
    """The environment without what a hook or an admission left in it: a pushing session's GIT_DIR
    would aim the worker's Git at its own checkout, and an inherited admission token would run the
    lanes as nested work whose owner has gone."""
    # Nor the pin set of a run the worker was started from inside: each round makes its own (Worker.pin).
    drop = git_state.local_variables() | {resources.TOKEN, pins.VARIABLE}
    # Nor the session that started it: the worker's lanes are the queue's, not that of whichever session's
    # `qk land` happened to start it, so a session's closeout does not find them as its own (#459).
    drop |= resources.AGENT_SESSION_VARIABLES | {resources.QUEUE_ROUND, resources.ORIGIN}
    # Nor the copy the installed qk chose for this command: each round has the toolkit's (Worker.toolkit).
    variables = {key: value for key, value in copies.without(os.environ).items() if key not in drop}
    # Nor an older python3 first on the PATH: the lanes' bare python3 meets a supported one (lane_python).
    folder, _ = lane_python(variables.get("PATH") or os.defpath)
    if folder: variables["PATH"] = os.pathsep.join([folder, variables.get("PATH") or os.defpath])
    return variables


# The oldest Python that Queuekeeper and the lanes of the projects that use it run under (scripts/qk).
SUPPORTED_PYTHON = (3, 14)
LANE_PYTHONS = {}  # PATH -> (folder, why), as lane_python answered it, so that a process probes each PATH once


def python_version(path):
    """(whether path runs a supported Python, its version as it says, or None when it does not run). One too slow to
    answer, as on a busy Mac, is (None, None): nothing is known of it."""
    try:
        done = subprocess.run([path, "-c", f"import sys; print(sys.version.split()[0]); "
                                           f"sys.exit(sys.version_info < {SUPPORTED_PYTHON})"],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired: return None, None
    except (OSError, subprocess.SubprocessError): return False, None
    return done.returncode == 0, done.stdout.strip() or None


def python_link(target):
    """A folder holding python3, a link to target, that stays where it is made for any later process to share: not
    beside target, which may hold no python3 (a python3.14 only) and is no folder to put first on a PATH, and made
    atomically, since workers and lanes start at once. None when the folder is not this account's own."""
    folder = Path(tempfile.gettempdir()) / f"queuekeeper-python-{os.getuid()}"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.stat().st_uid != os.getuid(): return None
        link = folder / "python3"
        if link.is_symlink() and os.readlink(link) == str(target): return str(folder)
        fresh = folder / f".python3.{os.getpid()}"
        fresh.unlink(missing_ok=True)
        fresh.symlink_to(target)
        os.replace(fresh, link)
    except OSError: return None
    return str(folder)


def activated(path):
    """Whether path is in the virtual environment the process was started in, a person's own choice of Python."""
    return any(os.environ.get(name) and Path(path).is_relative_to(os.environ[name])
               for name in ("VIRTUAL_ENV", "CONDA_PREFIX"))


def lane_python(search):
    """(folder, why) for the lanes of a worker whose PATH is search. A lane's command often names a bare python3, which
    the PATH of the shell that started the worker chose: Xcode's 3.9.6 first, from a Codex shell that rebuilds its
    PATH, so that every entry came back before a test ran, for a failure that was not the change's own
    (vocaro/queuekeeper#441). When that python3 is a supported one, is too slow to say, or is in an activated virtual
    environment, folder and why are None, and that choice stands. Otherwise folder is one to put first, holding a python3 that is: the first later one on the
    PATH, else the interpreter running this process, which is one. When no supported python3 can be had, folder is
    None and why names the interpreter, for the worker to hold on (Worker.round). Commands that name a Python by its
    path, and a copy the installed qk starts with a fixed Python (copies), are not changed."""
    # A folder since cleaned out of the temporary folder is made again.
    if search not in LANE_PYTHONS or (LANE_PYTHONS[search][0]
                                      and not os.access(Path(LANE_PYTHONS[search][0]) / "python3", os.X_OK)):
        first = shutil.which("python3", path=search)
        ok, version = (True, None) if first and activated(first) else python_version(first) if first else (False, None)
        if ok is None: return None, None  # and asked again
        if ok: LANE_PYTHONS[search] = (None, None)
        else:
            seen = {os.path.realpath(first)} if first else set()
            candidates = []
            for entry in search.split(os.pathsep):
                other = os.path.join(entry, "python3")
                if entry and os.path.realpath(other) not in seen and os.access(other, os.X_OK):
                    seen.add(os.path.realpath(other))
                    candidates.append(other)
            if sys.executable: candidates.append(sys.executable)
            target = next((other for other in candidates if python_version(other)[0]), None)
            folder = python_link(target) if target else None
            now = f"{first} is Python {version}" if first and version else f"{first} does not run" if first \
                else "no python3 is on it"
            LANE_PYTHONS[search] = (folder, None) if folder else (None, (
                f"the worker's PATH finds no python3 that is Python {'.'.join(map(str, SUPPORTED_PYTHON))} or "
                f"newer: {now}, and neither a later one on the PATH nor {sys.executable or 'this interpreter'} "
                "could stand in for it"))
    return LANE_PYTHONS[search]


def git(directory, *arguments, hooks=True, check=False, timeout=GIT_TIMEOUT, started=None):
    """Git in directory. Without hooks, for what the worker does in its own checkout: a project's
    checkout hook may open an editor on the owner's screen. started, when given, is called with the
    process's PID as soon as it runs, before its answer, as Worker.pushing records a push's."""
    command = ["git", *([] if hooks else ["-c", "core.hooksPath=/dev/null"]), "-C", str(directory), *arguments]
    if started is None:
        done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=environment(),
                              timeout=timeout)
    else:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              stdin=subprocess.DEVNULL, env=environment()) as process:
            try:
                started(process.pid)
                output, errors = process.communicate(timeout=timeout)
            except BaseException:
                # As subprocess.run does: a push this process gave up on, or died over, is no orphan of it.
                process.kill()
                process.wait()
                raise
        done = subprocess.CompletedProcess(command, process.returncode, output, errors)
    if check: checked(done, arguments)
    return done


# Whether an entry's tip is in a base, by commit IDs and the queue: a bisect integrates the same entries on the same
# base round after round, and each answer costs 5 to 8 Git calls (vocaro/queuekeeper#257). Commits never change, so an
# answer Git gave in full, every call exiting 0 or 1, holds for as long as the process runs.
CONTAINED = {}
CONTAINED_LIMIT = 4096
COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def contained(queue, checkout, base, tip):
    """landing_proofs.contained of tip in base, Git run in checkout, kept for base and tip given as commit IDs."""
    key = (str(queue.root), base, tip) if COMMIT_ID.fullmatch(base or "") and COMMIT_ID.fullmatch(tip or "") \
        else None
    if key in CONTAINED: return CONTAINED[key]
    whole = True
    def read(*words):
        nonlocal whole
        done = git(checkout, *words)
        whole = whole and done.returncode in (0, 1)
        return done
    how = landing_proofs.contained(read, base, tip)
    if key and whole:
        if len(CONTAINED) >= CONTAINED_LIMIT: CONTAINED.clear()
        CONTAINED[key] = how
    return how


class Hold(ValueError):
    """Why the worker stops, and for whom: OWNER, SESSION or CLEARS (worded, run)."""
    def __init__(self, kind, why):
        super().__init__(why)
        self.kind = kind


class NoLocalNetwork(Exception):
    """The worker's process has lost Local Network access (remote.local_network_lost): it exits, holding nothing, so
    that a live session starts the next worker (run)."""


class Refused(ValueError):
    """An entry qk land queued nothing of, since the round's integration of it does not apply (check). qk land and
    `qk queue add` exit 1 for it, as `qk land --wait` does for an entry that came back. waits_for names the entries
    ahead that it conflicts with alone, not with origin/main, which `qk land --wait` waits for before it checks again
    (historical issue 302); it is empty for any other refusal. closed is the closure's record (Queue.closed) when
    the queue refused it as closed to new entries, and None for any other refusal. recovery, when given, is the
    structured recovery (recovery.advice) that `--json` reports for it in place of the generic one, as for a branch
    behind origin/main's configuration (behind_main_config). built_on holds the records of the queued entries the
    refused one was built on (built_on), which `qk land --wait` gives add again."""
    def __init__(self, words, waits_for=(), closed=None, recovery=None):
        super().__init__(words)
        self.waits_for = list(waits_for)
        self.closed = closed
        self.recovery = recovery
        self.built_on = []


# How long a closure lasts without --for, and the most --for may ask (vocaro/queuekeeper#286). A closure with no end
# refused every `qk land` once its closer was gone: on 2026-11-19 a session closed the queue at 13:04 to rewrite
# main's history, and two hours later it was still closed with no worker running. An hour covers waiting out a round
# and the maintenance after it; a closer that needs longer says so with --for or renews with --extend. A day bounds
# even a closure that asks: no closure outlives its closer by more.
CLOSE_SECONDS, CLOSE_LIMIT_SECONDS = 3600, 86400


def closing_seconds(text):
    """The seconds a --for DURATION names, such as 90s, 30m, 2h or 1h30m, or bare seconds. A ValueError for anything
    else, for no time at all, or for more than CLOSE_LIMIT_SECONDS."""
    words = text.strip().lower() if isinstance(text, str) else ""
    if re.fullmatch(r"\d+", words): seconds = int(words)
    elif re.fullmatch(r"(\d+[hms])+", words):
        seconds = sum(int(number) * {"h": 3600, "m": 60, "s": 1}[unit] for number, unit in re.findall(r"(\d+)([hms])", words))
    else: raise ValueError(f"--for takes a duration such as 30m, 2h or 1h30m, not {text!r}")
    if not 0 < seconds <= CLOSE_LIMIT_SECONDS:
        raise ValueError(f"--for takes more than no time and at most {resources.duration(CLOSE_LIMIT_SECONDS)}, so that "
                         f"no closure outlives its closer for long; {text} is {resources.duration(seconds)}")
    return seconds


def local_time(at):
    """A time as the queue's lines say it."""
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))


def closed_words(closure):
    """A closure (Queue.closed) as `qk queue status` and a refusal say it: who closed the queue, when, for how long so
    far, and why."""
    since = closure.get("at")
    when = (f" since {local_time(since)} ({resources.duration(max(0, time.time() - since))} ago)"
            if isinstance(since, (int, float)) else "")
    return (f"closed to new entries by {closure.get('by') or 'an unnamed session'}{when}: "
            f"{closure.get('why') or 'no reason given'}")


def lapse_words(closure):
    """When a closure (Queue.closed) reopens the queue by itself, and how its closer keeps it closed for longer."""
    until = closure["until"]
    return (f"it reopens by itself at {local_time(until)}, in {resources.duration(max(0, until - time.time()))}, unless its "
            "closer renews it with `qk queue close --extend`")


def require_intake(tip):
    if reason := offload_host.farm_pause_reason():
        raise Refused(f"{tip[:12]} is not queued: {reason}")


@contextlib.contextmanager
def intake(tip):
    """Do not acknowledge a farm pause midway through replacing a branch's earlier entries."""
    directory = resources.slot_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordination.lock").open("a+") as bridge:
        fcntl.flock(bridge, fcntl.LOCK_SH)
        require_intake(tip)
        yield


def closed_refusal(tip, closure):
    """The refusal of tip by a queue closed to new entries (vocaro/queuekeeper#32): nothing was queued, the entries
    already in the queue finish, and the queue reopens by itself at the closure's deadline (#286), or sooner when
    whoever closed it reopens it. Any session may reopen a closure whose closer is gone."""
    return Refused(f"{tip[:12]} is not queued: the queue is {closed_words(closure)}. Entries already in it "
                   f"finish, and {lapse_words(closure)}. Whoever closed it runs `qk queue reopen` once done; if that "
                   "session is gone, any session may. Run `qk land` again once `qk queue closed` exits 1",
                   closed=closure)


def worded(kind, cause):
    """A hold's reason: whom it is for, in its first words, then its cause, then who runs `qk queue resume`. A hold
    is for the owner only when nobody else can fix its cause; every other is a session's, and the session that deals
    with the cause, or finds it gone, resumes the queue itself and says so, never asking the owner, whose standing
    instruction is that landings keep moving without him (2026-11-04, historical issue 173)."""
    if kind == OWNER:
        return (f"for the owner, since nobody else can fix it: {cause}; once it is fixed, any session that finds the "
                "cause gone runs `qk queue resume` and says so")
    return (f"for a session, not the owner: {cause}; the session that fixes it, or any session that finds it gone, "
            "runs `qk queue resume` itself and says so")


def failure(done, arguments, tries=1):
    return (f"`git {shlex.join(arguments)}` exited {done.returncode}{f' {tries} times' if tries > 1 else ''}: "
            f"{done.stderr.strip() or 'no output'}{unlinked(done)}")


def unlinked(done):
    """What to add to Git's failure in a checkout whose link to its repository is broken (worktree_links.hint), as
    renaming the project's folder leaves it: Git's own words name neither cause nor repair."""
    words = list(done.args) if isinstance(done.args, (list, tuple)) else []
    return worktree_links.hint(words[words.index("-C") + 1], done.stderr) if "-C" in words[:-1] else ""


def checked(done, arguments, tries=1):
    if done.returncode: raise ValueError(failure(done, arguments, tries))
    return done


def unreached(said):
    """Whether git's stderr says it did not reach the remote, rather than that the remote refused."""
    return bool(UNREACHED.search(said)) and not REFUSED.search(said)


def pause(seconds):
    """The backoff's wait, apart from every other sleep, for a test to replace."""
    time.sleep(seconds)


def now():
    """The monotonic clock a settling wait reads, for a test to replace."""
    return time.monotonic()


def reach(directory, *arguments, say=print, check=False, allow=None, started=None, retrying=None):
    """Git in directory for what talks to the remote, a fetch or a push: one that did not reach it is tried
    again after each of BACKOFF, and a fetch that lost a race for its ref (LOST_RACE) after each of RACE_WAITS, and
    only then fails, as anything else does at once. With check, a failure is a Hold: one that clears by itself for a remote still out of reach, the owner's for a refusal, which only he
    can fix, and a session's for anything else; a failure whose message allow, a pattern, finds is returned instead.
    started is git's, for each try. retrying records a lost reply before starting the next one."""
    backoff, races, tries = iter(BACKOFF), iter(RACE_WAITS), 0
    while True:
        tries += 1
        done = git(directory, *arguments, **({"started": started} if started else {}))
        said = done.stderr.strip()
        if done.returncode == 0: break
        raced = LOST_RACE.search(said) if arguments[0] == "fetch" else None
        if raced: delay, what, why = next(races, None), "lost a race for its ref", raced[0]
        elif unreached(said): delay, what, why = next(backoff, None), "did not reach the remote", said.splitlines()[-1]
        else: break
        if delay is None: break
        if retrying is not None: retrying()
        say(f"`git {arguments[0]}` {what}, so trying again in {delay}s: {why}")
        pause(delay)
    if check and done.returncode and not (allow and allow.search(said)):
        raise Hold(CLEARS if unreached(said) else OWNER if REFUSED.search(said) else SESSION, failure(done, arguments, tries))
    return done


def pushing_start(pid):
    """When the process pid started, as the kernel records it (resources.kernel_start), so that a later look knows it
    for the same push and not a process that took its PID: None when it runs no more or the kernel cannot say."""
    try: return resources.kernel_start(pid)
    except OSError: return None


def push_runs(attempt):
    """Whether the git push of attempt, one of a push's records (Worker.pushing), still runs as itself."""
    if not (attempt.get("pid") and attempt.get("start")): return False
    return offload_host.same_start(attempt["start"], pushing_start(attempt["pid"])) is not False


def pushes_of(entry):
    """The pushes an entry's record keeps whose answer never came: the one under way (publishing), then those an
    earlier fetch did not find on origin/main (pushedBefore), which may land yet (Worker.reconcile)."""
    return ([entry["publishing"]] if entry.get("publishing") else []) + list(entry.get("pushedBefore") or [])


def fetch_main(directory, say=print):
    """Fetch origin's main into MAIN: True, or False when origin has no main, as a repository created empty has until
    its first landing creates it (#10), with any MAIN an earlier fetch left deleted. Any other failure holds, as
    reach's check says."""
    if reach(directory, *FETCH, say=say, check=True, allow=NO_MAIN).returncode == 0: return True
    git(directory, "update-ref", "-d", MAIN)
    return False


def main_commit(directory):
    """origin/main's commit as last fetched, or None when origin had no main (fetch_main)."""
    found = git(directory, "rev-parse", "--verify", "--quiet", f"{MAIN}^{{commit}}")
    return found.stdout.strip() if found.returncode == 0 else None


GITHUB_REMOTE_PREFIX = re.compile(r"(?:ssh://)?git@github\.com[:/]|https://(?:[^@/]+@)?github\.com/")


def on_github(url):
    """Whether a remote's URL is GitHub's, whose status page can say whether a refusal is its own."""
    return bool(GITHUB_REMOTE_PREFIX.match(url))


def github_repository(url):
    """The lowercased owner/name of a GitHub remote, if known from its URL."""
    prefix = GITHUB_REMOTE_PREFIX.match(url)
    if not prefix: return None
    name = url[prefix.end():].rstrip("/").removesuffix(".git")
    return name.lower() if re.fullmatch(r"[\w.-]+/[\w.-]+", name) else None


def landing_identity(root):
    """Match the destination the worker pushes to without sharing its URL or credentials."""
    try:
        origin = git(root, "remote", "get-url", "--push", "origin", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    url = origin.stdout.strip() if origin.returncode == 0 else ""
    if not url: return None
    repository = github_repository(url)
    destination = f"github.com/{repository}" if repository else url
    return hashlib.sha256(os.fsencode(destination)).hexdigest()


@contextlib.contextmanager
def advertise_landing(identity):
    """Several local processes can advertise one origin. Loss of observation must not stop a landing."""
    with contextlib.ExitStack() as files:
        if identity is not None:
            with contextlib.suppress(OSError):
                marker = offload_host.landing_marker(identity)
                marker.parent.mkdir(parents=True, exist_ok=True)
                held = files.enter_context(marker.open("ab"))
                fcntl.flock(held, fcntl.LOCK_SH)
        yield


def concurrent_landing(identity):
    """Warn only on an affirmative, bounded read of another Mac's landing lock."""
    if identity is None:
        return
    try:
        # A paused Mac still accepts its own local landings.
        hosts = {mac["ssh"]: mac["name"] for mac in farm.read()}
        if not hosts:
            return
        readings = remote.read_macs(hosts, lambda host: remote.ask(host, {"activeLanding": identity}, timeout=3),
                                    3, name=hosts.__getitem__)
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    active = [name for name, reading in readings.items()
              if isinstance(reading, dict) and reading.get("active") is True]
    if active:
        print(f"queue: warning: this repository also has an active landing on {', '.join(active)}; "
              "a concurrent push can require this gate to run again", file=sys.stderr, flush=True)


def start_after_submission(queue):
    """Advertise before probing, so simultaneous submissions can see each other before their workers start."""
    identity = landing_identity(queue.root)
    with advertise_landing(identity):
        queue.start()
        concurrent_landing(identity)


def git_operations():
    """(status, None) of GitHub's Git Operations, such as operational or partial_outage, or (None, why not)."""
    asked = urllib.request.Request(GITHUB_STATUS, headers={"User-Agent": "queuekeeper", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(asked, timeout=20) as answer: components = json.load(answer)["components"]
        status = next((part.get("status") for part in components if part.get("name") == GIT_OPERATIONS), None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return None, f"GitHub's status could not be read: {error}"
    if not isinstance(status, str): return None, f"GitHub's status names no {GIT_OPERATIONS}"
    return status, None


def text(directory, *arguments):
    return git(directory, *arguments, check=True).stdout.strip()


def git_paths(directory, command, *arguments):
    """The paths a Git command such as `diff --name-only` lists, each as it is. Without -z Git quotes a name that holds
    an accent, a quote, a backslash or a tab, and the quoted name matches no lane's inputs, so its lanes would not run.
    A byte that is no UTF-8 becomes an escape, which leaves the folders and the suffix that the rules read."""
    done = subprocess.run(["git", "-C", str(directory), command, "-z", *arguments], capture_output=True,
                          stdin=subprocess.DEVNULL, env=environment(), timeout=GIT_TIMEOUT)
    said = done.stderr.decode(errors="replace")
    checked(subprocess.CompletedProcess(done.args, done.returncode, "", said), (command, *arguments))
    return [name.decode(errors="backslashreplace") for name in done.stdout.split(b"\0") if name]


def altered(checkout, head):
    """The tracked paths checkout no longer has as head has them, staged or not, with "HEAD" first when its HEAD moved
    off head: what a lane that passed changed of the tree it tested. The queue pushes head, the commit it built, so a
    lane that rewrote it tested a tree that would not land (Worker.gate). Files Git does not track, such as a lane's
    build products and results, are no change."""
    files = [name for name in git(checkout, "diff", "--name-only", "--no-renames", "-z", head, hooks=False,
                                  check=True).stdout.split("\0") if name]
    return (["HEAD"] if text(checkout, "rev-parse", "HEAD") != head else []) + files


def altered_remotely(dispatch):
    """What offload_host.altered found a lane changed in another Mac's checkout, by the dispatch directory's receipt:
    a list of paths, empty for none or when the receipt says nothing of it, or a string, why it could not be read."""
    try: found = json.loads((Path(dispatch) / "source.json").read_text()).get("result", {}).get("altered") or []
    except (OSError, ValueError, AttributeError) as error: return f"its receipt could not be read: {error}"
    if isinstance(found, dict): return found.get("error") or "it could not be read"
    return [name for name in found if isinstance(name, str)] if isinstance(found, list) else []


def altered_words(lane, files, where=""):
    """The sentence that sends a batch back for files, the tracked paths lane changed (altered)."""
    named = ", ".join(files[:10]) + (f" and {len(files) - 10} more" if len(files) > 10 else "")
    return (f"{lane} passed but changed the tracked files it tested{where}: {named}. The queue lands the commit it "
            "built, not the tree a lane leaves, so a lane must leave tracked files as it found them")


def configured(config, name):
    """Whether name is a lane the queue can run for this project: one its configuration gives."""
    return name in config.get("lanes", {})


def preflighted(config):
    """The preflight lanes the queue runs for this project, in order (config.preflight), that it can run (configured)."""
    return [name for name in preflight(config) if configured(config, name)]


class ImplicitProvision(str):
    """The provision lane when a round adds it for checkout setup."""


def lanes_of(config, changed=()):
    """The lanes a batch must pass, in order: the project's preflight lanes (preflighted), then an independent
    provision step when needed, then the docs lanes of a batch whose changed
    paths hold documents beside code (docs_also), and then `queue.lanes` or its gate lane: those of them that main's
    gate lanes' inputs select for the paths changed (affected_lanes), every one where no lane gives inputs."""
    named = affected_lanes(config, changed)
    if not named:
        raise ValueError(f"{config.get('name')} has no gate lane, so the queue has nothing to run: name the lane "
                         "holding what a commit must pass before it lands gate")
    first = [name for name in preflighted(config) if name not in named]
    docs = docs_also(config, changed, named)
    policy = config.get("queue", {})
    # qk run provisions the checkout that actually runs a lane. Keep the separate step for quick docs checks,
    # reuse probes, explicit policy, or when the batch could have changed the provision lane's definition.
    if configured(config, PROVISION) and PROVISION not in named and (
        docs or policy.get("reuseGate") or PROVISION in policy.get("hookCoveredBy", {})
        or PROVISION in gate_lanes(config) or "queuekeeper.json" in changed
    ):
        explicit = (PROVISION in first or PROVISION in docs or PROVISION in gate_lanes(config)
                    or PROVISION in policy.get("hookCoveredBy", {}))
        first.append(PROVISION if explicit else ImplicitProvision(PROVISION))
    return first + [lane for lane in docs if lane not in first] + named


def docs_also(config, changed, named):
    """The docs lanes that a batch changing both documents and code runs as well as named, its gate lanes: those
    docs_lanes gives for its docs paths, when it changes some and other paths too, less a lane named holds, itself,
    as a group's member or by its tests (gate_held), and less the preflight lanes, which lanes_of runs anyway. A gate need
    not check what the docs lanes check, and on 2026-11-12 an example project's gate ran three times on a commit that took
    its AGENTS.md past the 32 KiB its docs lane allows, and never said so (vocaro/queuekeeper#122). Empty for a
    batch of documents alone, which docs_lanes takes, or of code alone."""
    held = gate_held(config, changed, named)
    return [lane for lane in docs_beside_code(config, changed, named) if lane not in held]


def docs_beside_code(config, changed, named):
    """docs_also's lanes, with those whose tests a gate lane runs (gate_held)."""
    changed = sorted(changed)
    # A path that only the gate lanes' inputs leave unread is no document: the docs lanes have nothing of it to check.
    docs = [path for path in changed if docs_lanes(config, [path]) and not skips_by_inputs(config, path)]
    if not docs or len(docs) == len(changed): return []
    lanes = config.get("lanes", {})
    held = set(named) | {member for name in named if isinstance(lanes.get(name), dict)
                         for member in lanes[name].get("parallel", ())}
    held.update(preflighted(config))
    return [lane for lane in docs_lanes(config, docs) or [] if lane not in held]


def gate_held(config, changed, named):
    """{docs lane: (gate lane, the names it selects)} of the docs lanes of a batch that changes documents and code
    whose tests one of named, its gate lanes, runs: the docs lane is a plain qk unittest lane that selects tests by name, and
    the gate lane runs the whole of the same suite, where each such name is a discovered test. The gate then runs them
    under its own admission, a narrowed one too (Worker.narrow). As lanes of their own they each waited for admission
    first, and the gate ran them again: of 82 such rounds up to 2026-12-28, half waited over 11 minutes for four lanes
    of seconds, and one three hours (vocaro/queuekeeper#694)."""
    lanes, suites, found = config.get("lanes", {}), {}, {}
    for name in named:
        member, chosen = unittest_member(lanes, name), selected_members(config, name, changed) if changed else None
        whole = unittest_arguments(lanes[member].get("command")) if member else None
        if whole and not whole.names and not whole.selectors and (member == name or chosen is None or member in chosen):
            suites.setdefault(suite_key(whole), name)
    for lane in docs_beside_code(config, changed, named) if suites else ():
        settings = lanes.get(lane)
        # A lane that says more of how or where it runs than these keys is run as it says.
        if not isinstance(settings, dict) or set(settings) - {"command", "timeout", "resource"}: continue
        asked = unittest_arguments(settings.get("command"))
        if asked and asked.names and not asked.selectors and suite_key(asked) in suites:
            found[lane] = suites[suite_key(asked)], list(asked.names)
    return found


# The configuration text by checkout and commit ID: each round reads the same commits' many times over, and a commit
# never changes (vocaro/queuekeeper#588).
CONFIG_SOURCES = {}
CONFIG_SOURCES_LIMIT = 256


def config_source(root, commit):
    """The configuration text at commit. A checkout's working tree can lag behind it."""
    key = (str(root), commit) if COMMIT_ID.fullmatch(commit) else None
    if key in CONFIG_SOURCES: return CONFIG_SOURCES[key]
    shown = git(root, "show", f"{commit}:queuekeeper.json")
    if shown.returncode: raise ValueError(f"{commit} has no queuekeeper.json: {shown.stderr.strip() or 'no output'}")
    if key:
        if len(CONFIG_SOURCES) >= CONFIG_SOURCES_LIMIT: CONFIG_SOURCES.clear()
        CONFIG_SOURCES[key] = shown.stdout
    return shown.stdout


def config_at(root, commit):
    """The project's validated configuration at commit, for queue decisions."""
    return parse(config_source(root, commit))


def has_config(root, commit):
    """Whether commit holds a queuekeeper.json, which origin/main lacks until a project's first landing (#10)."""
    return git(root, "cat-file", "-e", f"{commit}:queuekeeper.json").returncode == 0


def isolation_data(root, revision):
    """Read just data. In particular config_at would import plugins before we know what the batch needs.
    A missing file or broken JSON is for main_config's existing adoption and repair paths to diagnose."""
    if not revision: return {}
    try: source = config_source(root, revision)
    except ValueError:
        if has_config(root, revision): raise
        return {}
    try: value = json.loads(source)
    except json.JSONDecodeError: return {}
    return value if isinstance(value, dict) else {}


def check_landing(root, protected, candidate, changed):
    """Check the lanes that main selects, with the definitions that would run. Only a project with
    requirements needs to look up paths at this point. No preflight, reuse probe or launcher may run first."""
    policy = isolation.operator(root)
    if not (policy or isolation.declared(protected) or isolation.declared(candidate)): return {}
    try:
        settings = protected if gate_lanes(protected) else as_batch(copy.deepcopy(candidate))
        paths = changed()
        selected = docs_lanes(settings, paths) or lanes_of(settings, paths)
        required = isolation.requirements(candidate, selected, policy, protected=protected)
        isolated_execution.check_queue(candidate, required, protected=protected)
        return required
    except (AttributeError, KeyError, TypeError) as error:
        # These selectors usually see validated data. A malformed lane list must not start the project either.
        raise isolation.Invalid(f"Cannot select lanes for isolation from queuekeeper.json: {error}") from error


def main_config(root, tip):
    """The settings qk land judges an entry at tip by while origin/main has a queuekeeper.json: origin/main's, parsed by
    this code. When this code cannot read origin/main's, the refusal says the fault is in origin/main's file, not the
    entry's (vocaro/queuekeeper#295). A tip behind origin/main, whose copy at the fork this code reads, is refused with
    a rebase onto origin/main (behind_main_config, vocaro/queuekeeper#279). Otherwise, when tip's own queuekeeper.json
    reads, as an entry's that fixes main's does, it gates this landing, less what only main may say (as_batch), as for a
    project's first landing (#10), and the round reads it the same way (Worker.settings): a refusal of main's file must
    not strand the project outside the queue, with only a push by hand to fix it."""
    try: return config_at(root, MAIN)
    except ValueError as error: broken = error
    main = text(root, "rev-parse", MAIN)
    said = (f"origin/main's queuekeeper.json at {main[:12]}, which the queue judges every entry by, cannot be read by "
            f"this Queuekeeper: {broken}. That is origin/main's file, not {tip[:12]}'s")
    behind = behind_main_config(root, tip, said)
    if behind: raise behind
    if not has_config(root, tip):
        raise ValueError(f"{said}, and {tip[:12]} has no queuekeeper.json to land in its place: commit one that fixes "
                         "it and land that")
    try: own = as_batch(config_at(root, tip))
    except ValueError as error:
        raise ValueError(f"{said}; {tip[:12]}'s own cannot be read either: {error}. Fix queuekeeper.json in this "
                         "entry, as main's needs, and land it again") from error
    print(f"queue: {said}. {tip[:12]}'s own reads, so it gates this landing, all but its "
          f"queue.{' and queue.'.join(MAIN_ONLY)}, and main's from then on", file=sys.stderr)
    return own


def behind_main_config(root, tip, said):
    """A refusal of tip, as Refused, when origin/main's queuekeeper.json, which this code cannot read (said), changed
    after tip branched from origin/main, and the copy at the fork reads: the branch predates what main's file now
    says, such as a key added there, and its Queuekeeper does not know it (vocaro/queuekeeper#279). Rebasing onto
    origin/main brings the code that reads it, in Queuekeeper's own repository, or the toolkit pin that does. None when
    tip holds origin/main, when main's file is as it was at the fork, or when the fork's copy cannot be read either."""
    if git(root, "merge-base", "--is-ancestor", MAIN, tip).returncode == 0: return None
    fork = git(root, "merge-base", tip, MAIN).stdout.strip()
    if not fork or git(root, "diff", "--quiet", fork, MAIN, "--", "queuekeeper.json").returncode == 0: return None
    if has_config(root, fork):
        try: config_at(root, fork)
        except ValueError: return None
    words = (f"{tip[:12]} is not queued: {said}. origin/main changed it after this branch left origin/main at "
             f"{fork[:12]}, whose copy this code reads: the branch is behind origin/main, and its Queuekeeper predates "
             "what main's file now says. Rebase onto origin/main (git rebase origin/main) and land it again")
    return Refused(words, recovery=recovery.advice("behind-main", "session", True, "rebase", words,
                                                   [["git", "rebase", "origin/main"]]))


# The settings only main may give, since each loosens what the queue checks: the pre-push hook a lane covers, the
# paths that skip the gate, as each gate lane's inputs do too (as_batch), the preflight lanes, which can be none, and
# the quick checks, which skip admission (vocaro/queuekeeper#255). A batch whose lanes the queue runs, because main
# names none yet, gives none of them (#10, vocaro/queuekeeper#69).
MAIN_ONLY = ("hookCoveredBy", "unread", "preflight", "quick", "fullRun", "addOnlyJson", "reuseGate")


def as_batch(config):
    """config, a batch's own, with what only main may say (MAIN_ONLY) left out, and each lane's inputs, which skip
    the gate as queue.unread does."""
    for key in MAIN_ONLY: config.get("queue", {}).pop(key, None)
    for lane in config.get("lanes", {}).values():
        if isinstance(lane, dict): lane.pop("inputs", None)
    return config


def blank(line):
    return not line.strip()


def entry_lines(lines):
    """Whether each blank line among lines, one side of a conflict block, only parts list entries: what follows it,
    if anything, starts one, and so does the side's first line. A paragraph set off by a blank line is no entry."""
    text_ = [index for index, line in enumerate(lines) if not blank(line)]
    return ITEM.match(lines[text_[0]]) and all(ITEM.match(lines[index]) for index in text_[1:] if blank(lines[index - 1]))


def both_added(before, ours, base, theirs, held):
    """What one conflict block becomes, or None unless each side only adds whole lines at one place in a
    section, with none of the commit's lines already in the file: the new lines, then those ahead of them.
    The place is directly below a heading or, when each side's lines start an entry, below an entry, as
    when two branches each put their line second (#130). A blank line both sides add around their lines
    stays where it is. A blank line only one side adds, or one between a side's entries, stays with its side
    when every side's lines are list entries (vocaro/queuekeeper#633). Any other blank line, or a heading,
    is no longer a list of entries, and keeping both could put them under the wrong section."""
    if base or not ours or not theirs or not all(line.endswith(b"\n") for line in ours + theirs): return None
    start = end = 0
    shortest = min(len(ours), len(theirs))
    while start < shortest and blank(ours[start]) and blank(theirs[start]): start += 1
    while end < shortest - start and blank(ours[-1 - end]) and blank(theirs[-1 - end]): end += 1
    new, old = theirs[start:len(theirs) - end], ours[start:len(ours) - end]
    added, ahead_of_them = [line for line in new if not blank(line)], [line for line in old if not blank(line)]
    if not added or not ahead_of_them or any(HEADING.match(line) for line in added + ahead_of_them): return None
    if any(map(blank, new + old)) and not (entry_lines(new) and entry_lines(old)): return None
    above = next((line for line in reversed(before + ours[:start]) if not blank(line)), b"")
    if not HEADING.match(above) and not (ITEM.match(above) and ITEM.match(added[0]) and ITEM.match(ahead_of_them[0])):
        return None
    stripped = [line.strip() for line in added]
    if len(set(stripped)) != len(stripped) or set(stripped) & held: return None
    return ours[:start] + new + old + ours[len(ours) - end:]


def keep_both(base, ours, theirs):
    """The file, as bytes, with each of its conflicts settled by both_added, or None when it has none or
    both_added refuses any: theirs is the commit being applied, and ours what is ahead of it."""
    with tempfile.TemporaryDirectory() as directory:
        paths = [Path(directory) / name for name in ("ours", "base", "theirs")]
        for path, content in zip(paths, (ours, base, theirs)): path.write_bytes(content)
        merged = subprocess.run(["git", "merge-file", "-p", "--diff3", f"--marker-size={MARKER_SIZE}", *map(str, paths)],
                                capture_output=True, stdin=subprocess.DEVNULL, env=environment(), timeout=GIT_TIMEOUT)
    # Its status is how many conflicts it left, and above 127 an error.
    if not 0 < merged.returncode <= 127: return None
    open_, middle, split, close = (mark * MARKER_SIZE for mark in (b"<", b"|", b"=", b">"))
    held = {line.strip() for line in ours.splitlines()}
    kept, block = [], None
    for line in merged.stdout.splitlines(keepends=True):
        if line.startswith(open_): block = current = [[], [], []]; side = 0
        elif block is None: kept.append(line)
        elif line.startswith(middle): side = 1
        elif line.startswith(split): side = 2
        elif line.startswith(close):
            settled = both_added(kept, current[0], current[1], current[2], held)
            if settled is None: return None
            kept += settled
            block = None
        else: current[side].append(line)
    return b"".join(kept)


named = names_path


def no_verdict_runs(config):
    """How many runs in a row may give no verdict before the batch comes back: main's queue.noVerdictRuns, or
    NO_VERDICT_RUNS."""
    return config.get("queue", {}).get("noVerdictRuns", NO_VERDICT_RUNS)


def ungated_lanes(config):
    """The lanes an ungated landing runs instead of the queue's: its preflight lanes (preflighted), the short checks a
    hand push ran."""
    return preflighted(config)


def ahead(front, no_gate, why, *, alone=False):
    """The entry fields qk land's options set, or a refusal: --no-gate needs a written reason, --why, which the
    landing records everywhere it says it skipped the gate; --front takes one too, but needs none."""
    if alone and (front or no_gate):
        raise ValueError("--alone takes its normal turn with a gate, so use it without --front or --no-gate")
    if no_gate and not (why and why.strip()):
        raise ValueError("--no-gate needs a written reason: `qk land --no-gate --why TEXT`, which the entry, the log, "
                         "the landed commit's trailer and `qk queue status` record")
    if why and not (front or no_gate): raise ValueError("--why is the reason for --front or --no-gate")
    flags = {name: True for name, wanted in (("front", front), ("noGate", no_gate), ("alone", alone)) if wanted}
    # On one line, as a trailer needs.
    if flags and why and why.strip(): flags["aheadWhy"] = " ".join(why.split())
    return flags


def docs_lanes(config, changed):
    """The lanes a batch that changes only the paths changed runs in place of the gate: its preflight lanes, then main's
    queue.unread.lanes, and the lanes queue.unread.paths names for them (unread_named), when no code lane reads any of
    them (config.unread), else None. Both sides of a rename arrive in changed, so moving a source or fixture into
    documentation still runs the code gate."""
    lanes = unread_lanes(config)
    if not changed or lanes is None or not all(unread(config, path) for path in changed): return None
    lanes += [name for name in unread_named(config, changed) if name not in lanes]
    return [name for name in preflighted(config) if name not in lanes] + lanes


def named_said(named):
    """The lanes queue.unread.paths named for a docs-only batch (unread_named), as a line says them, with why."""
    return "; ".join(f"{lane} for {', '.join(f'{path} ({why})' for path, why in paths.items())}"
                     for lane, paths in named.items())


def docs_first(entries, config, changed_by, blocked=(), gating=()):
    """The entries, oldest first, that land on the docs lanes ahead of the rest: each one
    queued, put first by no option of qk land, whose own commits change only docs paths (docs_lanes), no path that an
    older entry staying in line changes, nor one of blocked, the paths of a batch gating now. While gating, the
    result must carry over every path the docs entry changes. None of the entries it waits for (its waitsFor, from
    a run of its docs lanes that failed ahead of them) can still be in entries or in gating, the identifiers of the
    active batch. An entry left in line holds
    back every later entry that changes one of its paths, so that two entries that change a path in common keep their
    order, and integration and conflict detection stay what they were."""
    held, taken = set(blocked), []
    present = {entry["id"] for entry in entries} | set(gating)
    for entry in entries:
        paths = changed_by(entry)
        if entry["state"] == QUEUED and not any(entry.get(option) for option in OPTIONS) \
                and not present & set(entry.get("waitsFor", ())) and not paths & held \
                and docs_lanes(config, sorted(paths)) \
                and (not gating or all(carried_over(path, config, blocked) for path in paths)):
            taken.append(entry)
        else: held |= paths
    return taken


def screenless_first(entries, config, changed_by, blocked=(), gating=()):
    """The entry, among entries, a gate waiting for an unlocked screen lets go ahead of it (vocaro/queuekeeper#383), or
    None: the oldest one queued, put first by no option of qk land, whose own commits change no path of blocked, the
    batch gating now, nor of an older entry that stays in line, and whose lanes (lanes_of) are not docs-only and none
    needs an unlocked screen, so that a Mac that can run it now does. None of the entries it waits for (waitsFor) can
    still be in entries or gating. Changelog overlaps alone do not hold an entry back: replay still validates
    their merge with keep_both and refuses conflicts it cannot settle. Other shared paths keep their order."""
    held = set(blocked)
    present = {entry["id"] for entry in entries} | set(gating)
    for entry in entries:
        paths = changed_by(entry)
        if entry["state"] == QUEUED and not any(entry.get(option) for option in OPTIONS) and paths \
                and not present & set(entry.get("waitsFor", ())) \
                and not any(Path(path).name.lower() != CHANGELOG for path in paths & held) \
                and not docs_lanes(config, sorted(paths)):
            try: lanes = lanes_of(config, sorted(paths))
            except ValueError: lanes = ()
            if lanes and not any(unlocked_screen(config.get("lanes", {}), lane) for lane in lanes
                                 if lane in config.get("lanes", {})):
                return entry
        held |= paths
    return None


def without_docs(batch, config, changed_by):
    """batch, a round's batch, less its docs-only entries, which land on the docs lanes in rounds of their own: up to
    the first code entry that changes a path one of them does, which waits for them, so that no two entries that
    change a path in common change order."""
    kept, left = [], set()
    for entry in batch:
        paths = changed_by(entry)
        if docs_lanes(config, sorted(paths)): left |= paths
        elif paths & left: break
        else: kept.append(entry)
    return kept


def quick_lanes(config, code=False):
    """The lanes a batch runs unadmitted first (Worker.quick): its preflight lanes, the docs check and the quick checks
    queue.quick lists (vocaro/queuekeeper#255). For a batch that changes code, less the lanes main names as its gate
    (`queue.lanes`, or gate), which always take admission (vocaro/queuekeeper#169)."""
    lanes = {*preflighted(config), DOCS, *quick(config)}
    return lanes - set(config.get("queue", {}).get("lanes") or [budgets.GATE]) if code else lanes


def offerable(config, lanes):
    """Why one of lanes runs only on this Mac, as its configuration says (config.stays), so that a bisect's newer half
    cannot gate on another Mac beside the older half (Beside); None when every one can go there."""
    for lane in lanes:
        if lane == DOCS and DOCS not in config.get("lanes", {}): continue
        why = stays(config.get("lanes", {}), lane) if lane in config.get("lanes", {}) else "it is no configured lane"
        if why: return f"{lane} runs only on this Mac: {why}"
    return None


def carried_over(path, config, batch_files):
    """Whether main changing path leaves a passed batch's result standing: a path no code lane reads, by main's
    queue.unread (config.unread), and one the batch does not touch. It is the same reading that lets a batch of such
    paths skip the gate. A path whose queue.unread.paths entry names lanes is read by those lanes, so it cannot
    carry over by this rule (vocaro/queuekeeper#27). Docs scheduling uses this check before landing beside a
    running gate (vocaro/queuekeeper#338)."""
    return path not in batch_files and unread(config, path) and not unread_named(config, [path])


def partial_gate(config, changed):
    """What a landing's record says of a gate that main's lane inputs narrowed for the paths
    changed, or None for a whole one: {"lanes": the gate lanes its paths select, "skipped": the others, "members":
    {lane group: {"ran": its lanes they select, "skipped": the others}}}. It is what the paths call for: a bisect's
    half or a stacked gate may have run more (vocaro/queuekeeper#289)."""
    named, ran = gate_lanes(config), affected_lanes(config, changed)
    members = {name: {"ran": chosen, "skipped": [member for member in config["lanes"][name]["parallel"]
                                                 if member not in chosen]}
               for name, chosen in group_members(config, ran, changed).items()}
    skipped = [name for name in named if name not in ran]
    if not skipped and not members: return None
    return {"lanes": ran, "skipped": skipped, **({"members": members} if members else {})}


def partial_said(partial):
    """A landing's partial gate (partial_gate) as a line says it."""
    parts = [(f"of the gate lanes, {spoken(partial['lanes'])} ran and {spoken(partial['skipped'])} did not"
              if partial["lanes"] else "no gate lane ran")] if partial.get("skipped") else []
    parts += [f"of {name}'s lanes, {', '.join(found['ran'])} ran and {', '.join(found['skipped'])} did not"
              for name, found in partial.get("members", {}).items()]
    tests = [f"the {lane} lane ran {found['selected']} of {found['total']} test classes" for lane, found
             in partial.get("tests", {}).items()]
    if partial.get("skipped") or partial.get("members"):
        return "; ".join(parts + tests) + ": no path it changes is among the inputs of what did not run" \
            + ("" if not tests else ", and the other classes entered no function it changes")
    return "; ".join(tests) + ": the other classes entered no function it changes, import no module it changes at its " \
        "top level and read no file it changes, by the lane's function map"


def carried_by_rules(path, config, batch_files, ran, members=None):
    """Whether main changing path leaves standing the pass of a batch whose own paths select the gate lanes ran
    (lanes_of): path, which queue.unread does not take (carried_over decides those) and the batch does not touch, is
    covered by main's gate lanes' inputs, and selects none of ran. Only those lanes read path, and the batch changed nothing
    they read, so main's own gate of path still holds with the batch on top, and the batch's of its lanes with path
    beneath. A provision lane, which sets up every gate, counts as reading every path. ran None, as for a docs-only or
    ungated landing, carries nothing over this way."""
    if ran is None or path in batch_files or PROVISION in ran or configured(config, PROVISION) or unread(config, path):
        return False
    selected = affected_by(config, path)
    if selected is None: return False
    # A lane group the batch's paths chose only some lanes of, members (group_members), read path only by those.
    return all(name in (members or {}) and not any(
        member not in member_inputs(config, name) or any(matches(path, pattern)
                                                         for pattern in member_inputs(config, name)[member])
        for member in members[name]) for name in selected & set(ran))


def carry_checks(config, moved, base, docs_check=IMPLICIT_DOCS):
    """The commands a carry-over over moved must pass on the rebased tree: `qk docs check`, docs_check, when a
    document moved, then each of queue.carryOverChecks whose paths include a moved file, or that has none. {base} in
    a command is the commit the result passed on, so a check that compares with origin/main, which the
    batch now sits on, can read what main's new commits added."""
    commands = [list(docs_check)] if any(path.endswith(".md") for path in moved) else []
    for check in config.get("queue", {}).get("carryOverChecks", []):
        if "paths" not in check or any(named(path, key) for path in moved for key in check["paths"]):
            commands.append([word.replace("{base}", base) for word in check["command"]])
    return commands


def rerun_command(command):
    """The command, without its test, that reruns one test of a lane whose command is qk unittest
    (historical issue 231): the lane's command through `unittest`, its selection and shard options, one
    process at a time and verbose. None for a lane that is not qk unittest, as a project's own lane, or one with an
    option the rerun cannot carry, which then bisects as before (rerun_unread says why); a group's qk unittest lane is
    unittest_member's."""
    return rerun_reading(command)[0]


def rerun_unread(command):
    """Why rerun_command gives None for a command that is qk unittest, as an option it does not know; None for a
    command it reads, or one that is no qk unittest."""
    return rerun_reading(command)[1]


def rerun_reading(command):
    """(rerun_command, rerun_unread) of command."""
    # The bare qk of a lane (config.launched), a path to qk and the command launched makes of it, with its --project,
    # all read so.
    at = queuekeeper_at(command, "unittest")
    if at is None: return None, None
    kept, words, index = command[:at + 1], command[at + 1:], 0
    while index < len(words):
        word = words[index]
        name, equals, _ = word.partition("=")
        if name in RERUN_OPTIONS:
            keeps, valued = RERUN_OPTIONS[name]
            if equals and not valued: return None, f"it gives {name}, which takes no value, a value"
            taken = words[index:index + (2 if valued and not equals else 1)]
            if valued and not equals and len(taken) < 2: return None, f"its {name} has no value"
            if keeps: kept += taken
            index += len(taken)
        elif word.startswith("-"):
            return None, f"it has {name}, an option of qk unittest that a rerun of one test does not know"
        else:
            index += 1  # a name the lane selects: the rerun names its own test
    return kept + ["-j", "1", "-v"], None


def suite_of(command):
    """(start directory, patterns or None) of a lane whose command is qk unittest, by the options rerun_command keeps,
    or None for any other lane."""
    words = rerun_command(command)
    if words is None: return None
    words = words[words.index("unittest") + 1:]
    start, patterns, index = ".", [], 0
    while index < len(words):
        name, equals, value = words[index].partition("=")
        if not equals and RERUN_OPTIONS.get(name, (False, False))[1] and index + 1 < len(words):
            index += 1
            value = words[index]
        if name in ("-s", "--start-directory"): start = value
        elif name in ("-p", "--pattern"): patterns.append(value)
        index += 1
    return start, patterns or None


def unittest_arguments(command):
    """What qk unittest's own parser reads of a lane's command, or None for one that rerun_command does not read."""
    if rerun_command(command) is None: return None
    try: return parallel.unittest_parser().parse_args(command[queuekeeper_at(command, "unittest") + 1:])
    except SystemExit: return None


def suite_key(arguments):
    """What makes two runs of qk unittest (unittest_arguments) discover the same tests and run them on the same Python."""
    top = arguments.top_level_directory
    return (os.path.normpath(arguments.start_directory), tuple(arguments.pattern or ()), top and os.path.normpath(top),
            arguments.python)


def unittest_member(lanes, lane):
    """The lane whose command would be qk unittest for lane: lane itself, or the one such lane of the group lane
    names, as the toolkit's own gate has (#289). None for a group with none or several, or a lane that is no lane."""
    settings = lanes.get(lane)
    if not isinstance(settings, dict): return None
    if "parallel" not in settings: return lane
    found = [name for name in settings["parallel"] if isinstance(lanes.get(name), dict) and suite_of(lanes[name].get("command"))]
    return found[0] if len(found) == 1 else None


def unittest_lanes(config):
    """{lane: (start, patterns)} of config's queue lanes (lanes_of) whose command is qk unittest, or that are a group
    holding one such lane."""
    lanes, found = config.get("lanes", {}), {}
    for lane in lanes_of(config):
        member = unittest_member(lanes, lane)
        suite = suite_of(lanes[member].get("command")) if member else None
        if suite: found[lane] = suite
    return found


def suite_tree(root, commit, start, patterns, into):
    """Write the files throughout commit's start directory that qk unittest's checks before a run read
    (parallel.refusals), its Python files and those patterns match, into into. False when commit has no such
    directory."""
    relative = os.path.normpath(start)
    listed = git(root, "ls-tree", "-r", "-z", commit if relative == "." else f"{commit}:{relative}")
    if listed.returncode: return False
    names = {}
    for record in listed.stdout.split("\0"):
        meta, _, name = record.partition("\t")
        fields = meta.split()
        # A file, not a directory, a submodule or a symbolic link, which qk unittest's checks would follow.
        if not name or len(fields) != 3 or fields[0] not in ("100644", "100755"): continue
        if name.endswith(".py") or any(fnmatch.fnmatchcase(Path(name).name, pattern) for pattern in patterns or ["test*.py"]):
            names[name] = fields[2]
    into.mkdir(parents=True, exist_ok=True)
    if not names: return True
    done = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"], capture_output=True, env=environment(),
                          input="".join(f"{sha}\n" for sha in names.values()).encode(), timeout=GIT_TIMEOUT)
    if done.returncode: raise RuntimeError(f"git cat-file could not read {commit[:12]}:{relative}")
    blobs, offset = {}, 0
    while offset < len(done.stdout):
        end = done.stdout.index(b"\n", offset)
        sha, _, size = done.stdout[offset:end].decode().split()
        blobs[sha] = done.stdout[end + 1:end + 1 + int(size)]
        offset = end + 2 + int(size)
    for name, sha in names.items():
        target = into / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[sha])
    # A component lane may start below its shared host bootstrap.
    for depth, parent in enumerate(Path(relative).parents, 1):
        bootstrap = git(root, "show", f"{commit}:{parent / parallel.ISOLATION}")
        if bootstrap.returncode == 0:
            target = into.parents[depth - 1] / parallel.ISOLATION
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(bootstrap.stdout)
            break
    return True


def prerun(root, commit, config):
    """The lines qk unittest would refuse each of config's qk unittest lanes with on commit's tree before running
    anything (parallel.refusals), once each, each suite's directory named under root, as a gate in a checkout of
    root's repository would print them: a gate they refuse runs nothing, in seconds, and gives no failed test to blame
    (historical issue 290)."""
    lines = []
    for start, patterns in unittest_lanes(config).values():
        if Path(start).is_absolute(): continue
        with tempfile.TemporaryDirectory(prefix="eng-prerun-") as folder:
            copy = Path(folder).resolve()
            if not suite_tree(root, commit, start, patterns, copy / start): continue
            for line in parallel.refusals(copy / start, patterns):
                line = line.replace(str(copy), str(root))
                if line not in lines: lines.append(line)
    return lines


def refused_alone(root, tip, config):
    """The lines of prerun that tip's tree gives and origin/main's does not: what the entry itself brings, which a
    gate of any batch holding it would refuse; every one of them while origin has no main (#10)."""
    lines = prerun(root, tip, config)
    if not lines: return []
    before = prerun(root, MAIN, config) if main_commit(root) else []
    return [line for line in lines if line not in before]


def checked_before_running(root, tip, config):
    """Refuse tip, queuing nothing, when qk unittest would refuse a gate holding it before running anything: a
    module that does not import host_isolation, or does not parse. These checks take seconds, where the gate they
    refuse costs a round, and a bisect blind, since it names no failed test."""
    own = refused_alone(root, tip, config)
    if own:
        raise Refused(f"{tip[:12]} is not queued: qk unittest would refuse every gate holding it before running "
                      "anything:\n  " + "\n  ".join(own) + "\nFix that and land it again")


def claims_before_queued(root, base, tip):
    """Refuse tip, queuing nothing, when a message of its commits after base, or of every commit to tip when base is
    None as for a landing that creates main (#10), denies a closing claim, as "This does not fix #43." does: GitHub
    closes the issue when the commit reaches main (landing_proofs.negated, historical issue 286)."""
    found = landing_proofs.negated_claims(lambda *words: git(root, *words), f"{base}..{tip}" if base else tip)
    if found is None: raise Refused(f"{tip[:12]} is not queued: its commit messages could not be read")
    if not found: return
    issue = found[0][3]
    raise Refused(f"{tip[:12]} is not queued: GitHub closes an issue a commit message names after a closing keyword, "
                  "even in a negated phrase:\n  "
                  + "\n  ".join(f"{commit[:12]} line {number} closes {named}: {line.strip()}"
                                for commit, number, line, named in found)
                  + f'\nFor an issue that stays open, write "Refs {issue}" or "leaves {issue} open"; to close it, write '
                    f'"Closes {issue}." on its own line. Reword the commit and land it again')


# How many of a ref's commits must be old copies of origin/main's before qk land refuses it as built on main's
# rewritten history, and how many of the commits among the old history that are on origin/main in no form its refusal
# names (vocaro/queuekeeper#287). A rewrite that renames more than a couple of commits leaves every branch cut before it
# carrying that many, where a single copy can be a cherry-pick made within the second its original was.
REWRITTEN_COPIES, REWRITTEN_LISTED = 3, 10


def old_copies(root, tip):
    """(the ref's commits origin/main lacks, oldest first, as (commit, subject), and the set of those that are old
    copies of commits origin/main has): a copy is a commit whose author date, committer date and whole message a commit
    of origin/main's since the fork also has, under another ID. A rewrite of history, as git filter-repo's, keeps all
    three; a replay, as a rebase, a cherry-pick or the queue's own landing of a stale branch makes, gives the commit a new
    committer date, so a branch carrying commits it already landed is not taken for one. Merges are left out."""
    def read(span):
        found = git(root, "log", "--no-merges", "--reverse", "--topo-order",
                    "--format=%H%x1f%at%x1f%ct%x1f%B%x1e", span)
        if found.returncode != 0: return []
        return [record.strip("\n").split("\x1f", 3) for record in found.stdout.split("\x1e") if record.strip()]
    mine = read(f"{MAIN}..{tip}")
    if not mine: return [], set()
    theirs = {(at, ct, message.rstrip()) for _, at, ct, message in read(f"{tip}..{MAIN}")}
    return ([(commit, message.split("\n", 1)[0]) for commit, _, _, message in mine],
            {commit for commit, at, ct, message in mine if (at, ct, message.rstrip()) in theirs})


def rewritten_before_queued(root, tip, reference):
    """Refuse tip, queuing nothing, when it is built on origin/main's history as it was before a rewrite, as git
    filter-repo makes (vocaro/queuekeeper#287): at least REWRITTEN_COPIES of its commits that origin/main lacks by ID
    are old copies of commits origin/main has (old_copies). Replayed, they mostly come
    out empty, but one whose change the rewrite removed does not, and would put back on main what the rewrite took out,
    with nobody told. The branch's own work is what follows the newest copy, which the suggested rebase moves alone onto
    origin/main; a commit among the old history that origin/main has in no form is named, since the rewrite changed or
    dropped it, or it is the branch's own."""
    commits, copies = old_copies(root, tip)
    if len(copies) < REWRITTEN_COPIES: return
    last = max(index for index, (commit, _) in enumerate(commits) if commit in copies)
    newest = commits[last][0]
    among = [(commit, subject) for commit, subject in commits[:last] if commit not in copies]
    own = len(commits) - last - 1
    named = [] if reference == "HEAD" else [reference]
    command = ["git", "rebase", "--onto", "origin/main", newest, *named]
    words = (f"{tip[:12]} is not queued: it is built on origin/main's history as it was before a rewrite. {len(copies)} "
             f"of its {len(commits)} commits that origin/main lacks are old copies of commits origin/main has under new "
             "IDs, with the same dates and messages; replaying them would put back anything the rewrite removed. "
             + (f"Its own work is the {own} commit{'s' if own != 1 else ''} after {newest[:12]}, the newest copy: move "
                "them alone onto origin/main with `" + shlex.join(command) + "` and land it again"
                if own else f"It holds nothing after {newest[:12]}, the newest copy, so it has nothing of its own to "
                            "land; `" + shlex.join(command) + "` leaves it at origin/main"))
    if among:
        words += (f". {len(among)} commit{'s' if len(among) != 1 else ''} among the old history "
                  f"{'are' if len(among) != 1 else 'is'} on origin/main in no form, which that rebase leaves out: the "
                  "rewrite changed or removed them, or they are the branch's own, to cherry-pick onto the result:\n  "
                  + "\n  ".join(f"{commit[:12]} {subject}" for commit, subject in among[:REWRITTEN_LISTED])
                  + (f"\n  and {len(among) - REWRITTEN_LISTED} more" if len(among) > REWRITTEN_LISTED else ""))
    raise Refused(words, recovery=recovery.advice("rewritten-main", "session", True, "rebase", words, [command]))


def preflight_run(queue, root, commit, name):
    """(exit status, the lines it printed, the command) of the preflight lane name on commit, in a scratch worktree
    outside every checkout, as the worker picks it (Worker.gate): the lane commit's queuekeeper.json configures, run as
    its command, here and with no admission. The command finds the project's main checkout in PROJECT_CHECKOUT_VARIABLE, as a lane qk run runs does. A status of None says
    why it was not run: a lane that is no one command, or a run that reached its limit, its timeout up to
    PREFLIGHT_LIMIT."""
    isolation.requirements(isolation_data(root, commit), [name], isolation.operator(root),
                           protected=isolation_data(root, MAIN))
    with scratch(queue, commit, name) as path:
        env = environment()
        env[PROJECT_CHECKOUT_VARIABLE] = project_checkout(root)
        if not copies.explicit():
            # A project's launcher finds the toolkit beside its own checkout, which a scratch worktree has not: this
            # one runs it. The toolkit's own entry runs the toolkit it brings, as its queue's gate does.
            ours = git(TOOLKIT_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
            if ours != text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"):
                env[TOOLKIT_VARIABLE] = str(TOOLKIT_ROOT)
        try: settings = load(path)
        except (OSError, ValueError): settings = {}
        lane = settings.get("lanes", {}).get(name)
        command = lane.get("command") if isinstance(lane, dict) else None
        if not (isinstance(command, list) and command) or (isinstance(lane, dict) and any(
                lane.get(key) for key in (*NOT_PREFLIGHT, *plugins.LANE_KEYS))):
            return None, [f"the project's {name} lane is not one command that qk land can run here"], None
        limit = min(lane.get("timeout", PREFLIGHT_LIMIT), PREFLIGHT_LIMIT) if isinstance(lane, dict) else PREFLIGHT_LIMIT
        log = path.parent / f"{name}.log"
        names = siblings_in(settings)
        if sibling_revisions(names):
            made = pins.make(root, names)
            env.update(pins.exported(made))
            env[pins.VARIABLE] = pins.encoded(made)
        # A lane's bare qk runs the toolkit the environment names, else this one (config.launched).
        command = launched(command, path, env.get(TOOLKIT_VARIABLE))
        try: status_ = processes.run(command, cwd=path, log_path=log, timeout=limit, env=env)
        except processes.TimedOut as error: return None, [f"{shlex.join(command)} reached its limit: {error}"], command
        except processes.NotStarted as error: return None, [f"{shlex.join(command)} could not start: {error}"], command
        printed = [line for line in log.read_text(errors="replace").splitlines() if line.strip()]
        return status_, printed, command


def preflight_before_queued(root, queue, tip, config):
    """Refuse tip, queuing nothing, when a preflight lane that config, origin/main's, has the queue run before the gate
    (preflighted) finds something, exit 1, in tip's commits replayed onto origin/main, quoting its findings. The lanes
    run in order, and the first finding refuses. A preflight lane takes seconds, where a slip it finds costs a queue
    round, about 40 minutes on ExampleLibrary on 2026-11-07. It is a hint, as check is: the worker
    still runs the lanes on the batch. A lane that cannot be run, or that fails otherwise, queues the entry for the
    round to judge, and so does a failure origin/main gives too, which is not the entry's to fix."""
    names = preflighted(config)
    if not names: return
    base = text(root, "rev-parse", MAIN)
    try: replayed = tip if git(root, "merge-base", "--is-ancestor", MAIN, tip).returncode == 0 \
        else linear(queue, root, tip)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"queue: could not replay it onto origin/main, so the round runs its preflight lanes: {error}",
              file=sys.stderr)
        return
    if replayed is None:
        print(f"queue: could not check its {spoken(names).removeprefix('the ')}, as its commits do not apply onto "
              "origin/main alone; the round runs them", file=sys.stderr)
        return
    if replayed != tip:
        check_landing(root, config, isolation_data(root, replayed),
                      lambda: git_paths(root, "diff", "--name-only", "--no-renames", base, replayed))
    for name in names: preflight_lane_before_queued(root, queue, tip, replayed, base, name)


def preflight_lane_before_queued(root, queue, tip, replayed, base, name):
    """preflight_before_queued for the one preflight lane name, on replayed, tip's commits replayed onto base."""
    began = now()
    try:
        status_, printed, command = preflight_run(queue, root, replayed, name)
        main_status = preflight_run(queue, root, base, name)[0] if status_ == 1 else None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"queue: could not check its {name}, so the round runs the {name} lane: {error}", file=sys.stderr)
        return
    ran = shlex.join(command) if command else f"the {name} lane"
    if status_ is None and preflight_removed(root, base, tip, name):
        raise Refused(f"{tip[:12]} is not queued: it removes the {name} lane, which origin/main's queue.preflight lists, "
                      f"and the round would run {name} as main's list has it and fail with no such lane.\n"
                      + preflight_staged(root, base, tip, name))
    if status_ is None:
        print(f"queue: could not check its {name}, so the round runs the {name} lane: {printed[0]}"
              + preflight_note(root, base, tip, name), file=sys.stderr)
    elif status_ == 0:
        print(f"queue: {name} checked in {now() - began:.1f}s: {ran} passes on it replayed onto origin/main at "
              f"{base[:12]}", file=sys.stderr)
    elif status_ != 1:
        print(f"queue: {ran} exited {status_} on it, which is no finding, so the round runs the {name} lane: "
              + (printed[-1] if printed else "it printed nothing") + preflight_note(root, base, tip, name),
              file=sys.stderr)
    elif main_status == 1:
        print(f"queue: {ran} fails on origin/main at {base[:12]} too, so its findings are not this entry's alone; the "
              f"round runs the {name} lane", file=sys.stderr)
    else:
        raise Refused(f"{tip[:12]} is not queued: {ran} fails on it replayed onto origin/main at {base[:12]}:\n  "
                      + "\n  ".join(printed[-PREFLIGHT_SHOWN:]) + "\n"
                      + (preflight_staged(root, base, tip, name) or "Fix that and land it again"))


def preflight_removed(root, base, tip, name):
    """Whether tip's queuekeeper.json defines no lane name although origin/main's, base, does and lists it in its
    queue.preflight: only main's list counts (MAIN_ONLY), so the round runs name on the entry and finds no such lane
    (vocaro/queuekeeper#473). False when either cannot be read."""
    try: main, own = config_at(root, base), config_at(root, tip)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError): return False
    return name in main.get("lanes", {}) and name not in own.get("lanes", {})


def preflight_note(root, base, tip, name):
    """". " and preflight_staged's advice when the round runs a preflight lane the entry drops or changes that qk land
    could not judge, else "": the round still runs it as main has it (vocaro/queuekeeper#475)."""
    advice = preflight_staged(root, base, tip, name)
    return f". {advice}" if advice else ""


def preflight_staged(root, base, tip, name):
    """The end of a refusal by the preflight lane name, which origin/main, base, lists in queue.preflight, when tip's own
    queuekeeper.json leaves name out of its queue.preflight or changes the lane: only main's list counts (MAIN_ONLY),
    so the lane ran on the entry although the entry stops relying on it, and the entry cannot both drop the lane and
    what it reads. That lands in two steps (vocaro/queuekeeper#186). None otherwise, or when either cannot be read."""
    try: main, own = config_at(root, base), config_at(root, tip)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError): return None
    lane = own.get("lanes", {}).get(name)
    if name not in preflight(own): change = f"leaves {name} out of its queue.preflight"
    elif lane != main.get("lanes", {}).get(name): change = f"changes the {name} lane"
    else: return None
    return (f"origin/main's queue.preflight lists {name}, and only main's list counts, so {name} ran as main has it "
            f"although this entry's queuekeeper.json {change}. Land the change to queue.preflight and the {name} lane "
            f"on its own first, and what {name} reads in a second landing once that is on main")


def main_copies(config, changed):
    """A sentence naming the paths of changed under a folder inside the project that config's plugins load from, or
    "". A lane run in a linked worktree of the project's main checkout, as the queue's checkout is, loads such a folder
    from the main checkout (config.plugins_of), so a round judges a change to it by main's copy, not the batch's,
    and an entry that changes the folder and starts relying on the change fails there although it is right. That
    lands in two steps (vocaro/queuekeeper#186). A folder beside the project is pinned instead (pins), and not named."""
    found = []
    for entry in config.get("plugins", []):
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path or os.path.isabs(path): continue
        folder = os.path.normpath(path)
        if folder == os.pardir or folder.startswith(os.pardir + os.sep): continue
        under = sorted(changed) if folder == os.curdir else sorted(
            name for name in changed if name == folder or name.startswith(folder + "/"))
        if under: found.append((folder, entry["module"], under))
    if not found: return ""
    more = sum(len(under) for _, _, under in found) - REJECTION_SHOWN
    paths = [name for _, _, under in found for name in under][:REJECTION_SHOWN]
    folders = " and ".join(f"{folder}, which {module} loads from" for folder, module, _ in found)
    return (f"This entry changes {', '.join(paths)}{f' and {more} more' if more > 0 else ''} in {folders}: the "
            "round's lanes load the project's plugins from its main checkout, not from the batch, so main's copy "
            "judged this entry. If the failure comes from that copy, land the change to the folder on its own first, "
            "and what relies on it once that is on main")


def hooks_elsewhere(checkout):
    """What a refusal by the pre-push hook adds when core.hooksPath names a folder outside checkout, the queue's, such
    as the main checkout's .githooks: the hook that ran is that folder's copy, not the batch's, and on 2026-11-16
    ExampleProject's old hook refused a batch that had moved what it read (vocaro/queuekeeper#186). "" otherwise."""
    named = git(checkout, "config", "--get", "core.hooksPath").stdout.strip()
    if not named or not os.path.isabs(os.path.expanduser(named)): return ""
    folder = Path(named).expanduser().resolve()
    if folder.is_relative_to(Path(checkout).resolve()): return ""
    return (f". The hook ran from {folder}, which core.hooksPath names outside the queue's checkout, so it was that "
            "folder's copy and not the batch's: a change to the hook, or to what it reads, that the old copy refuses "
            "lands in two steps, keeping what the old copy needs for one landing and dropping it in a second")


def unittest_passed(log):
    """Whether a lane's log ends its qk unittest run with the verdict OK, every test it ran having passed: a lane that
    still failed did so after its tests, as qk run judged their count or another step of the lane failed."""
    summaries = UNITTEST_SUMMARY.findall(log)
    return bool(summaries) and summaries[-1].strip() == "OK"


def short_counts(log):
    """The distinct lines by which a lane's log says that it, or a lane within it, ran too few tests (COUNT_REFUSED),
    each without its prefix. What the processes of a qk unittest run printed is left out, as a test may print one."""
    kept, start = [], 0
    for summary in UNITTEST_SUMMARY.finditer(log):
        header = SHARD_HEADER.search(log, start, summary.start())
        kept.append(log[start:header.start() if header else summary.start()])
        start = summary.end()
    return list(dict.fromkeys(line.strip() for part in [*kept, log[start:]] for line in COUNT_REFUSED.findall(part)))


def failed_tests(log):
    """(the test ids in a qk unittest log, None), or (None, why it names none that can be rerun)."""
    failures, why = unittest_failures(log)
    return (list(failures), None) if failures is not None else (None, why)


# The line qk run prints when it leaves a failed run unmeasured because this Mac slept through it (cli.slept_through).
SLEPT_THROUGH = re.compile(r"^queuekeeper: unmeasured: .+ slept for \d+ s while \S+ ran, "
                           r"and a test's time limit runs on through a sleep", re.M)


def summary_failures(log):
    """The names of the tests that the last summary in the gate log names as failed, or None. Return None when the
    summary names none or leaves out some of the tests it counts."""
    try: text = Path(log).read_text(errors="replace")
    except (OSError, TypeError): return None
    found = lane_report.run_summary(text, Path(log).name)
    if not found or not found["names"] or found["more"] or found["failed"] != len(found["names"]): return None
    return {name for name, _ in found["names"]}


def slept_repeat(log, known):
    """The tests by which the gate in log failed, when this Mac's sleep was the only thing that left it unmeasured and
    each of them is in known, the tests that a measured gate of the bisect failed by. Otherwise None.
    A sleep voids a failed run because a time limit runs on while nothing runs (cli.slept_failure, #198). A test that
    fails the same way the bisect's measured gate failed is no timeout of the sleep's making
    (vocaro/queuekeeper#531)."""
    if not known: return None
    try: text = Path(log).read_text(errors="replace")
    except (OSError, TypeError): return None
    if not SLEPT_THROUGH.search(text): return None
    names = summary_failures(log)
    return names if names and names <= known else None


def unittest_failures(log):
    """Map each failed test id to its failure blocks, or give the reason the log names none that can be rerun.
    Use the last qk unittest summary and the output of each process it reports failed. A process that did
    not measure its tests or load its module prevents reruns. Tests left unrun by --fail-fast are not failures."""
    summaries = list(UNITTEST_SUMMARY.finditer(log))
    if not summaries: return None, "its log has no qk unittest summary"
    summary = summaries[-1]
    verdict = summary[1].split(f"; {parallel.STOPPED}", 1)[0]
    if "UNMEASURED: " in verdict: return None, "qk unittest also left tests unmeasured"
    if parallel.CHECKOUT_FAILURE in verdict: return None, "qk unittest's checkout check failed"
    if not verdict.startswith("FAILED: "): return None, f"qk unittest's verdict is {verdict}"
    shards = FAILED_SHARD.findall(verdict[len("FAILED: "):])
    if not shards: return None, f"qk unittest's verdict names no process: {verdict}"
    headers = list(SHARD_HEADER.finditer(log, 0, summary.start()))
    outputs = {}
    for number, header in enumerate(headers):
        end = headers[number + 1].start() if number + 1 < len(headers) else summary.start()
        outputs.setdefault(header.group(1), log[header.end():end])
    failures = {}
    for name, detail in shards:
        if detail.startswith("ran "): return None, f"{name} {detail}"
        output = outputs.get(name, "")
        matches = list(FAILED_TEST.finditer(output))
        if not matches: return None, f"the output of {name} names no failed test"
        for index, match in enumerate(matches):
            method, where = match.groups()
            # unittest names the test's id in parentheses since Python 3.11, and its class before.
            identity = where if where.endswith(f".{method}") else f"{where}.{method}"
            if identity.startswith("unittest."): return None, f"{name} did not load"
            end = matches[index + 1].start() if index + 1 < len(matches) else len(output)
            separator = lane_report.UNITTEST_END.search(output, match.end(), end)
            failures.setdefault(identity, []).append(output[match.end():separator.start() if separator else end])
    return failures, None


def cut_short(log):
    """Whether an qk unittest lane's log ends with a run that --fail-fast stopped, once a failed test failed again
    alone, before the rest of its suite ran (parallel.STOPPED): its failed tests passing alone then cannot land a
    batch, as nothing ran the tests it left (Worker.rerun)."""
    summaries = UNITTEST_SUMMARY.findall(log)
    return bool(summaries) and f"; {parallel.STOPPED}" in summaries[-1]


def junit_failures(path):
    """The names, classname.name, of the test cases a JUnit XML file says failed or erred, in its order; or (None, why
    it names none to rerun), as failed_tests gives (vocaro/queuekeeper#109)."""
    try: root = ElementTree.parse(path).getroot()
    except FileNotFoundError: return None, f"the lane wrote no {Path(path).name} in its results folder"
    except (OSError, ElementTree.ParseError) as error: return None, f"{path} cannot be read: {error}"
    found = []
    for case in root.iter("testcase"):
        if case.find("failure") is None and case.find("error") is None: continue
        name, owner = case.get("name"), case.get("classname")
        if not name: return None, f"{path} has a failed test case with no name"
        found.append(f"{owner}.{name}" if owner else name)
    if not found: return None, f"{path} names no failed test"
    return list(dict.fromkeys(found)), None


def declared_failures(lanes, lane, failed):
    """(the lane, of lane itself or of the group it names, whose failedTests say how to rerun its failed tests, those
    settings), when that lane is the only one of failed, the lanes of a group that did not pass; or None. A lane of the
    toolkit's qk unittest reruns by rerun_command instead (vocaro/queuekeeper#109). A lane whose plugin names its failed
    tests (plugins.Reruns), as a qk unity test lane's, is one too, with its failedTests, or none, giving its paths."""
    settings = lanes.get(lane)
    if not isinstance(settings, dict): return None
    if "parallel" in settings:
        if len(failed) != 1 or failed[0] not in settings["parallel"]: return None
        lane, settings = failed[0], lanes.get(failed[0])
        if not isinstance(settings, dict): return None
    declared = settings.get("failedTests") if isinstance(settings.get("failedTests"), dict) else {}
    if "results" in declared: return lane, declared
    reruns = plugins.lane_reruns(settings)
    return (lane, {**declared, "plugin": reruns}) if reruns is not None else None


def module_files(base, parts):
    """The files that importing parts, a dotted name's parts, from base loads: each package's __init__.py on the way,
    and the module; none when base holds no such module."""
    found, place = [], Path(base)
    for number, part in enumerate(parts):
        place = place / part
        if (place / "__init__.py").is_file(): found.append(place / "__init__.py")
        elif number == len(parts) - 1 and place.with_suffix(".py").is_file(): found.append(place.with_suffix(".py"))
        else: return []
    return found


def module_of_test(top, test):
    """(the file under top, the suite's top-level directory, that is the module of test, a test id, the rest of the
    id: its class and method), or None when no file under top is its module."""
    parts = test.split(".")
    for count in range(len(parts), 0, -1):
        found = module_files(Path(top), parts[:count])
        if found: return found[-1], parts[count:]
    return None


def definition(source, names):
    """The text of the definition in source, a test module's text, of names, a test's class and then its method, each
    in the body of the one before, as its syntax tree, so that a comment or a moved line is no change: False when
    source does not define it, as for a test a base class gives or one made at run time, and None when source does not
    parse."""
    try: tree = ast.parse(source)
    except (SyntaxError, ValueError): return None
    node, body = None, tree.body
    for name in names:
        node = next((node for node in body if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name == name), None)
        if node is None: return False
        body = node.body
    return ast.dump(node) if node is not None else False


def defines(source, names):
    """Whether source, a test module's text, defines names, a test's class and then its method (definition). None
    when source does not parse."""
    found = definition(source, names)
    return found if found is None or found is False else True


def added_test(checkout, top, test, base):
    """(the file of test's module, relative to checkout, the test's class and method) when the batch checked out
    there adds test, a test id, that origin/main at base lacks (vocaro/queuekeeper#129): the module defines it in
    checkout, and at base it is missing or does not. None when base has it, or when either cannot be told, as for a
    test a base class gives, so that such a test is judged as before."""
    found = module_of_test(top, test)
    if found is None or not found[1]: return None
    path, names = found
    checkout = Path(checkout).resolve()
    try:
        relative = path.resolve().relative_to(checkout).as_posix()
        if defines(path.read_text(errors="replace"), names) is not True: return None
    except (OSError, ValueError): return None
    if git(checkout, "cat-file", "-e", f"{base}^{{commit}}").returncode: return None
    try: shown = git(checkout, "show", f"{base}:{relative}")
    except (UnicodeDecodeError, subprocess.SubprocessError): return None
    if shown.returncode: return relative, names
    return (relative, names) if defines(shown.stdout, names) is False else None


def imported_files(checkout, top, test):
    """The repository's files that the module of test, a test id, is and imports, each relative to checkout: the
    module's own import statements, at any depth of it, each with the packages' __init__.py on the way, not what those
    files import in turn (owner's decision of 2026-11-07, historical issue 231: "the toolkit files it imports"). An
    absolute import is looked for under top, the suite's top-level directory, then src/python, src and checkout, where
    a test finds the project's code; one found under none, as the standard library's, is not the project's. None when
    no file under top is the test's module."""
    checkout, top = Path(checkout).resolve(), Path(top).resolve()
    roots = [top, checkout / "src/python", checkout / "src", checkout]
    module = module_files

    def absolute(dotted):
        parts = dotted.split(".")
        return next((found for found in (module(root, parts) for root in roots) if found), [])

    found = module_of_test(top, test)
    if found is None: return None
    start = found[0]
    files = [start]
    try: tree = ast.parse(start.read_text(errors="replace"), str(start))
    except (OSError, SyntaxError, ValueError): tree = ast.Module(body=[], type_ignores=[])
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names: files += absolute(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = start.parent
            for _ in range(node.level - 1): base = base.parent
            named = node.module.split(".") if node.module else []
            files += module(base, named) if named else [base / "__init__.py"] if (base / "__init__.py").is_file() else []
            for alias in node.names: files += module(base, [*named, alias.name])
        elif isinstance(node, ast.ImportFrom):
            files += absolute(node.module)
            for alias in node.names: files += absolute(f"{node.module}.{alias.name}")
    found = {path.resolve() for path in files}
    return sorted(path.relative_to(checkout).as_posix() for path in found if path.is_relative_to(checkout))


def placed_file(path, files):
    """The one of files, repository paths, that path, a file as a failed test's summary names it, is: a bare name as
    Swift Testing gives, a path within the repository, or an absolute path in a checkout of it on whichever Mac ran
    the test. None when no file or more than one could be it, so that a file is never guessed
    (vocaro/queuekeeper#83)."""
    path = path.removeprefix("./")
    found = {file for file in files if file == path or path.endswith(f"/{file}") or file.endswith(f"/{path}")}
    return next(iter(found)) if len(found) == 1 else None


def named_in(path, output):
    """Whether output, a failing test's, names path, a repository path: whole, not inside a longer path or word,
    and with a directory or a plugin, so that a bare word such as a top-level file's name is not taken for it."""
    if "/" not in path and "." not in path: return False
    return re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w/-]|\.\w)", output) is not None


NO_GH_LOGIN = ("gh has no login here (in an SSH session or with a locked login keychain it cannot read its token) "
               "and git's credential helper gave no github.com token, so a flaky test the queue finds goes unfiled: "
               "run `gh auth login` in a Terminal on this Mac, unlock its keychain (`security unlock-keychain`), or set GH_TOKEN")


def gh_login(checkout, run=subprocess.run, environ=None):
    """(how gh gets its login, the token to pass it or None): ("environment", None) when GH_TOKEN or GITHUB_TOKEN is
    set; ("gh", None) when `gh auth status` succeeds; ("git credential", token) when it does not and `git credential
    fill` gives github.com a password, which is then GH_TOKEN for gh's own environment only, never logged or
    written (vocaro/queuekeeper#544); (None, None) when no source gives one. run is subprocess.run's signature, for
    tests' fakes."""
    environ = os.environ if environ is None else environ
    if environ.get("GH_TOKEN") or environ.get("GITHUB_TOKEN"): return "environment", None
    # Neither a terminal prompt nor a credential manager's window or browser may open for the lookup.
    env = {**environ, **GH_ENV, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        if run(["gh", "auth", "status"], cwd=checkout, capture_output=True, text=True, timeout=GH_TIMEOUT,
               stdin=subprocess.DEVNULL, env=env).returncode == 0: return "gh", None
    except (OSError, subprocess.TimeoutExpired): return None, None
    try:
        filled = run(["git", "credential", "fill"], cwd=checkout, capture_output=True, text=True, timeout=GH_TIMEOUT,
                     input="protocol=https\nhost=github.com\n\n", env=env)
    except (OSError, subprocess.TimeoutExpired): return None, None
    if filled.returncode: return None, None
    for line in filled.stdout.splitlines():
        if line.startswith("password=") and line[len("password="):].strip(): return "git credential", line[len("password="):].strip()
    return None, None


def gh_runner(checkout, login=None):
    """gh in checkout, whose origin names the project's repository, never prompting, bounded by GH_TIMEOUT. When gh
    has no login of its own but git's credential helper has a github.com token, gh gets it as GH_TOKEN in its own
    environment (gh_login); login(checkout) is that lookup, read once, and tests give their own."""
    looked = []
    def gh(*arguments):
        if not looked: looked.append((login or gh_login)(checkout)[1])
        extra = {"GH_TOKEN": looked[0]} if looked[0] else {}
        try:
            return subprocess.run(["gh", *arguments], cwd=checkout, capture_output=True, text=True, timeout=GH_TIMEOUT,
                                  stdin=subprocess.DEVNULL, env={**os.environ, **GH_ENV, **extra})
        except FileNotFoundError: return subprocess.CompletedProcess(["gh"], 127, "", "gh is not installed")
        except subprocess.TimeoutExpired: return subprocess.CompletedProcess(["gh"], 124, "", f"gh took over {GH_TIMEOUT}s")
    return gh


def login_warning(checkout, login=None):
    """What `qk land` says first when no source gives gh a login (NO_GH_LOGIN), or None when one does or gh is not
    installed at all, which the tracker's own error reports."""
    if not shutil.which("gh"): return None
    return None if (login or gh_login)(checkout)[0] else NO_GH_LOGIN


def flake_words(flake):
    """One line for a flake: in the worker's log, the landed tip's trailer and the tracker."""
    failed = f"; failed rerun {flake['failedRerun']}" if flake.get("failedRerun") else ""
    there = "" if flake.get("onMain") else " there"
    differed = interpreters.differed(flake)
    versions = f"; {differed}, so it may depend on the version" if differed else ""
    return (f"{flake['test']} failed the gate at {flake['commit'][:12]} and {alone_words(flake)}{there}; "
            f"gate log {flake['gateLog']}; reruns {', '.join(flake['rerunLogs'])}{failed}{versions}")


def alone_words(flake):
    """How a flake's reruns alone went: all passed, or it passed and then failed (failedRerun, the log of that run), or
    it did both on origin/main, without any entry (onMain)."""
    if flake.get("onMain"): return "both failed and passed alone on origin/main"
    return (f"passed alone {len(flake['rerunLogs'])} times"
            + (" before failing alone" if flake.get("failedRerun") else ""))


def flake_failure(log, test):
    """The lines of the first `FAIL:` or `ERROR:` block that log, a failed qk unittest gate's, gives for test, a test
    id: its heading, traceback and assertion, up to the line that ends it, so that a hardening issue quotes the failure
    and not only logs the queue later prunes (vocaro/queuekeeper#128). It is cut as a send-back's excerpt is
    (failed_lane_excerpt), FAILURE_LINE_LIMIT a line and FAILURE_EXCERPT_LIMIT in all; when it is longer, its heading
    stays and the lines nearest its end, where the assertion is. Empty when the log names no such block."""
    for match in FAILED_TEST.finditer(log):
        method, where = match.groups()
        if (where if where.endswith(f".{method}") else f"{where}.{method}") != test: continue
        end = lane_report.UNITTEST_END.search(log, match.end())
        lines = log[match.start():end.start() if end else len(log)].rstrip().splitlines()
        lines = [line if len(line) <= FAILURE_LINE_LIMIT else line[:FAILURE_LINE_LIMIT - 3] + "..." for line in lines]
        if sum(len(line) + 1 for line in lines) <= FAILURE_EXCERPT_LIMIT: return lines
        kept, remaining = [], FAILURE_EXCERPT_LIMIT - len(lines[0]) - 1 - len("[... 99999 lines left out ...]") - 1
        for line in reversed(lines[1:]):
            if len(line) + 1 > remaining: break
            kept.insert(0, line)
            remaining -= len(line) + 1
        return [lines[0], f"[... {len(lines) - 1 - len(kept)} lines left out ...]", *kept]
    return []


# What a flaky test's output may hold that its issue must not: the sign-in part of a URL, and tokens by the shapes that
# GitHub, Slack, AWS and `Authorization` headers give them.
SECRET = re.compile(r"(?<=://)[^/\s@]+(?=@)|\bgh[pousr]_\w{20,}|\bgithub_pat_\w{20,}|\bxox[a-z]-[\w-]{10,}"
                    r"|\bAKIA[0-9A-Z]{16}\b|(?i:(?<=bearer )|(?<=basic ))[\w.~+/=-]{16,}")


def for_tracker(words):
    """words as an issue, which may be public, may show them: a home folder as ~, and no secret SECRET knows."""
    return SECRET.sub("[removed]", re.sub(r"/Users/(?!Shared\b)[\w.-]*\w", "~", words))


def hardening(checkout, flake, gh=None):
    """(the issue's URL, None) once the project's tracker has the flake: a comment on the first open issue a search
    made just before finds naming the test's name, or a new hardening issue; (None, why) when gh could not, which
    stops nothing (owner's decision of 2026-11-07, historical issue 231, and the rule that every flaky test gets a
    hardening issue). Its body quotes the test's failure from the gate's log (flake_failure), beside the logs' paths.
    gh(*arguments) runs gh for the project, gh_runner's by default; tests give their own."""
    gh = gh or gh_runner(checkout)
    name = flake["test"].rsplit(".", 1)[-1]
    try: quoted = flake_failure(Path(flake["gateLog"]).read_text(errors="replace"), flake["test"])
    except OSError: quoted = []
    if quoted:
        fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", "\n".join(quoted))), default=0))
        failure = "The gate's log gave this failure:\n\n" + "\n".join([fence, *quoted, fence]) + "\n\n"
    else: failure = "The gate's log could not be read for its failure, or named no `FAIL:` or `ERROR:` block for it.\n\n"
    body = (f"The merge queue's gate failed `{flake['test']}` at {flake['commit'][:12]}, and it then "
            + (alone_words(flake) if flake.get("onMain") else
               f"passed alone {len(flake['rerunLogs'])} of {len(flake['rerunLogs']) + bool(flake.get('failedRerun'))} "
               "times on that commit")
            + (f". But {differed}, so these runs alone do not show that it is flaky: it may depend on the Python "
               "version. " if (differed := interpreters.differed(flake)) else ", so it is flaky. ")
            + f"{flake['outcome']}\n\n{failure}- Gate log: `{flake['gateLog']}`\n"
            + "".join(f"- Rerun: `{path}`\n" for path in flake["rerunLogs"])
            + (f"- Failed rerun: `{flake['failedRerun']}`\n" if flake.get("failedRerun") else "")
            + f"- Mac: {flake.get('mac') or 'this Mac'}\n\n"
            "Recorded by the merge queue.\n")
    body = for_tracker(body)
    listed = gh("issue", "list", "--state", "open", "--search", f"\"{name}\" in:title,body,comments", "--json",
                "number,url,title", "--limit", "10")
    if listed.returncode:
        hint = f" ({NO_GH_LOGIN})" if re.search(r"auth|login|token|credential|401", listed.stderr, re.I) else ""
        return None, "gh issue list failed: " + (listed.stderr.strip().splitlines() or ["no message"])[0] + hint
    try: found = json.loads(listed.stdout or "[]")
    except ValueError as error: return None, f"gh issue list printed no issue list ({error})"
    if found and isinstance(found[0], dict) and found[0].get("url"):
        said = gh("issue", "comment", str(found[0]["number"]), "--body", body)
        if said.returncode:
            return None, f"gh issue comment on {found[0]['url']} failed: " + (said.stderr.strip().splitlines() or ["no message"])[0]
        return found[0]["url"], None
    title = f"Harden the flaky test {name} ({flake['test'].rsplit('.', 1)[0]})"
    made = gh("issue", "create", "--title", title, "--body", body)
    if made.returncode: return None, "gh issue create failed: " + (made.stderr.strip().splitlines() or ["no message"])[0]
    return (made.stdout.strip().splitlines() or [None])[-1], None


def busy_of(host):
    """(the CPU busy share in percent, the busy limit it is judged by, the Mac read) of host, another Mac, by
    remote.busy_there, or with host None of this Mac, as admission reads it; None when it cannot be read."""
    if host:
        try: busy, limit = remote.busy_there(host)
        except remote.Unavailable: return None
        return None if busy is None else (busy, limit, host)
    try: limit = resources.busy_limit()
    except ValueError: return None
    busy = resources.cpu_busy(resources.slot_directory(), wait=True)[0]
    return None if busy is None else (busy, limit, "this Mac")


class Admission:
    """When a gate lane's run was admitted, so that the gate's budget judges the lane's own work and not its wait for
    admission (vocaro/queuekeeper#112): the time its wait record (lane_wait) was written saying the run was admitted, on
    this Mac or, as relayed, on another Mac, by this Mac's clock. The record is read every ADMISSION_POLL seconds
    until it says so; the time is the record's own, so the poll does not make it later. None until a reading sees it,
    as for a lane that ended within a poll of its admission. A measurement only: nothing a reading raises may end the
    gate."""
    def __init__(self, checkout, lane, began):
        self.path, self.began, self.at = lane_wait.path_of(checkout, lane), began, None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.every, name="gate admission", daemon=True)

    def look(self):
        # The first admission is the lane's: a nested run that waits and is admitted again rewrites the record later.
        if self.at is not None: return
        try: record = lane_wait.current(self.path, self.began)
        except Exception: return  # noqa: BLE001
        written = (record or {}).get("written")
        if record and record.get("admitted") is True and budgets.number(written): self.at = max(float(written), self.began)

    def every(self):
        while self.at is None and not self.stopped.is_set():
            self.look()
            self.stopped.wait(ADMISSION_POLL)

    def start(self):
        self.thread.start()
        return self

    def finish(self):
        """The time the lane was admitted, an epoch time, or None when no reading saw it."""
        self.stopped.set()
        if self.thread.ident is not None: self.thread.join(timeout=GH_TIMEOUT)
        return self.at


class BusySampler:
    """The CPU busy share of the Mac a gate lane runs on, read every BUSY_SAMPLE seconds while it runs once admitted,
    and once at its end when no reading was taken. With an Admission, no reading is taken
    before the lane's admission, so that a loaded run is one whose own work met a busy Mac and not one that waited
    while the Mac was busy (vocaro/queuekeeper#112). The Mac is the one the lane runs on now (host). A reading that
    fails is left out."""
    def __init__(self, checkout, lane, began, admission=None):
        self.checkout, self.lane, self.began, self.admission = checkout, lane, began, admission
        self.readings = []
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.every, name="gate busy share", daemon=True)

    def record(self):
        """The lane's wait record (lane_wait) as it stands now, or None."""
        try: return lane_wait.current(lane_wait.path_of(self.checkout, self.lane), self.began)
        except Exception: return None  # noqa: BLE001

    def host(self, record):
        """Another Mac the lane runs on now, or None for this Mac: the Mac its wait record names, which is the second
        Mac from the moment the lane is sent there (lane_wait.sent, relayed), or, when the record names none, as once
        the run has ended and removed it, another Mac its dispatch's record names (remote.dispatched). That record is
        filed only when the dispatch ends, so while the lane ran there it named no Mac, and every reading was this
        Mac's (vocaro/queuekeeper#132)."""
        mac = record.get("mac") if record else None
        if mac: return lane_wait.host_of(mac)
        return remote.dispatched(self.checkout, self.lane, self.began)

    def read(self, admitted=True):
        """One reading, unless admitted asks for the lane's admission first and no reading of it has seen it."""
        if admitted and self.admission is not None and self.admission.at is None: return
        # A measurement only: nothing a reading raises may end the gate or the round.
        try: found = busy_of(self.host(self.record()))
        except Exception: found = None  # noqa: BLE001
        if found: self.readings.append(found)

    def every(self):
        while not self.stopped.wait(BUSY_SAMPLE): self.read()

    def start(self):
        self.thread.start()
        return self

    def finish(self):
        """What the gate's record keeps of the readings: cpuBusy, their mean, cpuBusyHighest, busyLimit and busyOn of
        the last, and busyReadings; nothing when none was taken."""
        self.stopped.set()
        self.thread.join(timeout=GH_TIMEOUT)
        if not self.readings: self.read(admitted=False)
        if not self.readings: return {}
        shares = [reading[0] for reading in self.readings]
        return {"cpuBusy": round(sum(shares) / len(shares), 1), "cpuBusyHighest": max(shares),
                "busyLimit": self.readings[-1][1], "busyOn": self.readings[-1][2], "busyReadings": len(shares)}


def load_of(host):
    """(the one-minute load, the CPU busy share in percent, the busy limit it is judged by) of host, another Mac, or
    with host None of this Mac, each None when it cannot be read. Another Mac that cannot be reached raises
    remote.Unavailable: its load is never this Mac's."""
    if host:
        answered, busy = remote.reading_there(host)
        load = answered.get("load")
        return (load if isinstance(load, (int, float)) else None), busy, float(answered["busyLimit"])
    found = busy_of(None)
    return (resources.one_minute_load(), *(found[:2] if found else (None, None)))


def load_words(lane, host, readings, waited=()):
    """What readings, load_of's or None where one failed, say of the load on the Mac lane ran on, for a rejection
    (historical issue 273), and plainly that it could not be read when none says. readings are those taken while the
    lane ran and waited those while it waited to start, which are said apart: the first count the lane's own work, a
    whole-host gate's nearly all of them, and only the second are of other work alone (vocaro/queuekeeper#12)."""
    where = lane_wait.farm_mac(host) if host else "this Mac"
    over = lane_report.readings_over
    def loads_of(of): return [reading[0] for reading in of if reading and reading[0] is not None]
    def shares_of(of):
        return [reading[1:] for reading in of if reading and reading[1] is not None and reading[2] is not None]
    figures, read = lane_report.load_figures(readings)
    said = f"While {lane} ran on {where}, {figures}"
    if read: said += ". Both count the lane's own work, so neither says what else that Mac was doing"
    before, held = loads_of(waited), shares_of(waited)
    if before or held:
        parts = ([f"the load was highest {max(before):g} over {over(len(before), waited)}"] if before else []) + (
            [f"the CPU was at most {max(share for share, _ in held):g}% busy, against that Mac's busy limit "
             f"of {held[-1][1]:g}%"] if held else [])
        said += f". While it waited to start, before any of its own work, {', and '.join(parts)}"
    return said


class LoadSampler(BusySampler):
    """The load of the Mac any lane runs on, read every BUSY_SAMPLE seconds while it runs, and once at the end of one
    that failed, so that a rejection can say it. Each reading names the Mac it read, this Mac
    until the lane's dispatch names another Mac, and whether the lane's wait record (lane_wait) said it was waiting
    to start then; finish keeps only the readings of the Mac the lane ran on, those of its wait apart from those of
    its run (vocaro/queuekeeper#12). The Mac is the one the lane runs or waits on now, by the record (host). A
    measurement only: it decides nothing, and nothing a reading raises reaches the gate."""

    def look(self, host, waiting=False):
        try: reading = load_of(host)
        except Exception: reading = None  # noqa: BLE001
        self.readings.append((host, reading, waiting))

    def read(self):
        # Whether the lane waits to start now, for admission, a screen or a Mac. Unknown is not waiting.
        record = self.record()
        try: host = self.host(record)
        except Exception: return  # noqa: BLE001
        self.look(host, bool(record and record.get("kind")))

    def finish(self, host):
        """load_words for the lane, which ran on host, another Mac, or with host None on this Mac."""
        self.stopped.set()
        self.thread.join(timeout=GH_TIMEOUT)
        self.look(host)
        return load_words(self.lane, host, *([reading for read_on, reading, waiting in self.readings
                                              if read_on == host and waiting is wanted] for wanted in (False, True)))


HERE_MAC = lane_wait.HERE


def apart(mac, hosts, waits):
    """How the second gate of a pair, a bisect's newer half or the entries stacked on a batch, is kept off mac, the
    Mac that admitted the first gate's final lane as its wait record names it (Worker.admitted_mac), so that the two
    run on different Macs: (qk run's placement options, the farm Mac qk run leaves out of its offer, the words that
    say where it goes), or None when mac is neither this Mac nor one of hosts, the farm's Macs that take work now.

    Every Mac but mac is a candidate, this Mac among them, and qk run chooses among those as it does for any lane
    (remote.Offer.attempt). No rule here names the Mac the worker runs on (the owner's direction, 2026-11-17,
    vocaro/queuekeeper#211); until then the first gate of a bisect's pair ran only on this Mac, the second never on
    it, and a stacked gate ran on this Mac whenever the farm had one other Mac and the batch gated there.

    waits lets an ordinary stacked gate or the newer half of a bisect wait for a Mac (vocaro/queuekeeper#274 and
    #293). When it must stay off this Mac, it uses --offload-wait. Speculative probes and stacks that must start
    immediately use --if-free or --offload-only instead."""
    if mac == HERE_MAC:
        if waits: return ("--offload-wait",), None, "on another Mac, waiting there for one to admit them"
        return ("--offload-only",), None, "on another Mac if it can start them now"
    excluded = next((host for host in hosts if mac == lane_wait.farm_mac(host)), None)
    if excluded is None: return None
    if waits: return (), excluded, f"on a Mac other than {mac}, which gates the batch below them"
    return ("--if-free",), excluded, f"on a Mac other than {mac} if one can start them now"


def apart_from_pair(first, second, hosts):
    """Place a speculative gate away from both halves when one gates here and one on the farm."""
    first_here, second_here = first["mac"] == HERE_MAC, second["mac"] == HERE_MAC
    if first_here == second_here: return None
    # The relay keeps the occupied destination even if its farm name changes during the gate.
    excluded = (second if first_here else first).get("destination")
    if excluded not in hosts or not any(host != excluded for host in hosts): return None
    return ("--offload-only",), excluded, "on another Mac that can start them now, away from both halves"


def stuck(gate, at=None):
    """What `qk queue status` and the worker log say of a gate held up by dead guard entries, or None: its wait,
    since waitingSince, names a dead or uncertain entry and has lasted STUCK_SECONDS (#315)."""
    since = gate.get("waitingSince")
    if not isinstance(since, (int, float)) or not gate.get("stranded") or (at or time.time()) - since < STUCK_SECONDS:
        return None
    return (f"stuck: the gate has waited {ago(since, at)} for admission held up by dead or uncertain guard entries that "
            f"admission has not recovered; `{qk_said('admissions recover')}` lists them")


def latest(*times):
    """The latest of times that are known, or None when none is."""
    return max((at for at in times if at is not None), default=None)


class GateWatch:
    """The record of a running gate lane in the round's account (Queue.note): where it runs and what it waits for,
    by the lane's wait record (lane_wait) and its dispatch's record (remote.dispatched), and when its run here last
    moved, which a run of `qk unittest` says in its own folder (run_progress.moved) and a lane's command in its lane's
    log (run_progress.logs_moved), and neither in the gate's log, read
    every WATCH_POLL seconds. It says only that: the record is no verdict, which the lane's exit and receipt alone give. Nothing it
    reads or fails to read may end the gate."""
    def __init__(self, worker, lane, began, log, *, environment=None, dispatch=None):
        self.queue, self.checkout, self.role = worker.queue, worker.checkout, worker.role
        self.lane, self.began, self.log = lane, began, log
        self.dispatch = dispatch
        # When the dispatch was first seen sent to a Mac.
        self.sent = None
        # Whether the worker log has said it is stuck (stuck).
        self.said_stuck, self.say = False, worker.say
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.every, name="gate watch", daemon=True)
        self.queue.note(lambda state: state.setdefault("gates", {}).__setitem__(self.role, {
            "lane": lane, "began": began, "entries": list(worker.gating), "head": worker.head(), "log": str(log),
            **({"environment": environment._asdict(), "environmentDispatch": dispatch} if environment else {}),
            "mac": None, "waiting": None, "asleep": remote.asleep()}))

    def look(self):
        from . import run_progress
        record = lane_wait.current(lane_wait.path_of(self.checkout, self.lane), self.began)
        waiting = lane_wait.words(record)
        # A lane still waiting for this Mac has no Mac yet: another Mac may still take it.
        where = record.get("mac") if record and not (waiting and record.get("mac") == HERE_MAC) else None
        try: host = remote.dispatched(self.checkout, self.lane, self.began)
        except Exception: host = None  # noqa: BLE001
        mac = lane_wait.farm_mac(host) if host else where
        since, stranded = record.get("since") if waiting else None, bool(waiting and record.get("stranded"))
        held_up = stuck({"waitingSince": since, "stranded": stranded})
        if held_up and not self.said_stuck:
            self.say(f"{self.lane}: {held_up}")
            self.queue.emit("gate.stuck", lane=self.lane, role=self.role, why=held_up, waitingSince=since)
        self.said_stuck = bool(held_up)
        # A receipt can identify a selected parent before the next farm survey sees the lease.
        selection = {}
        if self.dispatch:
            with contextlib.suppress(OSError, ValueError):
                receipt = json.loads(isolation_receipts.path_of(self.checkout, self.dispatch).read_text())
                if receipt.get("dispatch") == self.dispatch and offload_host.environment_label(receipt.get("parentId")) \
                        and receipt.get("stage") != "project-vm-limit":  # Sent nowhere yet: the project's own limit holds it.
                    if self.sent is None: self.sent = time.time()
                    selection.update(environmentParent=receipt["parentId"], environmentSince=self.sent)
                    if offload_host.environment_label(receipt.get("physicalHost")):
                        selection["environmentHost"] = receipt["physicalHost"]
        # waitingOn is the Mac the wait is for, by the record's own words, which qk queue doctor reads (#89).
        self.queue.gate_note(self.role, dispatch=self.dispatch, **selection, mac=mac, waiting=waiting, waitingKind=record.get("kind") if waiting else None,
                             waitingOn=record.get("mac") if waiting else None, waitingSince=since, stranded=stranded,
                             progress=lane_progress.current(lane_wait.path_of(self.checkout, self.lane), self.began),
                             timing=lane_timing.live(lane_wait.path_of(self.checkout, self.lane), self.began, self.lane),
                             moved=latest(run_progress.moved(self.checkout, self.began),
                                          run_progress.logs_moved(self.checkout, self.began)))

    def every(self):
        while not self.stopped.wait(WATCH_POLL):
            try: self.look()
            except Exception: pass  # noqa: BLE001

    def start(self):
        self.thread.start()
        return self

    def finish(self):
        """Stop watching, and take the gate's record out of the account: it is no longer running."""
        self.stopped.set()
        if self.thread.ident is not None: self.thread.join(timeout=GH_TIMEOUT)
        self.queue.note(lambda state: state.get("gates", {}).pop(self.role, None))


class Queue:
    def __init__(self, root):
        self.root = Path(root)
        common = Path(text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.main_checkout = common.parent
        self.directory = common / "queuekeeper-queue"
        self.entries = self.directory / "entries"
        self.logs = self.directory / "logs"
        self.hold_file = self.directory / "hold"
        self.closed_file = self.directory / "closed.json"
        self.round_file = self.directory / ROUND_FILE
        self.left_file = self.directory / LEFT_FILE
        self.passes_file = self.directory / PASSES_FILE
        self.round_lock = threading.Lock()  # between the threads of one worker, the only writer of round_file
        self.home = self.main_checkout.parent / QUEUES / self.main_checkout.name
        self.checkout = self.home / self.main_checkout.name
        # Where an earlier worker kept it, beside the main checkout, until it moves (Worker.place).
        self.old_checkout = self.main_checkout.parent / f"{self.main_checkout.name}-queue"
        try:
            self.entries.mkdir(parents=True, exist_ok=True)
            self.logs.mkdir(exist_ok=True)
        except OSError as error:
            # A session that cannot write the shared Git directory (a sandbox) still reads the queue; whatever then
            # needs the folder fails at its own write, naming what it could not make.
            if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS): raise

    @contextlib.contextmanager
    def locked(self):
        """Every read-then-write of the entries, between sessions and the worker."""
        with (self.directory / "state.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def emit(self, kind, **fields):
        """Write an event to the queue's journal (events), which explains the queue and never stops it. An event of a
        pull request's entry is posted on the pull request too (pull_request_status)."""
        event = events.emit(self.directory, kind, **fields)
        if kind in PULL_REQUEST_STATUSES or kind == "entries.testing": self.pull_request_status(kind, fields)
        return event

    def pull_request_status(self, kind, fields):
        """Post where a pull request's entry stands as its head's queuekeeper/gate status, as qk pr check does, so that
        the pull request shows it (vocaro/queuekeeper#394): pending while queued and gated, then success on landing,
        failure when it came back, and error when it was taken out. Never stops the queue."""
        from .pull_requests import post
        for identifier in fields.get("entries") or [fields.get("entry")]:
            entry = self.read(identifier) if identifier else None
            if not entry or not entry.get("pullRequest"): continue
            state, description = PULL_REQUEST_STATUSES.get(kind, ("pending", "the merge queue is testing it"))
            if kind == "entry.landed":
                description = f"landed on main as {str(entry.get('landedAs') or '')[:12]}"
            elif kind in ("entry.failed", "entry.conflict"):
                why = (entry.get("failure") or {}).get("message") or entry.get("why") or ""
                description = f"{description}: {why.split('. ')[0]}" if why else description
            elif kind == "entry.removed" and entry.get("removedWhy"):
                description = f"{description}: {entry['removedWhy']}"
            with contextlib.suppress(Exception):
                post(self.root, entry["tip"], "gate", state, description,
                     say=lambda words: print(f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True))

    def save(self, entry):
        path = self.entries / f"{entry['id']}.json"
        staged = path.with_suffix(f".{os.getpid()}.tmp")
        staged.write_text(json.dumps(entry, indent=2) + "\n")
        os.replace(staged, path)

    def read(self, identifier):
        try: return json.loads((self.entries / f"{identifier}.json").read_text())
        except (OSError, ValueError): return None

    def all(self):
        """Every entry, oldest first."""
        found = []
        for path in self.entries.glob("*.json"):
            with contextlib.suppress(OSError, ValueError): found.append(json.loads(path.read_text()))
        return sorted(found, key=lambda entry: (entry["submitted"], entry["id"]))

    def waiting(self):
        return [entry for entry in self.all() if entry["state"] in WAITING]

    def settle(self, entry, state, **fields):
        """A final state. The ref goes with a landed or removed range; a failed one keeps it until
        its author removes the entry, since its branch may be gone."""
        with self.locked():
            current = self.read(entry["id"]) or entry
            if current["state"] not in WAITING: return current
            self.settle_locked(current, state, **fields)
        self.announce_settled(current)
        return current

    def settle_locked(self, current, state, **fields):
        """Write a terminal entry while the caller holds the queue lock."""
        current.pop("publishing", None)  # a settled entry's push is answered
        current.pop("pushedBefore", None)  # and so is each it kept (Worker.reconcile)
        current.update(state=state, settled=time.time(), **fields)
        self.save(current)

    def announce_settled(self, entry):
        """Journal a terminal transition and drop the ref when nothing needs it after the lock is released."""
        state = entry["state"]
        self.emit(f"entry.{state}", entry=entry["id"], subject=entry.get("subject"),
                  **{key: entry.get(key) for key in EVENT_FIELDS})
        if state in (LANDED, REMOVED): git(self.root, "update-ref", "-d", f"refs/queuekeeper/queue/{entry['id']}")

    def record(self, entry, **fields):
        """Fields of a waiting entry's record, for the entry nobody has removed meanwhile."""
        with self.locked():
            current = self.read(entry["id"])
            if current and current["state"] in WAITING:
                current.update(fields)
                self.save(current)

    def note_landed(self, entries, **fields):
        """Fields of landed entries' records: what a full run on main found of them (Worker.full_run)."""
        with self.locked():
            for entry in entries:
                current = self.read(entry["id"])
                if current and current["state"] == LANDED:
                    current.update(fields)
                    self.save(current)

    def mark_publishing(self, entries, marker):
        """Record marker, the push about to go (Worker.push), on each of entries still waiting."""
        for entry in entries: self.record(entry, publishing=marker)

    def drop_field(self, entries, key):
        """Drop key from the records of entries still waiting."""
        with self.locked():
            for entry in entries:
                current = self.read(entry["id"])
                if current and current["state"] in WAITING and key in current:
                    current.pop(key)
                    self.save(current)

    def mark(self, entries, state):
        """Queued or testing, for the entries nobody has removed meanwhile. An entry that goes back to the
        queue leaves behind the batch whose pass it held, and so that pass."""
        moved = []
        with self.locked():
            for entry in entries:
                current = self.read(entry["id"])
                if current and current["state"] in WAITING:
                    if current["state"] != state: moved.append(current["id"])
                    current["state"] = state
                    current.pop("passed", None)
                    if state != TESTING: current.pop("stopsWhenRemoved", None)
                    self.save(current)
        if moved: self.emit("entries.testing" if state == TESTING else "entries.requeued", entries=moved)

    def round_state(self):
        """The worker's account of its round (ROUND_FILE), or None when there is none."""
        try: found = json.loads(self.round_file.read_text())
        except (OSError, ValueError): return None
        return found if isinstance(found, dict) else None

    def note(self, change):
        """Apply change to the round's account and write it, atomically. An account that cannot be written is
        left as it was: it explains the queue, and never stops it."""
        with self.round_lock:
            state = self.round_state() or {}
            change(state)
            state["updated"] = time.time()
            staged = self.round_file.with_suffix(f".{os.getpid()}.tmp")
            try:
                staged.write_text(json.dumps(state, indent=2) + "\n")
                os.replace(staged, self.round_file)
            except OSError: pass

    def round_passes(self):
        """The last round's account and the lanes that passed in it (PASSES_FILE), or None when it left none."""
        try: found = json.loads(self.passes_file.read_text())
        except (OSError, ValueError): return None
        return found if isinstance(found, dict) else None

    def keep_round_passes(self, record):
        """Leave record for the next round, whole or not at all. One that cannot be written is no pass to reuse."""
        staged = self.passes_file.with_suffix(f".{os.getpid()}.tmp")
        try:
            staged.write_text(json.dumps(record, indent=2) + "\n")
            os.replace(staged, self.passes_file)
        except OSError: pass

    def take_round_passes(self):
        """round_passes, removed as it is read, so that only the round after the one that left it can use it: a later
        round's lanes would find in the checkout what another batch's lanes built there."""
        found = self.round_passes()
        try: self.passes_file.unlink(missing_ok=True)
        except OSError: return None
        return found

    def left_record(self):
        """The record of the shared checkout follow last left behind origin/main (LEFT_FILE), as written, or None."""
        try: found = json.loads(self.left_file.read_text())
        except (OSError, ValueError): return None
        return found if isinstance(found, dict) else None

    def note_left(self, record):
        """Write the record of the shared checkout left behind, atomically, or with None remove it. A record that
        cannot be written is left as it was: it explains the checkout, and never stops the worker."""
        try:
            if record is None:
                self.left_file.unlink(missing_ok=True)
                return
            staged = self.left_file.with_suffix(f".{os.getpid()}.tmp")
            staged.write_text(json.dumps(record, indent=2) + "\n")
            os.replace(staged, self.left_file)
        except OSError: pass

    def left_behind(self):
        """The record of the shared checkout left behind (left_record) as it stands now: None once its HEAD holds
        origin/main, as after a fast-forward by hand; otherwise with how many commits behind it is and, when changes
        held it, which paths are changed or untracked, read again, in words, and what a person does (left_next)."""
        record = self.left_record()
        if record is None: return None
        checkout = record.get("checkout") or str(self.main_checkout)
        try:
            behind = int(text(checkout, "rev-list", "--count", f"HEAD..{MAIN}"))
            if behind == 0: return None
            record["behind"] = behind
            if record.get("cause") == "changes":
                changed = [line[3:] for line in changed_paths(checkout)]
                record.update(changed=len(changed), paths=changed[:SHOWN_PATHS])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError): pass
        record["words"], record["next"] = left_words(record), left_next(record)
        return record

    def gate_note(self, role, *, dispatch=None, **fields):
        """Set fields of the record of role's running gate, while it has one."""
        def change(state):
            gate = state.get("gates", {}).get(role)
            if gate is not None and gate.get("environmentDispatch") == dispatch: gate.update(fields)
        self.note(change)

    def held(self):
        try: return self.hold_file.read_text().strip()
        except OSError: return None

    def hold(self, why, cause=None):
        """Stop the queue for why. cause, a word a notification rule can tell the hold by, goes in its event when
        given."""
        self.hold_file.write_text(why + "\n")
        recovery.write_hold(self.hold_file, why)
        print(f"queue: held: {why}", flush=True)
        told = {"cause": cause} if cause else {}
        self.emit("queue.held", why=why, **told, **{"for": OWNER if why.startswith("for the owner") else SESSION})

    def closure(self):
        """The closure record on disk (close), whether or not its deadline has passed, with until, the time it lapses,
        always a number, or None when there is none. A record from before deadlines (vocaro/queuekeeper#286) lapses
        CLOSE_SECONDS after it was made, and one that cannot be read CLOSE_SECONDS after its file was written: it still
        closes the queue, since whoever wrote it meant no entry to arrive, but not forever."""
        try:
            written = self.closed_file.stat().st_mtime
            found = json.loads(self.closed_file.read_text())
        except FileNotFoundError: return None
        except (OSError, ValueError): found = None
        if not (isinstance(found, dict) and isinstance(found.get("why"), str) and isinstance(found.get("by"), str)):
            return {"schemaVersion": 1, "why": f"{self.closed_file} cannot be read", "by": "an unknown session",
                    "at": None, "until": written + CLOSE_SECONDS}
        until = found.get("until")
        if not isinstance(until, (int, float)) or isinstance(until, bool):
            at = found.get("at")
            until = (at if isinstance(at, (int, float)) and not isinstance(at, bool) else written) + CLOSE_SECONDS
        return {**found, "until": until}

    def closed(self, now=None):
        """Who closed the queue to new entries, when, why and until when (closure), or None while it is open, as it is
        once that closure's deadline has passed: a closure lapses by itself, so that one whose closer is gone cannot
        refuse every landing forever (vocaro/queuekeeper#286)."""
        found = self.closure()
        return found if found and found["until"] > (time.time() if now is None else now) else None

    def lapse(self):
        """Remove a closure whose deadline has passed and journal that the queue reopened by itself. closed reads such
        a closure as open whether or not this has run; this only tidies it and says so, once. Never under the entries'
        lock, which it takes."""
        if not self.closed_file.exists(): return None
        with self.locked():
            found = self.closure()
            if not found or found["until"] > time.time(): return None
            with contextlib.suppress(FileNotFoundError): self.closed_file.unlink()
        self.lapsed(found)
        return found

    def lapsed(self, closure):
        self.emit("queue.lapsed", by=closure.get("by"), why=closure.get("why"), until=closure["until"])

    def write_closure(self, closure):
        staged = self.closed_file.with_suffix(f".{os.getpid()}.tmp")
        staged.write_text(json.dumps(closure, indent=2) + "\n")
        os.replace(staged, self.closed_file)

    def close(self, why, by, seconds=CLOSE_SECONDS, worktree=None):
        """Close the queue to new entries for seconds (vocaro/queuekeeper#32, #286): add refuses each until then, or
        until reopen, while the worker finishes the entries the queue has, and holds stay as they are. Under the
        entries' lock, so that an entry is either saved before this returns, and `qk queue status --idle` counts it, or
        refused. worktree is the closer's, which `qk queue doctor` says is gone once it is. Returns the closure already
        there, which stays as it was, or None when this one was written."""
        with self.locked():
            already, ended = self.closed(), self.closure()
            if already: return already
            now = time.time()
            self.write_closure({"schemaVersion": 1, "why": why, "by": by, "at": round(now, 3),
                                "until": round(now + seconds, 3), **({"worktree": worktree} if worktree else {})})
        if ended: self.lapsed(ended)
        self.emit("queue.closed", why=why, by=by, until=round(now + seconds, 3))
        return None

    def extend(self, seconds=CLOSE_SECONDS):
        """Renew the closure: it lapses seconds from now, as a lease does when its holder renews it. Returns the
        renewed closure, or None when the queue is not closed, which a closure past its deadline no longer is."""
        with self.locked():
            found = self.closed()
            if not found: return None
            now = time.time()
            found = {**found, "until": round(now + seconds, 3), "renewed": round(now, 3)}
            self.write_closure(found)
        self.emit("queue.renewed", by=found.get("by"), why=found.get("why"), until=found["until"])
        return found

    def reopen(self):
        """Take new entries again, and return the closure that ended, or None when the queue was open. A closure past
        its deadline had already ended: it is journaled as having lapsed and returned with its until in the past."""
        with self.locked():
            was = self.closure()
            with contextlib.suppress(FileNotFoundError): self.closed_file.unlink()
        if was and was["until"] <= time.time(): self.lapsed(was)
        elif was: self.emit("queue.reopened", by=was.get("by"), why=was.get("why"))
        return was

    @contextlib.contextmanager
    def worker(self, kept=None):
        """The repository's one worker, or None while another process is it. kept is the lock as a descriptor the
        worker this process replaces left open for it (Worker.move_to), which is then this worker's: the lock was
        never free between the two. While the lock is held, lock is its file."""
        path, lock = self.directory / "worker.lock", None
        if kept is not None:
            try:
                os.set_inheritable(kept, False)
                if os.path.samestat(os.fstat(kept), os.stat(path)): lock = os.fdopen(kept, "w")
                else: os.close(kept)
            except OSError: lock = None  # no descriptor of this process: the lock is taken as by any worker
        # Host maintenance and new workers arbitrate under admission's coordination lock.
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "farm-queue-workers.lock").open("a+") as host_work, (lock or path.open("w")) as lock:
            with (directory / "coordination.lock").open("a+") as bridge:
                try:
                    fcntl.flock(bridge, fcntl.LOCK_EX)
                    if offload_host.maintenance_pending():
                        yield False
                        return
                    fcntl.flock(host_work, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                    return
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            self.lock = lock
            try: yield True
            finally: self.lock = None

    def working(self):
        """Whether a worker holds the lock. This only reads, so a queue folder this process cannot write (a sandboxed
        session's view of the shared Git directory) still answers: flock needs no write access, and a lock file that
        was never made means no worker ever ran."""
        try: lock = (self.directory / "worker.lock").open("r")
        except FileNotFoundError: return False
        with lock:
            try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError: return True
        return False

    def command(self, toolkit, *, if_waiting=False, pinned=False):
        """What runs this repository's worker on the toolkit at toolkit: `qk queue run` for the main checkout, from
        that toolkit's Python, as start starts one and as a worker starts itself again on a newer toolkit
        (Worker.move_to)."""
        script = WORKER_SCRIPT
        if pinned:
            # A configured checkout that disappeared must not fall through to another Python installation.
            script = ("import sys\nfrom pathlib import Path\n"
                      "package = Path(sys.argv[1]) / 'queuekeeper'\n"
                      "if not all((package / name).is_file() for name in ('__init__.py', 'cli.py')):\n"
                      "    sys.exit(f'queuekeeper: pinned toolkit is missing at {package.parents[2]}')\n"
                      + script)
        return [sys.executable, "-c", script, str(Path(toolkit) / "src/python"), str(self.main_checkout),
                *(["--if-waiting"] if if_waiting else [])]

    def launcher_label(self):
        """One login service per repository, shared by all its worktrees."""
        digest = hashlib.sha256(os.fsencode(self.directory.resolve())).hexdigest()[:24]
        return f"{LAUNCHER_BUNDLE}.{digest}"

    def launcher_command(self):
        """The signed launcher's default command (LAUNCHER_SCRIPT): the worker from this queue's own copy of the
        toolkit (toolkit_copy), as a fresh worker a session starts is (fresh_toolkit) and as every worker runs after
        its first round, and from the shared checkout, the toolkit's main checkout, only while that copy cannot start
        it. Each start chooses again, so a plist made before the queue's first round moves to the copy once it is
        there (vocaro/queuekeeper#179)."""
        common = text(TOOLKIT_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")
        own = common == text(self.main_checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
        copy, shared = self.toolkit_copy(common, own), Path(common).parent
        # An installed release's repository holds no files: its newest copy starts the worker (packaged).
        if packaged.is_store(shared): shared = copies.link(shared)
        return [sys.executable, "-c", LAUNCHER_SCRIPT, str(copy), str(shared),
                str(self.directory / "launcher-toolkit"), str(self.main_checkout), "--if-waiting"]

    def launcher_loads(self, agent=None):
        """What the signed launcher starts the worker from, by its installed plist or the agent given: a dict with
        toolkit, how ("pinned" by --toolkit-root, "copy" by the default, "shared" by the default falling back or by a
        plist made before the default, "unknown" by one not read) and why, the reason for "shared" or "unknown"; or
        None with no plist installed."""
        if agent is None:
            try: agent = plistlib.loads(self.launcher_file().read_bytes())
            except FileNotFoundError: return None
            except (OSError, ValueError) as error:
                return {"toolkit": None, "how": "unknown", "why": f"its plist could not be read: {error}"}
        command = (agent.get("ProgramArguments") or [])[1:]
        pinned = (agent.get("EnvironmentVariables") or {}).get(TOOLKIT_VARIABLE)
        if pinned: return {"toolkit": pinned, "how": "pinned", "why": None}
        if len(command) > 3 and command[1] == "-c" and command[2].startswith(LAUNCHER_FIRST_LINE):
            try:
                done = subprocess.run([*command, "--which"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                      cwd=agent.get("WorkingDirectory") or None, timeout=STARTS_LIMIT)
                said = [line.strip() for line in done.stderr.splitlines() if line.strip()]
                if done.returncode:
                    raise ValueError(f"it exited {done.returncode}: {said[-1] if said else 'no output'}")
                chosen = json.loads(done.stdout)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                return {"toolkit": None, "how": "unknown", "why": f"its choice could not be read: {error}"}
            return {"toolkit": chosen["toolkit"], "how": "shared" if chosen["why"] else "copy", "why": chosen["why"]}
        if len(command) > 3 and command[1] == "-c":
            return {"toolkit": str(Path(command[3]).parent.parent), "how": "shared",
                    "why": "its plist predates the default to the queue's copy of the toolkit; make it again with "
                           "`qk queue launcher-plist` to start from that copy"}
        return {"toolkit": None, "how": "unknown", "why": "its plist names no worker command Queuekeeper made"}

    def launcher_plist(self, app, *, toolkit_root=None):
        """Describe the signed service for this repository without installing it: by default, one that starts the
        worker from this queue's copy of the toolkit (launcher_command), or one pinned to toolkit_root."""
        if sys.platform != "darwin": raise ValueError("the signed queue launcher requires macOS")
        app = Path(app).expanduser().resolve()
        executable = app / "Contents" / "MacOS" / LAUNCHER_PROGRAM
        if not executable.is_file(): raise ValueError(f"the queue launcher is missing at {executable}")
        checked = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", LAUNCHER_REQUIREMENT, str(app)],
                                 capture_output=True, text=True, timeout=10)
        if checked.returncode: raise ValueError(f"the queue launcher needs an Apple signing identity: {checked.stderr.strip()}")
        variables = {key: os.environ[key] for key in ("PATH",) if key in os.environ}
        if toolkit_root is None:
            command = self.launcher_command()
        else:
            toolkit = Path(toolkit_root).expanduser().resolve()
            top = git(toolkit, "rev-parse", "--show-toplevel")
            if top.returncode or Path(top.stdout.strip()).resolve() != toolkit or not (toolkit / "bin/qk").is_file():
                raise ValueError(f"{toolkit} is not a Queuekeeper checkout root")
            if text(toolkit, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"):
                raise ValueError(f"{toolkit} has uncommitted changes. Select a clean Queuekeeper checkout.")
            head = text(toolkit, "rev-parse", "--verify", "HEAD")
            if why := starts(toolkit, head):
                raise ValueError(f"the Queuekeeper commit at {toolkit} could not start: {why}")
            variables[TOOLKIT_VARIABLE] = str(toolkit)
            command = self.command(toolkit, if_waiting=True, pinned=True)
        log = str(self.directory / "worker.log")
        return {
            "Label": self.launcher_label(),
            "AssociatedBundleIdentifiers": [LAUNCHER_BUNDLE],
            "ProgramArguments": [str(executable), *command],
            "WorkingDirectory": str(self.main_checkout),
            "EnvironmentVariables": variables,
            "RunAtLoad": True,
            "StartInterval": LAUNCHER_INTERVAL,
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }

    def launcher_file(self):
        return Path.home() / "Library" / "LaunchAgents" / f"{self.launcher_label()}.plist"

    def start_with_launcher(self, log):
        if sys.platform != "darwin" or not self.launcher_file().is_file(): return False
        label = self.launcher_label()
        try:
            done = subprocess.run([LAUNCHCTL, "kickstart", f"gui/{os.getuid()}/{label}"],
                                  capture_output=True, text=True, timeout=10)
            if done.returncode == 0: return True
            error = done.stderr.strip() or f"launchctl exited {done.returncode}"
        except (OSError, subprocess.TimeoutExpired) as failure:
            error = str(failure)
        print(f"queue: signed launcher {label} could not start ({error}); starting a session worker", file=log, flush=True)
        return False

    def toolkit_copy(self, common, own):
        """Where this queue's worker keeps its own copy of the toolkit (Worker.toolkit), for the toolkit whose Git
        directory is common; own says this is the toolkit's own queue."""
        # Beside the queue's checkout, which already has the toolkit's own name.
        if own: return self.home / f"{self.main_checkout.name}-toolkit"
        # Named as the toolkit's main checkout is, which a project's relative path names from its own checkout.
        kit = Path(common)
        return self.home / (kit.parent.name if kit.name == ".git" else Path(TOOLKIT_ROOT).resolve().name)

    def fresh_toolkit(self, log):
        """The toolkit a session starts this queue's worker from (start): the Queuekeeper the session loaded, unless
        that is a main checkout with uncommitted changes or off main, and the worker's own copy (Worker.toolkit) is a
        clean checkout of the same repository whose commit starts. The shared checkout is where Queuekeeper was
        developed, so a fresh worker imported a session's edits in progress, or could not import at all, before its
        first round moved it to the copy: every project's queue at once, on 2026-11-15 (vocaro/queuekeeper#179).
        The copy only ever moves to a landed commit, and the round moves the worker on from it as from any other
        toolkit. With no usable copy, as before a queue's first round, the loaded Queuekeeper is used and the log
        says why. An explicit QUEUEKEEPER_ROOT stands, as Worker.toolkit leaves it."""
        if copies.explicit(): return TOOLKIT_ROOT
        if git_state.shared_changes(TOOLKIT_ROOT): unlanded = "has uncommitted changes"
        elif git_state.off_main(TOOLKIT_ROOT): unlanded = "is not on main"
        else: return TOOLKIT_ROOT
        common = git(TOOLKIT_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common.returncode: return TOOLKIT_ROOT
        own = common.stdout.strip() == text(self.main_checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
        copy = self.toolkit_copy(common.stdout.strip(), own)
        theirs = git(copy, "rev-parse", "--path-format=absolute", "--git-common-dir") if (copy / ".git").exists() \
            else None
        head = git(copy, "rev-parse", "--verify", "-q", "HEAD") if theirs else None
        if not theirs or theirs.returncode or theirs.stdout.strip() != common.stdout.strip() or head.returncode:
            why = "has no copy of it yet"
        elif text(copy, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"):
            why = f"has a copy at {copy} with uncommitted changes"
        else:
            head = head.stdout.strip()
            failed = starts(copy, head)
            why = failed and f"has a copy at {copy} whose commit {head[:12]} does not start: {failed}"
        if why:
            print(f"queue: starting the worker from {TOOLKIT_ROOT}, which {unlanded}, since this queue {why}",
                  file=log, flush=True)
            return TOOLKIT_ROOT
        print(f"queue: starting the worker from its copy of the toolkit at {copy}, {head[:12]}, since "
              f"{TOOLKIT_ROOT} {unlanded}", file=log, flush=True)
        return copy

    def start(self):
        """Start a worker apart from this session, so that it outlives the session's turn and its
        task stop. One that finds another working exits at once. It starts from the toolkit fresh_toolkit selects."""
        from . import hosted_batches
        if self.held() or (not self.waiting() and not hosted_batches.active(self)) or self.working(): return
        with (self.directory / "worker.log").open("a") as log:
            if self.start_with_launcher(log): return
            started = subprocess.Popen(self.command(self.fresh_toolkit(log)), cwd=self.main_checkout,
                                       stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, env=environment(), start_new_session=True)
            # It is meant to outlive this process, which must not wait for it, but one that ends first
            # stays a zombie child until reaped: a long-lived caller, `qk land --wait` or a test run, sees it.
            threading.Thread(target=started.wait, daemon=True).start()


def repository(root, named):
    """The repository `qk land --repo` names: a path, or the name of a project beside this one's
    main checkout, as a session fixing a dependency names it. The queue reads a project's configuration from
    origin/main, so a checkout whose working tree lags behind the commit that added queuekeeper.json is a
    project too (#188); a checkout with it in neither is named as a checkout, not as a wrong name."""
    candidates = [Path(named).expanduser(), Queue(root).main_checkout.parent / named]
    checkouts = []
    for path in candidates:
        top = git(path, "rev-parse", "--path-format=absolute", "--show-toplevel")
        if top.returncode: continue
        if (path / "queuekeeper.json").is_file(): return path.resolve()
        # A directory inside a checkout is not that checkout, whose origin/main would be another project's.
        if Path(top.stdout.strip()).resolve() != path.resolve(): continue
        if has_config(path, MAIN): return path.resolve()
        checkouts.append(path.resolve())
    if checkouts:
        raise ValueError(f"--repo {named}: {checkouts[0]} is a Git checkout, but neither its working tree nor its "
                         "origin/main, as last fetched there, has a queuekeeper.json: fetch it if the project "
                         "has adopted Queuekeeper since, or give another checkout's path")
    raise ValueError(f"--repo {named} names no project: give a checkout's path, or the name of a project beside "
                     f"{Queue(root).main_checkout}")


class WaitStopped(BaseException):
    """A stop signal that ends `qk land --wait` before it queued its commit (stops_raised)."""
    def __init__(self, signum):
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


@contextlib.contextmanager
def stops_raised():
    """Raise WaitStopped at the first stop signal, so that the wait can say what it leaves behind. A second one, which
    a task stop can deliver, does nothing, and the handlers stay as they are after the first, since land then ends
    this process by it. A signal the caller ignores stays ignored."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous, stopped = {}, []
    def stop(signum, _frame):
        if stopped: return
        stopped.append(signum)
        raise WaitStopped(signum)
    for number in processes.STOP_SIGNALS:
        if signal.getsignal(number) not in (signal.SIG_IGN, None): previous[number] = signal.signal(number, stop)
    try: yield
    finally:
        if not stopped:
            for number, handler in previous.items(): signal.signal(number, handler)


class Unqueued:
    """The commit of a `qk land --wait` refused for entries ahead alone, which is in no queue while it waits for them.
    An agent that read only the last lines of that wait, or its exit status 75, took the branch for queued
    (vocaro/queuekeeper#673), so each line of the wait names the commit as not queued, and so does its last."""
    def __init__(self, root, args, target, reference, directory=None):
        self.queue, self.reference = Queue(target), reference
        self.words = ["land", *([args.reference] if args.reference else []), "--wait"]
        for name in ("pr", "repo", "note", "why"):
            if (value := getattr(args, name, None)) is not None: self.words += [f"--{name}", str(value)]
        for name in ("front", "no_gate", "alone", "detach_landed", "json"):
            if getattr(args, name, False): self.words.append(f"--{name.replace('_', '-')}")
        if args.limit != WAIT_LIMIT: self.words += ["--limit", f"{args.limit:g}"]
        # The command as it was typed, naming the project only when it ran from elsewhere: a permission rule such as
        # `Bash(qk land *)` matches nothing longer.
        self.again = qk_said(self.words, root, anywhere=directory is not None
                             and Path(directory).resolve() != Path(root).resolve())
        self.command = ["qk", "--project", str(Path(root).resolve()), *self.words]
        self.commit = self.message = None
        self.read()

    def read(self):
        """Take the commit the reference names now, which the next check is of."""
        found = git(self.queue.root, "rev-parse", "--verify", "-q", f"{self.reference}^{{commit}}")
        if found.returncode == 0: self.commit = found.stdout.strip()

    def __str__(self): return self.commit[:12] if self.commit else self.reference

    def still(self, why, first=""):
        """Say, as the last line of a wait that ends without queuing the commit, that it is not queued, why, and the
        command to run again, once first is done."""
        self.message = (f"{self} is still not queued, and nothing lands it until it is: {' '.join(why.split()).rstrip('.')}. "
                        + (f"{first}, run again: " if first else "To queue it, run again: ") + self.again)
        with contextlib.suppress(OSError): print(self.message, flush=True)

    def entry(self):
        """The waiting entry that holds the commit after all, as when a signal came just after it was queued, or None."""
        before = self.commit
        self.read()
        return next((entry for entry in self.queue.waiting()
                     if {before, self.commit} & {entry["tip"], entry.get("replays")}), None)


def land(root, args, directory=None):
    try:
        if getattr(args, "json", False):
            from . import agent_cli
            details = {"root": root}
            return agent_cli.execute(root, "land", lambda: _land(root, args, directory, details),
                                     reference=args.reference or "HEAD", details=details)
        return _land(root, args, directory)
    except WaitStopped as stopped: processes.end_by(stopped.signum)


def _land(root, args, directory=None, details=None):
    """`qk land`: add to this repository's queue or, with --repo, another's, whose own queue, lanes and
    worker take it exactly as they take that repository's own sessions' commits. With another
    repository's main checkout HEAD would be whatever it has checked out, so the commit is named.
    directory, the command's current directory, must be in this repository unless --repo names one:
    each project's launcher lands its own repository, so another project's `scripts/qk land` run from
    here would queue that project's HEAD, or report it landed."""
    elsewhere = None if args.repo or directory is None else other_repository(root, directory)
    if elsewhere is not None:
        if details is not None: details["refused"] = "current directory belongs to another repository"
        print(f"queuekeeper: this queuekeeper lands {root}, but the current directory is in {elsewhere}: run "
              f"`{qk_said('land', elsewhere, anywhere=True)}`, or name the commit with --repo", file=sys.stderr)
        return 1
    target = root
    if args.repo:
        target = repository(root, args.repo)
        if args.reference is None:
            raise ValueError(f"--repo lands a commit you name: `qk land --repo {args.repo} BRANCH`, since HEAD "
                             "there is another session's")
    if details is not None: details["root"] = target
    unfiled = login_warning(target)
    if unfiled:
        print(f"queuekeeper: warning: {unfiled}", file=sys.stderr)
        if details is not None: details["warnings"] = [*details.get("warnings", []), unfiled]
    deadline = time.monotonic() + args.limit
    pull_request, earlier = None, {}
    if getattr(args, "pr", None) is not None:
        if args.reference: raise ValueError("qk land --pr NUMBER names the pull request, so it takes no commit")
        from . import pull_requests
        config = isolation_data(target, MAIN) if fetch_main(target, say=lambda words: None) else {}
        if config.get("integration") != PULL_REQUEST_QUEUE:
            raise ValueError(f"qk land --pr queues pull requests of a project with \"integration\": "
                             f"\"{PULL_REQUEST_QUEUE}\" on origin/main, and {config.get('name', 'this project')} has "
                             f"\"{config.get('integration', 'direct-main')}\" (user guide, Pull requests or the merge "
                             "queue)")
        configuration.pull_request_settings(config.get("pullRequests", {}))
        pull_request = pull_requests.for_queue(target, args.pr, configuration.queue_label(config))
    reference = pull_request["head"] if pull_request else args.reference or "HEAD"

    def submit():
        """(the entry's ID, or None when main holds the commit already, None), or (None, why it was refused)."""
        try:
            return add(target, reference, args.note,
                       quiet_wait=args.wait, front=getattr(args, "front", False),
                       no_gate=getattr(args, "no_gate", False), why=getattr(args, "why", None),
                       alone=getattr(args, "alone", False), pull_request=pull_request,
                       start_project=getattr(args, "start_project", None),
                       **({"earlier": list(earlier.values())} if earlier else {})), None
        except Refused as error:
            if details is not None:
                details.update(refused=str(error), waitsFor=list(error.waits_for), closed=error.closed,
                               recovery=error.recovery)
            print(f"queuekeeper: {error}", file=sys.stderr, flush=True)
            earlier.update((entry["id"], entry) for entry in error.built_on)
            return None, error

    identifier, refused = submit()
    if refused is not None:
        if not args.wait or not refused.waits_for: return 1
        unqueued = Unqueued(root, args, target, reference, directory)
        if details is not None: details["unqueued"] = unqueued
        with stops_raised():
            try:
                while refused is not None:
                    # Refused for entries ahead alone: wait until one of them settles, then check again against the
                    # whole queue, which may name an entry queued meanwhile. Waiting for the rest first
                    # would only put off a conflict with origin/main, which that one's landing can leave and no wait
                    # ends (vocaro/queuekeeper#440).
                    waits_for = refused.waits_for
                    many = len(waits_for) > 1
                    print(f"qk land --wait: {unqueued} is not queued; it waits for {', '.join(waits_for)}, then "
                          f"checks again against the whole queue{' as each settles' if many else ''}",
                          file=sys.stderr, flush=True)
                    waited = wait_for(target, waits_for, max(0.0, deadline - time.monotonic()),
                                      first_settled=True, unqueued=unqueued)
                    if waited == resources.BUSY: return waited
                    unqueued.read()
                    if pull_request: still_approved(target, pull_request)
                    identifier, refused = submit()
                    if refused is not None and not refused.waits_for:
                        if not unqueued.entry():
                            unqueued.still("the check after the wait refused it, as said above", "Once that is settled")
                        return 1
            except (WaitStopped, Exception) as error:
                # Queued or not: a signal or a failure can come just after add saved the entry.
                stopped = isinstance(error, WaitStopped)
                queued = None
                with contextlib.suppress(OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    queued = unqueued.entry()
                if queued:
                    if details is not None: details["id"] = queued["id"]
                    with contextlib.suppress(OSError):
                        print(f"{queued['id']} is queued, and stays queued without this command: follow it with "
                              + qk_said(["queue", "wait", queued["id"]], target, anywhere=True), flush=True)
                else:
                    unqueued.still(f"{error} ended this command while it waited for {', '.join(waits_for)}" if stopped
                                   else str(error))
                raise
    if details is not None:
        details["id"] = identifier
        details.pop("refused", None)
        details.pop("waitsFor", None)
        details.pop("closed", None)
        details.pop("recovery", None)
    left = max(0.0, deadline - time.monotonic())
    status_ = wait(target, identifier, left) if args.wait and identifier is not None else 0
    # Its own branch goes once proven landed; another repository's branches are that repository's sessions' to tidy.
    if status_ == 0 and args.wait and identifier is not None and not args.repo:
        tidied = tidy_branch(target, identifier, detach_landed=getattr(args, "detach_landed", False))
        if details is not None and tidied is not None: details["branchCleanup"] = tidied
    warn(target)
    return status_


def still_approved(root, pull_request):
    """Raise ValueError when pull_request, looked up before qk land waited to queue it, may no longer be queued at that
    head. While GitHub cannot say it stands: it is asked again before anything is published (pull_requests_lapsed).
    One merged meanwhile stands too, as add then finds that main holds it."""
    from . import pull_requests
    number = pull_request["number"]
    try: found = pull_requests.for_queue(root, number, pull_request["label"])
    except pull_requests.NotApproved as error:
        if error.unsure: return
        raise
    except pull_requests.AlreadyMerged: return
    if found["head"] != pull_request["head"]:
        raise ValueError(f"pull request {number} was pushed again while it waited to be queued")


def tidy_branch(root, identifier, say=print, detach_landed=False):
    """After qk land --wait saw identifier land: delete the local branch it came from when landed_cleanup proves
    it landed, and say so, or why it stays. With detach_landed (qk land --detach-landed), a branch that root's own
    worktree has checked out goes too, once that worktree's HEAD is detached at a commit with the same tree
    (landed_cleanup.detach); without it, a branch kept for that alone is said to go with the next worker or
    `qk queue reclaim` once no worktree has it checked out (vocaro/queuekeeper#311). The result dict, or None when
    there is no branch to look at. A failure says so and changes nothing else: the landing stands."""
    try:
        queue = Queue(root)
        entry = queue.read(identifier)
        if not entry or not entry.get("branch") or entry["branch"] in ("HEAD", "main"): return None
        # A pull request's branch is GitHub's, which deletes it on merge if the repository says so.
        if entry.get("pullRequest"): return None
        # The worker's fetch may be in another checkout's refs: origin/main as this repository last fetched it may
        # lack the landing, which keeps the branch.
        try: fetch_main(root, say=lambda words: None)
        except Exception as error:  # noqa: BLE001 -- a stale origin/main only keeps more
            say(f"queue: could not fetch origin/main before tidying {entry['branch']}: {error}")
        top = text(root, "rev-parse", "--show-toplevel") if detach_landed else None
        results = landed_cleanup.branches(root, queue.all(), only=entry["branch"], emit=queue.emit, detach_in=top)
    except Exception as error:  # noqa: BLE001 -- what only tidies up never changes a landing's result
        say(f"queue: could not tidy the branch {identifier} came from: {error}")
        return None
    if not results: return None
    result = results[0]
    words = landed_cleanup.branch_words(result)
    if not detach_landed and result["outcome"] == landed_cleanup.KEPT and result.get("heldAt"):
        words += ("; a worker's start or `qk queue reclaim` deletes it once no worktree has it checked out, and "
                  "`qk land --wait --detach-landed` deletes it at landing, detaching your worktree at the landed "
                  "commit")
    say(f"queue: {words}")
    return result


def other_repository(root, directory):
    """The top of the Git repository directory is in, when that is not root's repository (a worktree
    of root's is root's), or None. A directory in no repository is None too."""
    def common(path):
        done = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return Path(done.stdout.strip()).resolve() if done.returncode == 0 else None
    here = common(directory)
    if here is None or here == common(root): return None
    return text(directory, "rev-parse", "--show-toplevel")


def warn(root):
    """After qk land's result, the gate over its budget and main past its release commit limit, by main's
    settings (budgets.py)."""
    # While this command waited, main may have landed settings validated by a newer toolkit.
    # The advisory checks read their own fields, so the waiter's schema must not reject main.
    try:
        # A first landing that came back leaves main with no configuration, and so nothing to warn of.
        if not has_config(root, MAIN): return
        config = json.loads(config_source(root, MAIN))
        if not isinstance(config, dict): raise ValueError("queuekeeper.json must be an object")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"warning: could not read landing budget configuration: {error}", flush=True)
        return
    try:
        entries = Queue(root).all()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"warning: could not read queue entries for landing budget checks: {error}", flush=True)
        return
    for warning in budgets.landing_warnings(root, config, entries):
        print(f"warning: {warning}", flush=True)


# A trailer line naming an issue, such as "Refs #17" or "Part of: owner/name#17".
TRAILER_REFERENCE = re.compile(r"^[A-Za-z][\w-]*(?: [A-Za-z][\w-]*)?:?[ \t]+" + landing_proofs.ISSUE_REFERENCE.pattern,
                               re.I | re.M)


# A line of a trailer paragraph: a "Key: value" trailer, or a line that is only a trailer reference such as "Refs #17".
TRAILER_LINE = re.compile(r"[A-Za-z][\w-]*:[ \t]+\S.*|" + TRAILER_REFERENCE.pattern.removeprefix("^") + r"[ \t]*", re.I)


def message_trailers(message):
    """The trailers of each NUL-separated commit message that has a body: its final paragraph, and the paragraphs
    just before it made only of trailer lines, as when "Refs #17" stands apart from a closing Co-Authored-By."""
    kept = []
    for each in message.split("\0"):
        paragraphs = re.split(r"\n[ \t]*\n", each.strip())
        if len(paragraphs) < 2: continue
        start = len(paragraphs) - 1
        while start > 1 and all(TRAILER_LINE.fullmatch(line.strip()) for line in paragraphs[start - 1].splitlines()):
            start -= 1
        kept.append("\n\n".join(paragraphs[start:]))
    return "\0".join(kept)


def entry_issue(branch, subject, message, repository):
    """Name a local issue a commit closes first, then one its trailers name, falling back to any local mention."""
    for pattern, sources in ((landing_proofs.CLAIM, (subject, message)),
                             (TRAILER_REFERENCE, (message_trailers(message),)),
                             (landing_proofs.ISSUE_REFERENCE, (branch, subject, message))):
        for url_repo, named_repo, number in pattern.findall("\0".join(sources)):
            qualified = url_repo or named_repo
            if (not qualified or qualified.lower() == repository) and re.fullmatch(r"[1-9][0-9]*", number):
                return number
    return None


def entry_branch_name(branch):
    return re.sub(r"^(?:refs/heads/)?(?:(?:codex|agent|feature|fix|bugfix)/)?", "", branch or "")


def format_entry_slug(name, subject, issue):
    if name in ("", "HEAD", "main", "master") or re.fullmatch(r"[0-9a-f]{7,40}", name): name = subject
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z0-9]+", "-", name).strip("-")[:56].rstrip("-") or "change"
    return f"issue-{issue}-{name}" if issue else name


def entry_slug(branch, subject, message=""):
    """A short ref-safe name for an admission, whose label can mention issues from any repository."""
    issue = re.search(r"#([1-9][0-9]*)\b", f"{branch or ''} {subject} {message}")
    return format_entry_slug(entry_branch_name(branch), subject, issue[1] if issue else None)



def admission_slug(found):
    """A short ref-safe name for an admission (resources.admissions_now's holder or waiter), as entry_slug names an
    entry: its branch, unless an agent's generic worktree branch, and its label, said as its command and first
    argument when the label is a command line, after its repository unless the label begins with that."""
    origin = found.get("origin") or {}
    branch, repository = origin.get("branch"), origin.get("repository")
    label = str(found.get("label") or "work")
    if branch and re.fullmatch(r"worktree-(?:agent|codex)-[a-z0-9]+", branch): branch = None
    try: words = shlex.split(label)
    except ValueError: words = label.split()
    description = label
    if words and ("/" in words[0] or any(word.startswith("-") for word in words)):
        command = Path(words[0]).name
        arguments = words[1:]
        if command in ("python", "python3") and arguments and not arguments[0].startswith("-"):
            command, arguments = Path(arguments[0]).name, arguments[1:]
        description = " ".join([command, *arguments[:1]]) if arguments and not arguments[0].startswith("-") else command
    if repository and not description.lower().startswith(repository.lower()): description = repository + " " + description
    return entry_slug(branch, description, label)

def entry_identifier(queue, branch, subject, message=""):
    """Called under the queue lock: never reuse a name, including one belonging to a settled entry."""
    origin = git(queue.root, "remote", "get-url", "--push", "origin")
    repository = github_repository(origin.stdout.strip()) if origin.returncode == 0 else None
    name = entry_branch_name(branch)
    slug = format_entry_slug(name, subject, entry_issue(name, subject, message, repository))
    # Four digits normally suffice. Expand if repeated collisions exhaust that space for a popular name.
    for digits in (4, 6, 8):
        for _ in range(100):
            candidate = f"qk{secrets.randbelow(10 ** digits):0{digits}d}-{slug}"
            if not (queue.entries / f"{candidate}.json").exists() and git(
                    queue.root, "show-ref", "--verify", "--quiet", f"refs/queuekeeper/queue/{candidate}").returncode == 1:
                return candidate
    raise RuntimeError("could not allocate a unique queue entry ID")


def check_reserved_paths(waiting, paths, branch, tip):
    """Refuse a later entry before it can displace an active --alone entry, including a replacement from its branch."""
    for entry in waiting:
        if not entry.get("alone"):
            continue
        overlap = paths & set(entry["reservedPaths"])
        if branch == entry.get("branch") and branch not in (None, "", "main", "HEAD"):
            raise Refused(f"{tip[:12]} is not queued: {entry['id']} from {branch} waits with --alone; "
                          "follow it or remove it explicitly before replacing it", [entry["id"]])
        if overlap:
            raise Refused(f"{tip[:12]} is not queued: {entry['id']} ({entry.get('branch') or entry['tip'][:12]}) "
                          f"holds {min(overlap)} with --alone until it settles or is removed", [entry["id"]])


def add(root, reference, note=None, quiet_wait=False, front=False, no_gate=False, why=None, *, alone=False,
        pull_request=None, start_project=None, earlier=()):
    """Put the commits reference has and origin/main lacks in the queue, and return at once with the
    entry's ID, or None when there is nothing to queue. Whether it may be queued is what a round would
    find: origin/main's settings, and origin/main's lanes or, until it has any, the commit's, or the commit's
    settings while origin/main has no queuekeeper.json, as for a project's first landing (#10), and the round's
    integration of it after the entries ahead of it, which a conflict refuses before it is queued (check). front and
    no_gate, qk land's emergency options --front and --no-gate, and why, the reason --why gives (ahead), go
    in the entry; an entry already queued with the same tip takes them. --alone tests its submission against main,
    keeps its normal place in line, then runs as a separate round while holding its paths against later entries.
    A queue closed to new entries (Queue.close)
    refuses every new entry, one with --front or --no-gate and one that would replace its branch's earlier entry
    included, and leaves what it has as it was; a tip it already holds is no new entry, and is followed as before.
    While origin has no main at all, as a repository created empty has, the entry creates it: the worker gates its tip
    alone and pushes it only while main is still absent (Worker.first_landing, #10). Such an entry is refused unless
    its tip has a queuekeeper.json naming a gate lane, which gates it less what only main may say, and while another
    entry waits, which creates main first; nor can it land without the gate.

    pull_request, which qk land --pr gives (pull_requests.for_queue), queues a labeled pull request of a
    pull-request-queue project, whose round merges its head into main with a merge commit (Worker.pick) rather than
    replaying its commits, so GitHub marks it merged (vocaro/queuekeeper#376). Its commits must be a line from
    origin/main, with no merge in them, and it is named for its branch pull/NUMBER, so landing it again replaces it."""
    flags = ahead(front, no_gate, why, alone=alone)
    queue = Queue(root)
    present = fetch_main(root, say=lambda words: print(f"queue: {words}", file=sys.stderr))
    tip = text(root, "rev-parse", "--verify", f"{reference}^{{commit}}")
    submitted_tip = tip
    protected = isolation_data(root, MAIN) if present else {}
    candidate = isolation_data(root, tip)
    required = check_landing(root, protected, candidate,
                  lambda: git_paths(root, "diff", "--name-only", "--no-renames", f"{MAIN}...{tip}")
                  if present else [])
    if required and no_gate: raise isolation.Invalid("--no-gate cannot skip a required isolated lane")
    if start_project and not required: start_project()
    if not present:
        config = first_config(root, tip, no_gate)
        print(f"queue: origin has no main yet, so this landing creates it from {tip[:12]}, gated alone by its own "
              "queuekeeper.json, all but what only main may say, and by main's from then on", file=sys.stderr)
    elif has_config(root, MAIN): config = main_config(root, tip)
    elif has_config(root, tip):
        config = as_batch(config_at(root, tip))
        print(f"queue: origin/main has no queuekeeper.json yet, so the queue reads {tip[:12]}'s for this landing "
              "alone, and main's from then on", file=sys.stderr)
    else:
        raise ValueError(f"neither origin/main nor {tip[:12]} has a queuekeeper.json, so the queue has nothing to run: "
                         "commit one with a gate lane and land that first (README, Getting started)")
    integration = config.get("integration", "direct-main")
    if integration == PULL_REQUEST_QUEUE and pull_request is None:
        raise ValueError(f"{config.get('name')} lands pull requests a person labeled {configuration.queue_label(config)} "
                         f"(\"integration\": \"{PULL_REQUEST_QUEUE}\" in queuekeeper.json), so qk land queues no "
                         "branch: push it and open a pull request, and once it is labeled, `qk land --pr NUMBER` "
                         "queues it")
    if pull_request is not None and integration != PULL_REQUEST_QUEUE:
        raise ValueError(f"qk land --pr queues pull requests of a project with \"integration\": "
                         f"\"{PULL_REQUEST_QUEUE}\", and {config.get('name')} has \"{integration}\"")
    if integration == "pull-request":
        raise ValueError(f"{config.get('name')} integrates through pull requests (\"integration\": \"pull-request\" in "
                         "queuekeeper.json), so qk land queues nothing: push the branch, open a pull request and run "
                         "`qk pr check` on it. To keep review and have the merge queue test and merge labeled pull "
                         f"requests, set \"integration\": \"{PULL_REQUEST_QUEUE}\"; to land without pull requests, "
                         "remove the setting (user guide, Pull requests or the merge queue)")
    mode = configuration.validation_mode(config)
    if mode != "local" and no_gate:
        raise Refused("hosted and combined validation cannot be bypassed with --no-gate")
    if mode == "hosted" and required:
        raise isolation.Invalid("hosted-only validation cannot satisfy required local isolation lanes; use combined")
    gating = config
    if mode != "hosted":
        try: lanes_of(config)
        except ValueError: lanes_of(gating := config_at(root, tip))
    if present and git(root, "merge-base", "--is-ancestor", tip, MAIN).returncode == 0:
        print(f"origin/main already holds {tip[:12]}: nothing to queue")
        return None
    # A branch built on main's history from before a rewrite would put back what the rewrite removed, and carries a
    # replay of that whole history: refused before its merges are replayed or anything is checked (#287).
    if present: rewritten_before_queued(root, tip, reference)
    # An unfinished entry that holds this tip, as it is or replayed, is followed below, whatever origin/main has gained
    # since: once an entry it was built on lands under other IDs, the tip replayed again can conflict, or make another
    # commit, which would replace the entry (vocaro/queuekeeper#688).
    with queue.locked():
        same = next((entry for entry in queue.waiting() if tip in (entry["tip"], entry.get("replays"))), None)
    # A landing that creates main has no base: every commit to its tip lands, as it is, merges and all.
    base = text(root, "merge-base", tip, MAIN) if present else None
    commits = text(root, "rev-list", "--reverse", f"{base}..{tip}" if present else tip).split()
    merges = text(root, "rev-list", "--merges", f"{base}..{tip}").split() if present and not same else []
    # Commits that already landed, as a branch kept after its landing and given another commit holds, which replayed
    # can conflict with their own landed copies (#352).
    landed = already_landed(root, tip) if present and not same else []
    replays, sources = None, {}
    if pull_request is not None and (merges or landed):
        # A pull request lands as one merge of its head (Worker.merge), so the merges in it, such as GitHub's Update
        # branch makes, land as they are: its entry names its own commits, which the paths and bisection read, and
        # leaves out the merges and what main already holds (vocaro/queuekeeper#395).
        held = set(landed)
        commits = [commit for commit in text(root, "rev-list", "--reverse", "--no-merges", f"{base}..{tip}").split()
                   if commit not in held]
        if not commits:
            print(f"origin/main already holds the changes of pull request {pull_request['number']}: nothing to queue")
            return None
        merges, landed = [], []
    if merges or landed:
        # A branch refreshed by merging main, as the app's sync does, lands as its own commits replayed (#217), less
        # those origin/main holds as equal patches, which a rebase leaves out too (#352).
        conflicts = []
        replayed = linear(queue, root, tip, conflicts, sources)
        if replayed is None:
            if merges and conflicts and landing_proofs.own_merges(lambda *words: git(root, *words), MAIN, tip) == []:
                raise conflict_refusal(tip, conflicts[0], reference)
            if merges:
                words = merge_refusal(root, merges, tip)
                # Only a merge that brings in nothing of its own has a rebase for its fix; the others name theirs.
                rebase = [] if "origin/main lacks:" in words else \
                    [["git", "rebase", "origin/main"] + ([] if reference == "HEAD" else [reference])]
                raise Refused(words, recovery=recovery.advice("merge", "session", True, "rebase", words, rebase))
            raise landed_refusal(tip, landed, commits, reference)
        if replayed == text(root, "rev-parse", MAIN):
            print(f"origin/main already holds the commits of {tip[:12]}"
                  f"{' but its merges' if merges else ' as equal patches'}: nothing to queue")
            return None
        dropped = []
        if merges:
            dropped.append(f"{', '.join(merge[:12] for merge in merges)}, "
                           f"{'merges' if len(merges) > 1 else 'a merge'} of origin/main")
        if landed:
            dropped.append(f"{', '.join(commit[:12] for commit in landed)}, "
                           f"{'commits' if len(landed) > 1 else 'a commit'} origin/main already holds as an equal patch")
        print(f"queue: dropped {'; and '.join(dropped)}, and queued the branch's own commits "
              f"replayed onto origin/main as {replayed[:12]}; the branch is left as it is", file=sys.stderr)
        replays, tip = tip, replayed
        base = text(root, "merge-base", tip, MAIN)
        commits = text(root, "rev-list", "--reverse", f"{base}..{tip}").split()
    if reference == "HEAD" and git(root, "status", "--porcelain").stdout.strip():
        print("queue: the checkout has uncommitted changes, which stay out: only commits are queued", file=sys.stderr)
    branch = git(root, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() if reference == "HEAD" else \
        git(root, "rev-parse", "--abbrev-ref", reference).stdout.strip()
    if pull_request is not None: branch = f"pull/{pull_request['number']}"
    with queue.locked(): waiting = queue.waiting()
    same = same or next((entry for entry in waiting if entry["tip"] == tip), None)
    if same:
        if (alone and not same.get("alone")) or (same.get("alone") and (front or no_gate)):
            raise Refused(f"{same['id']} already holds {tip[:12]}; --alone cannot be changed on a queued entry")
        print(f"{same['id']} already holds {tip[:12]} ({same['state']})")
        if flags and not same.get("alone"): promote(queue, same, flags)
        start_after_submission(queue)
        return same["id"]
    # A closed queue takes nothing new, whatever its options, and replaces nothing (vocaro/queuekeeper#32): before the
    # checks, which cost a trial and a preflight run, and again under the lock that saves the entry. A closure past its
    # deadline is open (#286), and is tidied away and journaled here.
    require_intake(tip)
    queue.lapse()
    closure = queue.closed()
    if closure: raise closed_refusal(tip, closure)
    changed = set(git_paths(root, "log", "--no-walk", "--format=", "--name-only", "--no-renames", *commits))
    check_reserved_paths(waiting, changed, branch, tip)
    # A branch added again replaces what it added before; main names nobody's work in particular.
    replaced = [entry for entry in waiting
                if branch and branch not in ("main", "HEAD") and entry.get("branch") == branch]
    # Only one entry can create main: any other waits for it, and then lands on the main it made (#10).
    first = [entry["id"] for entry in waiting if entry not in replaced]
    if not present and first:
        raise Refused(f"{tip[:12]} is not queued: origin has no main yet, and {', '.join(first)} waiting ahead of it "
                      "creates main, gated alone; land this again once that has landed", first)
    # A negated closing claim closes its issue on landing, whatever a gate finds (#286): refused before anything else.
    claims_before_queued(root, base, tip)
    # What a round would find, before anything is queued or replaced: a refused entry leaves the queue as it was. First
    # qk unittest's own checks before a run, which a gate holding it would fail in seconds and bisect blind (#290).
    check_landing(root, gating, candidate if tip == submitted_tip else isolation_data(root, tip), lambda: changed)
    if mode != "hosted": checked_before_running(root, tip, gating)
    identified = {"tip": tip, "commits": commits, **({"sources": sources} if sources else {})}
    # The entries waiting when it came, whatever becomes of them during its checks, which take a while, and those
    # earlier holds: what qk land --wait found it built on before it waited, so that one sent back meanwhile still
    # counts (vocaro/queuekeeper#644).
    ahead_then = [entry for entry in waiting if entry not in replaced]
    ahead_then += [queue.read(entry["id"]) or entry for entry in earlier
                   if entry["id"] not in {other["id"] for other in ahead_then}]
    # A landing that creates main has nothing to integrate onto, nor preflight lanes, which only main may name.
    if present:
        holding = built_on(identified, ahead_then)
        try:
            check(root, queue, {**identified, "id": "new", **flags, "heldFrom": holding,
                                **({"pullRequest": pull_request} if pull_request else {})},
                  [] if front or alone else round_order([entry for entry in waiting if entry not in replaced]), front)
        except Refused as error:
            error.built_on = [entry for entry in ahead_then if entry["id"] in holding]
            raise
        # Then the preflight lanes, on its commits replayed onto origin/main, which take seconds where a slip costs a
        # round.
        if mode != "hosted": preflight_before_queued(root, queue, tip, gating)
    # Which gate it will ride, found before anything is queued, so that no slip here leaves it queued unsaid (#118).
    # The round reads main's settings, or the batch's less what only main may say (settings), as gating stands for.
    riding = ("rides GitHub-hosted batch checks" if mode == "hosted" else
              None if no_gate else rides(config if gating is config else as_batch(config_at(root, tip)), changed))
    subject = text(root, "log", "-1", "--format=%s", tip)
    # A closing keyword cannot refer to an issue number in the next commit's message.
    message = text(root, "log", "-z", "--format=%B", f"{base}..{tip}" if present else tip)
    entry = {"id": None, "tip": tip, "base": base, "commits": commits, "branch": branch or None, "note": note,
             "subject": subject, "state": QUEUED, "directory": str(root), **resources.coding_agent(),
             **({"replays": replays} if replays else {}), **({"sources": sources} if sources else {}),
             **({"pullRequest": {key: pull_request[key] for key in ("number", "title", "headRefName", "url", "label")}}
                if pull_request else {}), **flags}
    if alone: entry["reservedPaths"] = sorted(changed)
    # Fingerprinting is advisory. A missing patch ID must never stop a submission or its eventual settlement.
    with contextlib.suppress(OSError, subprocess.SubprocessError, UnicodeError):
        if identity := patch_of(root, entry): entry["patchId"] = identity
    if required: entry["isolationRequirements"] = {name: str(request) for name, request in required.items()}
    if mode == "local" and not no_gate and (candidates := gate_reuse.candidates(root, config, submitted_tip, **({"excluded": required} if required else {}))):
        entry["gateCandidates"] = candidates
    removed = []
    with queue.locked(), intake(tip):
        # Check again before replacing anything: a closure or --alone entry could have arrived during preflight.
        closure = queue.closed()
        if closure: raise closed_refusal(tip, closure)
        current = queue.waiting()
        check_reserved_paths(current, changed, branch, tip)
        identifier = entry_identifier(queue, branch, subject, message)
        entry.update(id=identifier, submitted=time.time())
        text(root, "update-ref", f"refs/queuekeeper/queue/{identifier}", tip)
        replace_ids = {older["id"] for older in replaced}
        known = {older["id"] for older in ahead_then}
        ahead_then += [older for older in current if older["id"] not in replace_ids | known]
        if holding := built_on(entry, ahead_then): entry["heldFrom"] = holding
        try:
            for older in current:
                if older["id"] not in replace_ids: continue
                settled = dict(older)
                owner = entry.get("agentSession")
                confirmed = {"confirmed": time.time()} if owner and owner == older.get("agentSession") else {}
                queue.settle_locked(settled, REMOVED, replacedBy=identifier, **confirmed)
                removed.append((older, settled))
            queue.save(entry)
        except OSError:
            for older, _ in removed:
                queue.save(older)
            git(root, "update-ref", "-d", f"refs/queuekeeper/queue/{identifier}")
            raise
    for older, settled in removed:
        queue.announce_settled(settled)
        print(f"queue: replaced {older['id']}, the branch's earlier commits", file=sys.stderr)
        if older["state"] == TESTING: print(f"queue: {stopping(queue, older)}", file=sys.stderr)
    queue.emit("entry.queued", entry=identifier, subject=entry["subject"], commits=len(commits), branch=entry["branch"],
               note=note, **flags)
    if pull_request is not None:
        print(f"queued {identifier}: pull request {pull_request['number']}'s {len(commits)} commit(s) of its own, which "
              f"land with the queue's merge of its head, {entry['subject']}")
    else: print(f"queued {identifier}: {len(commits)} commit(s), {entry['subject']}")
    if riding: print(f"queue: {identifier} {riding}")
    if holding:
        print(f"queue: {identifier} holds commits of {', '.join(holding)}: they are applied once, and it comes back if "
              f"{'one of those' if len(holding) > 1 else 'that entry'} is sent back, withdrawn or replaced")
    for name in OPTIONS:
        if name in flags: print(f"queue: {identifier} {asked_for(name)}{because(flags)}")
    why = queue.held()
    if why: print(f"queue: {identifier} waits, since the queue is held {why}", file=sys.stderr)
    start_after_submission(queue)
    if not quiet_wait:
        print("nothing else is needed for it to land; to be told at once if it comes back, run as a background "
              f"command: {qk_said(['queue', 'wait', identifier], root, anywhere=True)}")
    return identifier


def first_config(root, tip, no_gate):
    """The settings an entry at tip that creates main, as origin has none yet, is gated by (add): its own
    queuekeeper.json, less what only main may say (as_batch), as a project's first landing onto a main without one
    reads (#10). Refused, with nothing queued, when tip has none, or none that names a gate lane, and for --no-gate,
    since nothing ungated creates main."""
    if no_gate:
        raise Refused(f"{tip[:12]} is not queued: origin has no main yet, and the landing that creates it is gated; "
                      "land it again without --no-gate")
    if not has_config(root, tip):
        raise Refused(f"{tip[:12]} is not queued: origin has no main yet, and {tip[:12]} has no queuekeeper.json, so "
                      "the queue has nothing to gate the landing that creates main with: commit one with a gate lane "
                      "and land that (README, Getting started)")
    try:
        config = as_batch(config_at(root, tip))
        lanes_of(config)
    except ValueError as error:
        raise Refused(f"{tip[:12]} is not queued: origin has no main yet, and the landing that creates it is gated "
                      f"by {tip[:12]}'s own queuekeeper.json, which the queue cannot use: {error}") from error
    return config


def rides(config, changed):
    """Which gate an entry whose own commits change the paths changed will ride, by config, the settings a round reads
    for it, for qk land's line: the docs lanes alone, which docs_lanes gives for an entry of documents, or the code
    gate, with the first path that puts it there and the docs lanes that run ahead of the gate for its documents
    (docs_also). A session that queued a README change with a stylesheet and screenshots expected a documentation
    landing, and found out only by waiting that it rode the code gate (vocaro/queuekeeper#118)."""
    changed = sorted(changed)
    docs = docs_lanes(config, changed)
    named = unread_named(config, changed) if docs else {}
    if docs:
        skipping = next((path for path in changed if skips_by_inputs(config, path)), None)
        return ((f"skips the code gate: no gate lane's inputs name {skipping} nor any other path it changes; it "
                 f"lands on {spoken(docs)}" if skipping else
                 f"is documentation only: lands on {spoken(docs)}, not the code gate")
                + (f", main's queue.unread.paths naming {named_said(named)}" if named else ""))
    queue = config.get("queue", {})
    if unread_declared(queue) is False:
        why = "main's queue.unread is false, so every entry does"
    elif not changed: why = "its commits change no file"
    elif lane_inputs_all(config):
        why = f"{next(path for path in changed if not docs_lanes(config, [path]))} is a path a gate lane reads"
    else: why = f"{next(path for path in changed if not docs_lanes(config, [path]))} is not documentation"
    also = [lane for lane in lanes_of(config, changed) if lane != PROVISION and lane not in lanes_of(config)]
    selected, named = affected_lanes(config, changed), gate_lanes(config)
    narrowed = (f"; of the gate lanes, only {spoken(selected)}, which main's {selects_by(config)} select for its paths"
                if selected != named else "")
    return f"rides the code gate: {why}" + narrowed + (f"; {spoken(also)} run{'s' if len(also) == 1 else ''} too, "
                                                       "ahead of it, for its documents" if also else "")


def group_members(config, lanes, changed):
    """{lane group: its lanes to run} for each of lanes, a batch's gate lanes, that is a group of which the paths
    changed select only some lanes, by main's inputs (config.selected_members): Worker.gate runs those alone."""
    found = {name: selected_members(config, name, changed) for name in lanes or () if name in gate_lanes(config)}
    return {name: chosen for name, chosen in found.items() if chosen}


def gate_footprint(config, changed):
    """The actual gate lanes selected by changed paths, listing a group's members individually."""
    settings = config.get("lanes", {})
    footprint = set()
    for lane in affected_lanes(config, changed):
        members = settings.get(lane, {}).get("parallel")
        footprint.update((selected_members(config, lane, changed) or members) if members else (lane,))
    return footprint


def lane_inputs_all(config):
    """Whether every gate lane of main gives inputs, so that a path none of them names skips the gate."""
    return bool(gate_lanes(config)) and len(lane_inputs(config)) == len(gate_lanes(config))


def spoken(lanes):
    """lanes as a line says them, such as the preflight and docs lanes."""
    named = lanes[0] if len(lanes) == 1 else ", ".join(lanes[:-1]) + " and " + lanes[-1]
    return f"the {named} lane{'s' if len(lanes) > 1 else ''}"


def check(root, queue, entry, ahead, front):
    """Refuse entry, queuing nothing, when the trial integration a round would make now does not apply it onto
    origin/main after ahead, the waiting entries ahead of it: --front tests it alone, so against origin/main only.
    It is a hint, found while the author still has the context: the round integrates again and sends back what this
    could not see, as main or the entries ahead change in between. A trial that cannot be made queues the entry, for
    the round to find any conflict."""
    base = text(root, "rev-parse", MAIN)
    began = now()
    try: found = trial(queue, entry, ahead, base)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"queue: could not check it against the entries ahead, so the round finds any conflict: {error}",
              file=sys.stderr)
        return
    if found["why"]: raise Refused(refusal(entry["tip"], found, base, root), found["waits"])
    for line in tried(found, base, front, now() - began): print(f"queue: {line}", file=sys.stderr)


def asked_for(name):
    """What an entry's option, a name of OPTIONS, does, for qk land's lines and `qk queue status`."""
    return {"front": "is tested next, ahead of everything waiting, as a batch of its own",
            "noGate": "lands alone on the preflight lanes, without the gate, and is recorded as ungated",
            "alone": "takes its turn as a batch of its own and holds its paths until it settles"}[name]


def because(entry):
    """The reason --why gave an entry's options, for a line that names them."""
    return f", because {entry['aheadWhy']}" if entry.get("aheadWhy") else ""


def promote(queue, entry, flags):
    """Give a queued entry the options flags holds, as qk land does an entry already holding its tip. A testing entry
    that then holds --front and --no-gate both takes them too: the worker takes it out of its round while that round's
    gate waits to start, as for an entry arriving with them (Worker.first_ungated); otherwise it lands with its round,
    or first once that round queues it again (vocaro/queuekeeper#26). Any other option of a testing entry, and any of
    one that passed, changes nothing, and the line says how to land it alone without the gate. Return whether the entry
    took them."""
    with queue.locked():
        current = queue.read(entry["id"])
        testing = bool(current) and current["state"] == TESTING and all({**current, **flags}.get(name)
                                                                         for name in ("front", "noGate"))
        if current and not current.get("alone") and (current["state"] == QUEUED or testing):
            current.update(flags)
            queue.save(current)
    if current and not current.get("alone") and (current["state"] == QUEUED or testing):
        for name in OPTIONS:
            if name in flags: print(f"queue: {entry['id']} now {asked_for(name)}{because(current)}")
        if testing:
            print(f"queue: {entry['id']} is testing: the worker takes it out of its round within about "
                  f"{REMOVAL_POLL:g}s while that round's gate waits to start, and gates the rest again on top of it; "
                  "a gate that has started finishes first, and it lands with that round if the round passes")
        return True
    print(f"queue: {entry['id']} is {current['state'] if current else 'gone'}, so "
          f"{' and '.join(OPTIONS[name] for name in OPTIONS if name in flags)} changes nothing now", file=sys.stderr)
    if current and current["state"] == TESTING:
        print("queue: to land it alone without the gate, give --front and --no-gate together, which take it out of a "
              f"round whose gate waits to start, or run `qk queue remove {entry['id']}` and land it again with "
              "--no-gate; its round then gates again without it", file=sys.stderr)
    return False


def move_to_front(queue, identifier, why=None):
    """Put an entry already queued first, for `qk queue front`: what qk land --front does for a commit the queue already
    holds (promote), by the entry's ID. why is optional, as there (ahead). Refused for an entry that is not waiting for
    a round, or that took its turn with --alone, which no option changes."""
    entry = queue.read(identifier)
    if entry is None: raise ValueError(f"The queue has no entry {identifier}")
    flags = ahead(True, False, why)
    if entry["state"] == TESTING:
        raise Refused(f"{identifier} is already testing, so there is nothing to move: it is in the round that runs now")
    if entry["state"] == PASSED:
        raise Refused(f"{identifier} already passed its gate, so there is nothing to move: its push comes next")
    if entry["state"] != QUEUED:
        raise Refused(f"{identifier} is settled ({entry['state']}), so it no longer waits in the queue"
                      + ("" if entry["state"] == LANDED else ": fix its branch if it needs it, and land it again"))
    if entry.get("alone"):
        raise Refused(f"{identifier} was queued with --alone, which cannot be changed on a queued entry: to put it first, "
                      f"run `qk queue remove {identifier}` and land it again with --front")
    if not promote(queue, entry, flags): return 1  # it left the line since it was read, which promote said
    start_after_submission(queue)
    return 0


def covered(root, entry, entries):
    """Whether a gate on main has passed over an ungated landing since: a later landing whose gate ran on a base
    that holds it (Worker.push's gatedOn)."""
    return any(other.get("gatedOn") and other.get("settled", 0) >= entry.get("settled", 0)
               and git(root, "merge-base", "--is-ancestor", entry["landedAs"], other["gatedOn"]).returncode == 0
               for other in entries if other["state"] == LANDED)


def owed_full_run(root, entries):
    """The landings whose gates their paths narrowed (partialGate) that nothing has gated whole since, oldest first:
    no full run of main (Worker.full_run, which records fullRun), and no later landing whose own gate ran every lane
    on a base that holds them. A wrong lane input shows only in such a run (vocaro/queuekeeper#289)."""
    def gated_whole(entry):
        return any(other.get("gatedOn") and not other.get("partialGate")
                   and other.get("settled", 0) >= entry.get("settled", 0)
                   and git(root, "merge-base", "--is-ancestor", entry["landedAs"], other["gatedOn"]).returncode == 0
                   for other in entries if other["state"] == LANDED)
    return sorted((entry for entry in entries if entry["state"] == LANDED and entry.get("partialGate")
                   and entry.get("landedAs") and not entry.get("fullRun") and not gated_whole(entry)),
                  key=lambda entry: entry.get("settled", 0))


def remove(queue, identifier, quiet=False, why=None):
    """Take an entry out. why, from `qk queue remove --why`, is recorded as removedWhy, which `qk queue result`, `wait`
    and `inbox` and the entry's recovery say. A removal by the session that submitted the entry confirms it (inbox), as
    that session knows; any other removal is news to it, until it confirms it."""
    entry = queue.read(identifier)
    if entry is None: raise ValueError(f"The queue has no entry {identifier}")
    why = " ".join(why.split()) if why and why.strip() else None
    session = resources.coding_agent().get("agentSession")
    fields = {**({"removedWhy": why} if why else {}),
              **({"confirmed": time.time()} if session and session == entry.get("agentSession") else {})}
    if entry["state"] in WAITING: queue.settle(entry, REMOVED, **fields)
    else:
        if fields:
            with queue.locked():
                current = queue.read(identifier) or entry
                current.update({key: value for key, value in fields.items() if key not in current})
                queue.save(current)
        git(queue.root, "update-ref", "-d", f"refs/queuekeeper/queue/{identifier}")
    if not quiet:
        print(f"removed {identifier}")
        if entry["state"] == TESTING: print(stopping(queue, entry))
    return 0


def stopping(queue, entry):
    """What becomes of the gate of entry, removed while it was testing: a worker that records
    stopsWhenRemoved on the entries it gates stops their lanes once it sees the removal (Worker.gate); an older one
    lets them run on, holding the queue until they end."""
    if not queue.working():
        return f"{entry['id']} was testing, but no worker runs, so no gate of it is left to stop"
    seconds = entry.get("stopsWhenRemoved")
    if seconds:
        return (f"{entry['id']} was testing: the worker stops its gate within about {seconds:g}s, on this Mac or the "
                "second, which frees its admission there, and gates the rest of its batch again")
    return (f"{entry['id']} was testing under a worker that does not stop a gate for a removal: its gate runs on until "
            f"its lanes end, at most {LANE_LIMIT / 3600:g} h a lane, and holds the queue until then")


def replaced_lines(entry):
    """What a landed entry's record says of its branch commits that landed under new hashes (Worker.keep_replaced):
    each old commit, the commit main holds in its place and the ref that keeps it, then whether origin took the refs."""
    replaced = entry.get("replaced") or []
    if not replaced: return []
    lines = [f"replaced: {item['commit']} -> {item['landedAs']}, kept as {item['ref']}" for item in replaced]
    refs = entry.get("replacedRefs") or {}
    if not refs.get("pushed"):
        lines.append(f"replaced refs not on {refs.get('remote', 'origin')}: {refs.get('error') or 'not pushed'}; they are "
                     f"kept here, and `git push origin '{LANDED_REF}*:{LANDED_REF}*'` pushes them")
    return lines


def describe(entry):
    line = f"{entry['state']:8} {entry['id']}  {entry['subject']}"
    if entry.get("landedAs"):
        # The entry's own last commit on main; the batch's tip beside it when another entry's commit is the tip.
        line += f"  -> {entry['landedAs'][:12]}"
        if entry.get("pullRequest"):
            # A pull request lands as its own commits and the queue's merge of them, which its count includes.
            line += f" ({entry.get('landedCommits', 1)} commits, the queue's merge among them)"
        elif entry.get("landedCommits", 1) > 1: line += f" ({entry['landedCommits']} commits)"
        if entry.get("landedTip", entry["landedAs"]) != entry["landedAs"]:
            line += f", in batch tip {entry['landedTip'][:12]}"
    for said in replaced_lines(entry): line += f"\n         {said}"
    if entry["state"] == PASSED:
        verdict = entry["passed"]
        line += (f"\n         passed at {verdict['head'][:12]} on {verdict['base'][:12]}: the push lands it without "
                 "gating it again")
    if entry["state"] in WAITING and entry.get("publishing"):
        line += f"\n         {unverified_said(entry['publishing'])}"
    if entry.get("docsOnly"):
        line += f"\n         docs lanes only ({', '.join(entry['docsOnly'])}): no gate of that commit"
        if entry.get("docsNamed"): line += f"; queue.unread.paths named {named_said(entry['docsNamed'])}"
    if entry.get("partialGate"):
        line += f"\n         partial gate: {partial_said(entry['partialGate'])}"
        if entry.get("fullRun"):
            line += f"\n         covered since by the full run on main at {entry['fullRun'][:12]}"
            if entry.get("fullRunIntermittent"):
                said = entry["fullRunIntermittent"]
                line += (f"\n         that run's {said['lane']} failed once, an intermittent failure, and passed on a rerun"
                         + (f" ({said['check']})" if said.get("check") else "") + f"; logs {', '.join(said['logs'])}")
        elif entry.get("fullRunFailed"):
            line += f"\n         the full run on main at {entry['fullRunFailed'][:12]} failed with it on main"
    if entry.get("ungated"):
        line += (f"\n         landed without the gate, on {', '.join(entry['ungated']['lanes']) or 'no lane'}, because "
                 f"{entry['ungated']['why']}; the next gate on main covers it")
    elif entry["state"] in WAITING:
        for name in OPTIONS:
            if entry.get(name): line += f"\n         {asked_for(name)} ({OPTIONS[name]}){because(entry)}"
    for kept in entry.get("kept", []): line += f"\n         {kept}"
    for flake in entry.get("flakes", []):
        line += (f"\n         flaky: {flake['test']} failed the gate at {flake['commit'][:12]} and "
                 f"{alone_words(flake)}"
                 + (f"; {differed}, so it may depend on the version" if (differed := interpreters.differed(flake)) else "")
                 + (f"; {flake['issue']}" if flake.get("issue") else f"; not on the tracker: {flake.get('trackerError')}"))
    for crash in entry.get("systemCrashes", []):
        crash = plugins.with_device(crash) or crash
        line += (f"\n         system crash: {crash.get('lane')} at {str(crash.get('commit'))[:12]}: "
                 f"{crash.get('process')} crashed on the {crash.get('deviceKind')} {crash.get('device')} on {crash.get('mac')}; "
                 f"{crash.get('report')}")
    if entry.get("why"): line += f"\n         {entry['why']}"
    if entry.get("removedWhy"): line += f"\n         removed: {entry['removedWhy']}"
    if entry.get("log"): line += f"\n         log: {entry['log']}"
    return line


def ago(began, at=None):
    """How long ago began, an epoch time, was, in minutes or seconds."""
    seconds = max(0, int((at or time.time()) - began))
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def ran_for(began, record, at=None):
    """How long ago began was, as ago says, and, when this Mac slept through it, how long it was awake and slept: the
    words `qk progress` uses (run_progress.asleep). record is the gate's or the round's account, whose asleep reading
    was taken as it began; a sleptSeconds already in it, as `qk queue status --json` gives, is used as it stands."""
    from . import run_progress
    sleep = record.get("sleptSeconds") if type(record.get("sleptSeconds")) in (int, float) \
        else run_progress.slept_since(record.get("asleep"))
    return ago(began, at) + run_progress.asleep(sleep, max(0, int((at or time.time()) - began)))


def entries_word(count):
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def round_lines(state, at=None):
    """What `qk queue status` says of the worker's round from its account (ROUND_FILE): whether it bisects and how
    far, each running gate's lane, Mac and time, what each gate and the round wait for, and any stacked gate."""
    lines = []
    if state.get("round"):
        line = f"round {state['round']}: {entries_word(len(state.get('entries', [])))}"
        if state.get("adopted"): line += ", whose gate began stacked on the batch that landed before it"
        bisect = state.get("bisect")
        if bisect:
            line += (f"; bisecting {entries_word(bisect.get('suspects', 0))}: older half "
                     f"{entries_word(bisect.get('older', 0))}, newer half "
                     + (f"{bisect['newer']}" if bisect.get("newer") else "waiting for the older"))
        lines.append(line)
    for lane, source in (state.get("reused") or {}).items(): lines.append(f"  {lane}: {gate_reuse.words(source)}")
    order = {"batch": 0, "older half": 1, "newer half": 2, "stacked": 3}
    for role, gate in sorted(state.get("gates", {}).items(), key=lambda item: (order.get(item[0], 9), item[0])):
        what = "stacked gate" if role == "stacked" else role
        line = (f"  {what} ({', '.join(gate.get('entries', [])) or 'no entry'}): {gate.get('lane')} lane"
                f" on {gate.get('mac') or 'no Mac yet'}, running {ran_for(gate.get('began', 0), gate, at)}")
        if gate.get("waiting"):
            line += f"\n    waiting: {gate['waiting']}"
            if gate.get("waitingSince"): line += f", for {ago(gate['waitingSince'], at)}"
        for observation in gate.get("progress", []):
            if lane_progress.valid(observation, gate.get("began"), at):
                line += "\n    progress: " + lane_progress.words(observation)
        if timing := timing_words(gate): line += f"\n    timing: {timing}"
        if stuck(gate, at): line += f"\n    {stuck(gate, at)}"
        if gate.get("log"): line += f"\n    log: {gate['log']}"
        lines.append(line)
    failure = state.get("failure")
    if isinstance(failure, dict):
        line = (f"  failed gate ({', '.join(failure.get('entries', [])) or 'no entry'}): {failure.get('lane')} lane "
                f"failed; {failure_words(failure, at, timed=True)}")
        if failure.get("log"): line += f"\n    log: {failure['log']}"
        if failure.get("rerunLog"): line += f"\n    rerun log: {failure['rerunLog']}"
        lines.append(line)
    if state.get("waiting"):
        lines.append(f"  waiting for {state['waiting']}"
                     + (f", for {ago(state['waitingSince'], at)}" if state.get("waitingSince") else ""))
        lines += [f"    held by {holder_line(holder, at)}" for holder in state.get("holders") or [] if isinstance(holder, dict)]
        if state.get("catchingUp"): lines.append(f"    {CATCHING_UP_WORDS}")
    return lines


def failure_words(failure, at=None, timed=False):
    """What the worker does with a gate that failed (Worker.rerun), by the round's account: reading its failure, its
    failed tests waiting to rerun alone, or the rerun that runs, which of how many, and what it waits for; with timed,
    how long it has run. A gate that failed is never said to have not started (vocaro/queuekeeper#41)."""
    tests = failure.get("tests")
    if failure.get("tracing") and isinstance(tests, list):
        said = (f"checking whether origin/main fails {', '.join(tests)} too, by running only that there"
                if len(failure.get("entries") or []) == 1 else
                f"finding the entry that breaks {', '.join(tests)}, by running only that on parts of the batch")
        if timed and isinstance(failure.get("began"), (int, float)): said += f", running {ago(failure['began'], at)}"
        return said + (f"; waiting: {failure['waiting']}" if failure.get("waiting") else "")
    if not isinstance(tests, list): return "the worker reads its failure to tell a flake from a real one"
    if not failure.get("test"):
        return (f"{len(tests)} failed test{'' if len(tests) == 1 else 's'}, {', '.join(tests)}, to rerun alone up to "
                f"{failure.get('reruns')} times, which wait to start")
    said = f"rerunning {failure['test']} alone, rerun {failure.get('attempt')} of {failure.get('reruns')}"
    if len(tests) > 1: said += f", test {failure.get('number')} of {len(tests)}"
    if timed and isinstance(failure.get("began"), (int, float)): said += f", running {ago(failure['began'], at)}"
    if failure.get("waiting"): said += f"; waiting: {failure['waiting']}"
    return said


def rerun_waits(state):
    """state, the round's account, with what a running rerun of a failed test waits for (failure_words), as its
    admission writes it to the wait record the worker named for it (Worker.rerun_each, lane_wait)."""
    failure = (state or {}).get("failure")
    if isinstance(failure, dict) and failure.get("waitRecord"):
        try: failure["waiting"] = lane_wait.words(lane_wait.current(failure["waitRecord"], failure.get("began")))
        except Exception: failure["waiting"] = None  # noqa: BLE001
    return state


def holder_line(holder, at=None):
    """One holder of the shared checkout as described_holders recorded it, in words: what it is, its PID and how long
    it has run."""
    if holder.get("more"): return f"{holder['more']} more"
    since = holder.get("since")
    return f"{holder.get('what')}, PID {holder.get('pid')}" + \
        (f", running {ago(since, at)}" if isinstance(since, (int, float)) else "")


def checkout_holder(process, how, path):
    """What process, which runs from the shared checkout by how and path (disk.runners), is, in words: the queue worker
    of the project it serves, a build through the Apple plugin's wrapper, a `qk` command, or else its program and what
    ties it there. On 2026-11-15 and 2026-11-17 the worker's log named such holders only by PID and an argument, and
    `qk queue status` not at all (vocaro/queuekeeper#159)."""
    worker = WORKER_OF.search(process.args)
    if worker: return f"the queue worker for {Path(worker.group(1)).name}"
    shimmed = SHIMMED.search(process.args)
    if shimmed: return f"a lane's {shimmed.group(1)} through the Apple plugin's wrapper"
    command = QK_COMMAND.search(process.args)
    if command: return f"a `qk {command.group(1)}` command"
    return f"{process.command or process.args.split(' ')[0] or 'a process'} ({how} {path})"


def started_at(pids, now=None):
    """{pid: when it started, as an epoch time} for each of pids that still runs, by ps's elapsed time."""
    if not pids: return {}
    try:
        listed = subprocess.run(["ps", "-o", "pid=,etime=", "-p", ",".join(str(pid) for pid in pids)],
                                capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError): return {}
    now, found = now or time.time(), {}
    for line in listed.splitlines():
        pid, _, etime = line.strip().partition(" ")
        seconds = offload_host.elapsed(etime.strip())
        if pid.isdigit() and seconds != float("inf"): found[int(pid)] = now - seconds
    return found


def described_holders(users):
    """What the round's account records of the processes that hold the shared checkout (Worker.stays), the first
    SHOWN_USERS of them: [{"pid", "what", "since"}], and {"more": N} for the rest."""
    shown = users[:SHOWN_USERS]
    since = started_at([process.pid for process, _, _ in shown])
    found = [{"pid": process.pid, "what": checkout_holder(process, how, path), "since": since.get(process.pid)}
             for process, how, path in shown]
    return found + ([{"more": len(users) - SHOWN_USERS}] if len(users) > SHOWN_USERS else [])


def changed_paths(checkout):
    """The checkout's changed and untracked paths, as `git status --porcelain` lines, but for the sessions' worktrees
    under its SESSION_WORKTREES. A worktree there is a session's own, which a fast-forward of the checkout never
    touches, and one whose folder is not ignored would otherwise be an untracked path that holds the checkout back as
    long as any session runs (vocaro/queuekeeper#159). Git does not descend into a nested worktree, and names a folder
    that holds only such worktrees as one untracked folder, so those are listed path by path and then dropped."""
    listed = git(checkout, "status", "--porcelain", "--untracked-files=normal", check=True).stdout.splitlines()
    if not any(line.startswith("?? ") and (SESSION_WORKTREES + "/").startswith(line[3:].rstrip("/") + "/")
               for line in listed):
        return listed
    listed = git(checkout, "status", "--porcelain", "--untracked-files=all", check=True).stdout.splitlines()
    return [line for line in listed
            if not (line.startswith("?? ") and (line[3:].rstrip("/") + "/").startswith(SESSION_WORKTREES + "/"))]


def left_words(record, at=None):
    """The shared checkout follow left behind origin/main, by its record (Queue.left_behind), in words: where it is, how
    many commits behind, for how long, over how many landings, and why: for uncommitted changes, which paths."""
    behind = record.get("behind")
    far = f"{behind} commit{'' if behind == 1 else 's'} behind origin/main" if isinstance(behind, int) else \
        "behind origin/main by a count that could not be read"
    since, landings = record.get("since"), record.get("landings") or 0
    when = (f", left as it is for {ago(since, at)}" if isinstance(since, (int, float)) else "") + \
        (f" over {landings} landing{'' if landings == 1 else 's'}" if landings else "")
    if record.get("cause") == "changes":
        paths, changed = record.get("paths") or [], record.get("changed") or 0
        why = (f"it has {changed} uncommitted changed or untracked path{'' if changed == 1 else 's'}: "
               + ", ".join(paths) + (f", and {changed - len(paths)} more" if changed > len(paths) else "")) \
            if changed else "the uncommitted changes that held it are gone"
    else: why = record.get("reason") or "for a reason not recorded"
    which = "main checkout" if record.get("cause") == "unfollowed" else "shared checkout"
    return f"the {which} {record.get('checkout')} is {far}{when}: {why}"


def left_next(record):
    """What a person does about the shared checkout left behind, by its record's cause (left_words)."""
    checkout, cause = record.get("checkout"), record.get("cause")
    if cause == "changes" and not record.get("changed"):
        return f"nothing: the next landing moves it, and `git -C {checkout} merge --ff-only origin/main` does now"
    if cause == "changes":
        return (f"commit the changes on a branch in a worktree and land them through the queue, or restore them "
                f"(`git -C {checkout} restore -- PATH`, and delete untracked files); then the next landing "
                f"fast-forwards it, and `git -C {checkout} merge --ff-only origin/main` does now")
    if cause == "branch":
        return (f"land its work through the queue and switch it back to main (`git -C {checkout} switch main`); the "
                "next landing then fast-forwards it")
    if cause == "commits":
        return "land those commits through the queue from a branch; the next landing then moves it past them"
    if cause == "unfollowed":
        return (f"`git -C {checkout} merge --ff-only origin/main` moves it now; to have each landing fast-forward it, "
                'drop `"followLandings": false` from queuekeeper.json\'s queue and land that through the queue')
    if cause in LEFT_BY_ITSELF:
        return ("nothing: the worker tries again while nothing waits and at each landing, so it follows once those "
                "runs end")
    return "settle what the reason names; the next landing tries again"


def snapshot(root, recent=5):
    """The queue's state as `qk queue status --json` prints it, which the visibility features read too:
    the worker, any hold, the round's account, the entries waiting, the last recent settled, the
    IDs of those landed ungated, whether the queue is idle (status's --idle), and who closed it to new entries and
    why, or None while it is open (Queue.closed)."""
    return reading(root, recent)[0]


def reading(root, recent=5):
    """(snapshot, the entries landed ungated that no gate on main has covered since)."""
    queue = Queue(root)
    entries = queue.all()
    waiting = [entry for entry in entries if entry["state"] in WAITING]
    done = sorted((entry for entry in entries if entry["state"] not in WAITING),
                  key=lambda entry: entry.get("settled", 0))[-recent:]
    working, why = queue.working(), queue.held()
    queue.lapse()
    # Shown until a gate on main passes over it, however long ago it landed.
    ungated = [entry for entry in entries if entry["state"] == LANDED and entry.get("ungated")
               and not covered(root, entry, entries)]
    # A worker that stopped leaves no round: what it wrote is not the queue's state.
    current = rerun_waits(queue.round_state()) if working else None
    from . import run_progress
    if current and (sleep := run_progress.slept_since(current.get("asleep"))): current["sleptSeconds"] = round(sleep)
    for gate in (current or {}).get("gates", {}).values():
        if "progress" in gate:
            gate["progress"] = [record for record in gate["progress"] if lane_progress.valid(record, gate.get("began"))]
        if isinstance(gate.get("began"), (int, float)): gate["runningSeconds"] = round(time.time() - gate["began"])
        if sleep := run_progress.slept_since(gate.get("asleep")): gate["sleptSeconds"] = round(sleep)
        if remaining := remaining_work(gate): gate["remainingWorkSeconds"] = remaining
        if stuck(gate): gate["stuck"] = stuck(gate)
    # Idle is no live worker and nothing queued, testing or passed (vocaro/queuekeeper#21). A worker between rounds
    # with nothing waiting is not idle: what ends it ends whatever it starts next. A held queue with entries waiting is
    # not idle either. The worker's lock is a flock, so a dead worker's lock file holds nothing and counts as none.
    # A worker that has settled every entry and only waits to move the shared checkout (Worker.catch_up, which its
    # round's account marks catchingUp) is idle too: no entry waits or tests and no push is pending, and the waiting
    # can last as long as another project's run from that checkout (vocaro/queuekeeper#285).
    state = {"schemaVersion": 1, "worker": working, "held": why,
             "recovery": recovery.in_project(
                 recovery.for_queue(recovery.read_hold(queue.hold_file, why), working=working, waiting=waiting), root),
             # In the order the worker takes them (queue_order), which every list of them shows.
             "round": current, "waiting": round_order(waiting), "recent": done,
             "ungated": [entry["id"] for entry in ungated],
             "idle": not waiting and (not working or bool((current or {}).get("catchingUp"))),
             # Apart from a hold: a closed queue works on what it has, and is idle once that is done (#32).
             "closed": queue.closed(),
             # The shared checkout follow left behind origin/main, and why, or None (vocaro/queuekeeper#357).
             "sharedCheckout": queue.left_behind(),
             # The lanes main's queue.postflight starts after each landing, and how each last ran (#500).
             "postflight": postflight_snapshot(queue)}
    if waiting:
        found = landing_estimates(queue, root, current if working and not why else None, waiting)
        for entry in waiting: entry["landingEstimate"] = found.get(entry["id"]) or landing_estimate.unknown(
            "the queue is held" if why else "no worker runs" if not working else "the entry is in no round ahead")
        # What landing_estimates did not make, for the journal: the estimate it shows is its reason (#467).
        journal_estimates(queue, {entry["id"]: entry["landingEstimate"] for entry in waiting if entry["id"] not in found})
    # The one command the session at root runs next (agent_results.queue_next_action).
    from . import agent_results
    state["nextAction"] = agent_results.queue_next_action(queue, root, state)
    state["actionableOutcomes"] = agent_results.actionable_outcomes(
        entries, recovery.read_hold(queue.hold_file, why), root)
    return state, ungated


def postflight_snapshot(queue):
    """postflight.snapshot for queue, by main's queue.postflight; None when it names none and none ran."""
    try: names = postflight.configured(config_at(queue.main_checkout, MAIN))
    except Exception: names = []  # noqa: BLE001 - a reading never fails the status that asks
    try: return postflight.snapshot(queue.directory, names)
    except Exception: return None  # noqa: BLE001


def landing_estimates(queue, root, state, waiting, at=None):
    """{entry ID: landing estimate} for waiting, by the round's account state (None with no worker or a hold) and the
    passing rounds the journal times (landing_estimate.estimates). A round ahead is planned on main's configuration,
    by the paths each entry's own commits change. Nothing here may fail the status that asks: an estimate it cannot
    make says why."""
    if state is None: return {}
    try:
        journaled = events.read(queue.directory, kinds=(landing_estimate.KIND, landing_estimate.ESTIMATE))
        found = landing_estimate.samples(journaled)
        try: config = config_at(queue.main_checkout, MAIN)
        except Exception: config = None  # noqa: BLE001 - no configuration gives no round ahead a workload
        paths = {}
        def paths_of(entry):
            if entry["id"] not in paths:
                commits = entry.get("commits") or []
                paths[entry["id"]] = set(git_paths(queue.main_checkout, "log", "--no-walk", "--format=", "--name-only",
                                                   "--no-renames", *commits)) if commits else set()
            return paths[entry["id"]]
        def changed(batch): return sorted(set().union(*(paths_of(entry) for entry in batch)))
        def kind_of(batch, alone, left):
            if config is None: return "code", batch
            if alone and batch[0].get("noGate"): return "ungated", batch
            if not alone:
                docs = docs_first(left, config, paths_of)
                ids = {entry["id"] for entry in docs}
                if docs and any(entry["id"] not in ids for entry in batch): return "docs", docs
                code = without_docs(batch, config, paths_of)
                if code and len(code) < len(batch): batch = code
            return ("docs" if docs_lanes(config, changed(batch)) else "code"), batch
        def workload_of(kind, batch):
            if config is None: return None
            if kind == "ungated": return landing_estimate.workload(config, ungated_lanes(config))["id"]
            if kind == "docs": return landing_estimate.workload(config, docs_lanes(config, changed(batch)))["id"]
            lanes = lanes_of(config, changed(batch))
            return landing_estimate.workload(config, lanes, group_members(config, lanes, changed(batch)))["id"]
        try: marks = lane_timing.stale_marks(git_state.project_name(root, config or {}))
        except Exception: marks = {}  # noqa: BLE001 - unreadable marks leave every round in
        made = landing_estimate.estimates(state, waiting, found, workload_of, kind_of, at, marks)
    except Exception as error:  # noqa: BLE001 - an estimate never fails the status that shows it
        made = {entry["id"]: landing_estimate.unknown(f"the estimate could not be made: {error}") for entry in waiting}
        journaled = None
    journal_estimates(queue, made, at, journaled)
    return made


def journal_estimates(queue, made, at=None, journaled=None):
    """Write an `entry.estimated` event (landing_estimate.record) for each of made, {entry ID: estimate} just shown,
    that is the first of its entry or has moved since the entry's last (landing_estimate.moved), so that the journal
    holds each estimate shown without a line for every heartbeat; `qk queue estimates` compares them with the landings.
    journaled is the journal's events when the caller has read them, else they are read here. Nothing here may change or
    stop the queue or the status that shows the estimate: a journal that cannot be read or written says nothing."""
    try:
        if not made: return
        at = time.time() if at is None else at
        if journaled is None: journaled = events.read(queue.directory, kinds=(landing_estimate.ESTIMATE,))
        last = {event["entry"]: event for event in journaled if landing_estimate.shown(event)}
        for identifier, estimate in made.items():
            if landing_estimate.moved(last.get(identifier), estimate, at):
                events.emit(queue.directory, landing_estimate.ESTIMATE, entry=identifier,
                            **landing_estimate.record(estimate))
    except Exception: pass  # noqa: BLE001 - the journal explains the queue and never stops it


def status(root, as_json=False, recent=5, idle=False):
    """Print the queue's state, in words or as JSON. Its exit status is 0, or with idle, 0 only when the queue is
    idle (reading) and BUSY otherwise, so that a script can ask whether ending the worker would end a gate
    (vocaro/queuekeeper#21) or maintenance can begin (vocaro/queuekeeper#285)."""
    state, ungated = reading(root, recent)
    result = 0 if not idle or state["idle"] else resources.BUSY
    if reason := offload_host.farm_pause_reason():
        state["farmPause"] = reason
        if not as_json: print(reason)
    if as_json:
        print(json.dumps(state, indent=2))
        return result
    working, why, current, waiting, done = (state[key] for key in ("worker", "held", "round", "waiting", "recent"))
    print(f"worker: {'running' if working else 'none'}" + (f"; held {why}" if why else ""))
    if state["closed"]:
        print(f"{closed_words(state['closed'])}; entries already in it finish, {lapse_words(state['closed'])}, and "
              "`qk queue reopen` takes new ones sooner")
    if waiting and not working and not why: print("waiting with no worker: `qk queue resume` starts one")
    if state["sharedCheckout"]:
        print(state["sharedCheckout"]["words"])
        print(f"  next: {state['sharedCheckout']['next']}")
    for line in postflight.words(state["postflight"]): print(line)
    for line in round_lines(current or {}): print(line)
    for entry in ungated:
        print(f"ungated on main: {entry['id']} landed {entry['landedAs'][:12]} without the gate, which the next gate "
              "on main covers")
    for entry in waiting + done:
        print(describe(entry))
        if entry["state"] == QUEUED and entry.get("front") and entry.get("noGate"):
            line = ahead_of_round(current or {})
            if line: print(f"         {line}")
        if working and not why and isinstance(entry.get("landingEstimate"), dict):
            print(f"         {landing_estimate.words(entry['landingEstimate'])}")
    return result


def ahead_of_round(state, at=None):
    """What an entry qk land --front --no-gate put first waits for, by the round's account (round_lines), or None
    between rounds: the gates that run, which finish first, or else the round whose gates wait to start, which the
    worker stops within REMOVAL_POLL seconds (Worker.first_ungated, vocaro/queuekeeper#26). A stacked gate holds up no
    landing."""
    gates = [gate for role, gate in (state.get("gates") or {}).items() if role != "stacked"]
    running = [gate for gate in gates if not gate.get("waiting")]
    if running:
        return "; ".join(f"waits for the running gate of {', '.join(gate.get('entries', [])) or 'no entry'}, which "
                         f"has run {ran_for(gate.get('began', 0), gate, at)}" for gate in running)
    if gates:
        return (f"lands ahead of the round of {', '.join(state.get('entries', [])) or 'no entry'}, whose gate waits to "
                f"start: the worker stops it within about {REMOVAL_POLL:g}s")
    return None


def situation(queue, entry, state, at=None):
    """Where entry, still waiting, stands by the round's account (round_lines), as (what makes it this situation and
    no other, the words that follow its ID). state is the round's account, or None when no worker runs. The first
    leaves out times and counts that change while nothing else does, so that a wait says a situation once (Follow)."""
    marker = entry.get("publishing")
    if marker and (marker.get("unanswered") or state is None):
        return (PUBLICATION_UNVERIFIED,), unverified_said(marker)
    if marker: return ("pushing",), f"is being pushed as {marker['attempts'][-1]['head'][:12]}"
    if entry["state"] == PASSED: return ("passed",), "passed its gate and waits for the push"
    if state is None: return ("no worker",), f"is {entry['state']}, and no worker runs yet: the wait starts one"
    identifier, name = entry["id"], state.get("round")
    for role, gate in (state.get("gates") or {}).items():
        if identifier not in gate.get("entries", []): continue
        where = f"{gate.get('lane')} lane on {gate.get('mac') or 'no Mac yet'}"
        if gate.get("waiting"): where += f", waiting: {gate['waiting']}"
        if timing := timing_words(gate): where += f"; timing: {timing}"
        key = ("gate", name, role, gate.get("lane"), gate.get("mac"), gate.get("waitingKind") or bool(gate.get("waiting")),
               (gate.get("timing") or {}).get("state") if isinstance(gate.get("timing"), dict) else None)
        count = entries_word(len(gate.get("entries", [])))
        if role == "stacked": return key, f"gates stacked on round {name}'s batch, {count}: {where}"
        if role in ("older half", "newer half"):
            suspects = (state.get("bisect") or {}).get("suspects")
            return key, (f"had its batch halved after a failure: the {role} of round {name}, {count}"
                         + (f" of {suspects}" if suspects else "") + f": {where}")
        return key, f"is in round {name}, {count}, whose gate runs: {where}"
    failure = state.get("failure") if isinstance(state.get("failure"), dict) else {}
    if identifier in failure.get("entries", []):
        # A gate that failed is being weighed, which no line may call a gate that has not started (#41).
        waits = f"; the round waits for {state['waiting']}" if state.get("waiting") else ""
        log = failure.get("rerunLog") or failure.get("log")
        key = ("failure", name, failure.get("test"), failure.get("attempt"), isinstance(failure.get("tests"), list),
               bool(failure.get("waiting")), bool(waits))
        return key, (f"is in round {name}, {entries_word(len(failure['entries']))}, whose gate failed in its "
                     f"{failure.get('lane')} lane: {failure_words(failure)}{waits}" + (f"; see {log}" if log else ""))
    if identifier in state.get("entries", []):
        count, suspects = entries_word(len(state["entries"])), (state.get("bisect") or {}).get("suspects")
        waits = f"; the round waits for {state['waiting']}" if state.get("waiting") else ""
        said = (f"had its batch halved after a failure: the older half of round {name}, {count} of {suspects}"
                if suspects else f"is in round {name}, {count}")
        return ("round", name, bool(suspects), bool(waits)), f"{said}, whose gate has not started{waits}"
    if entry["state"] == QUEUED and entry.get("front") and entry.get("noGate"):
        ahead = ahead_of_round(state, at)
        if ahead: return ("ahead", name, bool(state.get("gates"))), ahead
    ahead = [other for other in state.get("entries", []) if (queue.read(other) or {}).get("state") in WAITING]
    if name and ahead:
        return (("behind", name, tuple(ahead)),
                f"waits behind round {name} ({', '.join(ahead)}), which has run {ran_for(state.get('started', 0), state, at)}")
    return ("between", entry["state"]), f"is {entry['state']}, and the worker is between rounds"


def remaining_work(gate):
    """Estimate only the current lane's work, once it is running on this Mac."""
    timing = gate.get("timing")
    if gate.get("mac") == HERE_MAC and not gate.get("waiting") and isinstance(timing, dict) \
            and timing.get("lane") == gate.get("lane"):
        return lane_timing.remaining_work(timing)
    return None


def timing_words(gate):
    """What a running gate's live timing record (lane_timing.live) says about its baseline or a warning."""
    timing = gate.get("timing")
    if not isinstance(timing, dict): return None
    if timing.get("state") == "baseline":
        baseline = lane_timing.baseline_words(timing)
        if baseline and (remaining := remaining_work(gate)):
            span = lane_timing.range_words(remaining["low"], remaining["high"], " to ")
            if lane_timing.minutes(remaining["low"]) < 1 <= lane_timing.minutes(remaining["high"]):
                span = f"up to {lane_timing.estimate_words(remaining['high'])}"
            return f"{baseline}; roughly {span} of lane work left"
        return baseline
    if not isinstance(timing.get("words"), str): return None
    return ("failed: " if timing.get("state") == "failed" else "warning: ") + timing["words"]


def round_facts(state, identifier, at=None):
    """What `qk queue status` says of the round an entry waits on (round_lines), on one line: the round, and the
    gates that hold the entry, or every gate when it is in none of them; no log path, which status names."""
    gates = (state or {}).get("gates") or {}
    own = {role: gate for role, gate in gates.items() if identifier in gate.get("entries", [])}
    lines = round_lines({**(state or {}), "gates": own or gates}, at)
    parts = [part.strip() for line in lines for part in line.splitlines()
             if not part.strip().startswith(("log: ", "rerun log: "))]
    return "; ".join(parts)


class Follow:
    """What `qk land --wait` and `qk queue wait` print of an entry while it waits (vocaro/queuekeeper#41): a line
    each time its situation changes, never the same situation twice, and, after HEARTBEAT seconds with no line, a
    heartbeat that says what it still waits for, with the facts `qk queue status` shows of its round. With unqueued,
    a commit that waits for the entry before it can be queued (Unqueued), each line says first that it is not."""
    def __init__(self, identifier, clock=time.monotonic, unqueued=None):
        self.identifier, self.clock, self.unqueued = identifier, clock, unqueued
        self.said, self.last = set(), clock()

    def look(self, queue, entry, state, at=None):
        """The line to print now for entry, or None."""
        key, words = situation(queue, entry, state, at)
        words = f"{self.identifier} {words}" if self.unqueued is None else \
            f"{self.unqueued} is not queued; it waits for {self.identifier}, which {words}"
        now = self.clock()
        if key not in self.said:
            self.said.add(key)
            self.last = now
            return words
        if now - self.last < HEARTBEAT: return None
        self.last = now
        facts = round_facts(state, self.identifier, at) if state else ""
        return f"heartbeat: {words}" + (f"; {facts}" if facts else "")


# A line of a check's output that names what it found by PATH:LINE:, as qk docs check's and a preflight lane's do
# (Worker.main_fails).
FINDING = re.compile(r"^\S+:\d+:")


def refused_modules(line):
    """The test modules a refusal of qk unittest's names (parallel.refusals), by file name, whatever checkout it
    was printed in."""
    said = line.removeprefix("queuekeeper unittest: ")
    for ending in (" must import ", " does not parse "):
        if ending in said: return set(said.split(ending, 1)[0].split(", "))
    return set()


def refusal_key(line):
    """A refusal of qk unittest's without the directories its paths name, so that the same refusal printed in two
    checkouts, as a bisect's two halves print it, is one (Worker.older)."""
    return re.sub(r"\S*/", "", line)


def patch_of(root, entry):
    """The stable patch ID of the change entry's commits make together, which a rebase keeps, or None when they cannot
    be read."""
    commits = entry.get("commits") or []
    if not commits or not entry.get("tip"): return None
    diff = git(root, "diff", "--no-color", "--no-ext-diff", "--no-textconv", f"{commits[0]}^", entry["tip"])
    if diff.returncode or not diff.stdout: return None
    done = subprocess.run(["git", "-C", str(root), "patch-id", "--stable"], input=diff.stdout, capture_output=True,
                          text=True, env=environment(), timeout=GIT_TIMEOUT)
    return done.stdout.split()[0] if done.returncode == 0 and done.stdout.split() else None


def gate_logs(queue, lanes, working):
    """The logs of the newest DOCTOR_LOGS gates of lanes, qk unittest lanes, newest first, back to the last that gave
    a verdict, OK or FAILED: [(name, the refusal it printed or None, its qk unittest verdict or None)]. Leave out
    gates still running and stacked gates whose last lane no Mac admitted."""
    running = {gate.get("log") for gate in (queue.round_state() or {}).get("gates", {}).values()} if working else set()
    logs = []
    for lane in lanes:
        for path in queue.logs.glob(f"*-{lane}.log"):
            if str(path) in running: continue
            with contextlib.suppress(OSError): logs.append((path.stat().st_mtime, path.name, path))
    found = []
    for _, name, path in sorted(logs, reverse=True):
        if len(found) == DOCTOR_LOGS: break
        said = path.read_text(errors="replace")
        if said.endswith(STACK_ADMISSION_DECLINED + "\n"): continue
        summaries = UNITTEST_SUMMARY.findall(said)
        if summaries and "UNMEASURED: " not in summaries[-1]: break
        refused = REFUSAL.findall(said)
        found.append((name, refused[-1] if refused else None, summaries[-1] if summaries else None))
    return found


def launcher_words(loads, agent="the signed launcher"):
    """What Queue.launcher_loads found, said for `qk queue launcher-plist` and `qk queue doctor`."""
    if loads["how"] == "pinned": return f"{agent} starts the worker from {loads['toolkit']}, pinned by --toolkit-root"
    if loads["how"] == "copy":
        return f"{agent} starts the worker from the queue's copy of the toolkit at {loads['toolkit']}"
    if loads["how"] == "shared": return f"{agent} starts the worker from {loads['toolkit']}, since {loads['why']}"
    return f"what {agent} starts the worker from is unknown: {loads['why']}"


def launcher_hints(root):
    """A note of the toolkit this repository's installed signed launcher starts the worker from, or none: with no
    launcher installed, off macOS, or when the queue cannot be read, as a note never fails the doctor."""
    if sys.platform != "darwin": return []
    try: loads = Queue(root).launcher_loads()
    except Exception: return []  # noqa: BLE001 - a note never fails the doctor
    return [launcher_words(loads)] if loads else []


def launcher_health(root):
    """Read this queue's login recovery setup, even when its worker runs. An absent opt-in is a note; a broken
    installed agent is a finding. launchctl print checks registration without starting or stopping the agent.
    A registered on-demand agent need not have a running PID while its queue is idle."""
    if sys.platform != "darwin": return None
    queue = Queue(root)
    path, label = queue.launcher_file(), queue.launcher_label()
    service = f"gui/{os.getuid()}/{label}"
    guide = "the user guide's signed queue launcher setup"

    def result(status, message, remedy=None):
        return {"status": status, "message": message, "remedy": remedy}

    def invalid(message):
        return result("invalid", message, f"follow {guide} to replace {path}; close the queue and wait for "
                      "`qk queue status --idle` before booting out an existing agent")

    try: agent = plistlib.loads(path.read_bytes())
    except FileNotFoundError:
        return result("not-installed", "automatic login recovery is not installed for this repository; "
                      f"follow {guide} to install its signed LaunchAgent")
    except (OSError, ValueError) as error:
        return invalid(f"the signed launcher's plist at {path} could not be read: {error}")
    if not isinstance(agent, dict): return invalid(f"the signed launcher's plist at {path} is not a dictionary")
    if agent.get("Label") != label:
        return invalid(f"the signed launcher's plist at {path} names another service")
    if agent.get("WorkingDirectory") != str(queue.main_checkout):
        return invalid(f"the signed launcher's plist at {path} names another working directory")
    interval = agent.get("StartInterval")
    if agent.get("RunAtLoad") is not True or type(interval) is not int or not 0 < interval <= LAUNCHER_INTERVAL:
        return invalid(f"the signed launcher at {path} does not check at login and at least every {LAUNCHER_INTERVAL}s")
    arguments = agent.get("ProgramArguments")
    if (not isinstance(arguments, list) or len(arguments) < 7
            or not all(isinstance(word, str) for word in arguments) or arguments[2] != "-c"
            or not (arguments[3].startswith(LAUNCHER_FIRST_LINE) or arguments[3].endswith(WORKER_SCRIPT))
            or arguments[-2:] != [str(queue.main_checkout), "--if-waiting"]):
        return invalid(f"the signed launcher's command at {path} does not name an idle-safe worker")
    if not Path(arguments[1]).is_file():
        return invalid(f"the signed launcher's Python interpreter is missing: {arguments[1]}")
    executable = Path(arguments[0])
    if (executable.name != LAUNCHER_PROGRAM or executable.parent.name != "MacOS"
            or executable.parent.parent.name != "Contents" or not executable.is_file()):
        return invalid(f"the signed launcher's executable is missing or misplaced: {executable}")
    associations = agent.get("AssociatedBundleIdentifiers")
    if not isinstance(associations, list) or LAUNCHER_BUNDLE not in associations:
        return invalid(f"the signed launcher at {path} has no association with its app")
    app = executable.parent.parent.parent
    if not signed_launcher(app):
        return invalid(f"the signed launcher app at {app} could not be verified with an Apple signing identity")
    try:
        registered = subprocess.run([LAUNCHCTL, "print", service], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        return result("unknown", f"the signed launcher's registration could not be checked: {error}",
                      f"check with {shlex.join([LAUNCHCTL, 'print', service])}")
    if registered.returncode:
        # A failed lookup can also mean that this session has no GUI domain. Say what the lookup establishes,
        # rather than treating every failure as proof that somebody unloaded an otherwise valid agent.
        said = registered.stderr.strip() or f"launchctl exited {registered.returncode}"
        return result("unavailable", f"launchd could not find this queue's signed launcher in {service}: {said}",
                      f"from the account's logged-in GUI session, run "
                      f"{shlex.join([LAUNCHCTL, 'bootstrap', f'gui/{os.getuid()}', str(path)])}; "
                      "if the service is disabled, enable it first with "
                      f"{shlex.join([LAUNCHCTL, 'enable', service])}")
    try:
        disabled = subprocess.run([LAUNCHCTL, "print-disabled", f"gui/{os.getuid()}"],
                                  capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        return result("unknown", f"the signed launcher's disabled override could not be checked: {error}",
                      f"check with {shlex.join([LAUNCHCTL, 'print-disabled', f'gui/{os.getuid()}'])}")
    if disabled.returncode:
        return result("unknown", "launchd could not report whether this queue's launcher is disabled: "
                      + (disabled.stderr.strip() or f"launchctl exited {disabled.returncode}"),
                      f"check with {shlex.join([LAUNCHCTL, 'print-disabled', f'gui/{os.getuid()}'])}")
    if re.search(r'"' + re.escape(label) + r'"\s*=>\s*true\b', disabled.stdout):
        return result("disabled", "automatic login recovery is disabled in launchd for this repository",
                      f"enable it with {shlex.join([LAUNCHCTL, 'enable', service])}")
    return result("registered", f"automatic login recovery is registered with launchd; it checks at login "
                  f"and every {interval}s, including when no session follows the queue")


def doctor(root, as_json=False):
    """`qk queue doctor`: report queue, admission, and host findings. 0 when healthy, 1 when it finds anything. A
    repository with a signed launcher installed gets a note of the toolkit it starts the worker from."""
    findings, waiting, working = diagnose(root)
    holding = checkout_hints(root) if working else []
    hints = admission_hints(root) + holding if working else []
    left, left_notes = left_findings(root, named=bool(holding))
    findings, hints = findings + left, hints + left_notes
    launcher = launcher_health(root)
    if launcher:
        if launcher["status"] in ("not-installed", "registered"):
            hints.append(launcher["message"])
        else:
            findings.append({"signal": "launcher", "diagnosis": launcher["message"], "remedy": launcher["remedy"]})
    hints += launcher_hints(root) + screen_hints(root) + width_hints(root)
    held_back, wait_notes = idle_waits(root) if working else ([], [])
    quiet, quiet_notes = quiet_findings({lane_wait.host_of(finding["mac"]) for finding in held_back})
    short, memory_notes = memory_findings()
    findings, hints = findings + held_back + quiet + short, hints + wait_notes + quiet_notes + memory_notes
    if as_json:
        print(json.dumps({"healthy": not findings, "waiting": len(waiting), "worker": working, "findings": findings,
                          "hints": hints, "launcher": launcher}, indent=2))
        return 1 if findings else 0
    if not findings:
        print(f"qk queue doctor: healthy: {entries_word(len(waiting))} waiting, worker "
              f"{'running' if working else 'not needed'}, and no gate since the last verdict ran nothing")
        for hint in hints: print(f"note: {hint}")
        return 0
    print(f"qk queue doctor: {len(findings)} finding{'' if len(findings) == 1 else 's'}, and it changed nothing:")
    for finding in findings:
        print(f"{finding['signal']}: {finding['diagnosis']}\n  next: {finding['remedy']}")
    for hint in hints: print(f"note: {hint}")
    return 1


def width_hints(root, config=None):
    """Notes for `qk queue doctor`: one for each lane whose declared width, or wholeHost, is well off what this Mac's
    recent counted runs of it used, with the width that would do, in place of wholeHost for a whole-host lane
    (lane_width, vocaro/queuekeeper#494). A suggestion only: nothing here changes a lane."""
    try:
        config = config if config is not None else configuration.load(root)
        return lane_width.notes(config["name"], config.get("lanes", {}), resources.limits()["slotsMax"][0])
    except Exception: return []  # noqa: BLE001 - a note never fails the doctor


def screen_hints(root, config=None, at=None):
    """Notes for `qk queue doctor`: one for each lane that a locked screen voided SCREEN_HINT_RUNS times or more in the
    last SCREEN_HINT_DAYS days (the journal's gate.screen-locked events), which main's configuration still leaves
    without an "unlockedScreen" of either kind: the lane is not placed on a Mac whose screen reads unlocked, so it
    runs behind locks and the queue retries it, where "unlockedScreen": true would have it wait for a Mac that is
    unlocked, and "false" says its tests measure behind a lock (vocaro/queuekeeper#383). A suggestion only: the
    owner knows whether the lane's tests need the screen."""
    at = time.time() if at is None else at
    try:
        found = events.read(Queue(root).directory, at - SCREEN_HINT_DAYS * 86400, ("gate.screen-locked",))
        lanes = (config if config is not None else configuration.load(root)).get("lanes", {})
    except Exception: return []  # noqa: BLE001 - a note never fails the doctor
    counts = collections.Counter(event["lane"] for event in found if isinstance(event.get("lane"), str))
    return [f"{lane} ended unmeasured behind a locked screen {count} times in the last {SCREEN_HINT_DAYS} days and does "
            "not say \"unlockedScreen\": if its tests need an unlocked screen, declare \"unlockedScreen\": true on it "
            "(and on each group that runs it) so that it waits for a Mac whose screen reads unlocked, as a lane that "
            "says so does, instead of being run behind a lock and retried; if they measure behind a lock, declare "
            "\"unlockedScreen\": false"
            for lane, count in sorted(counts.items())
            if count >= SCREEN_HINT_RUNS and isinstance(lanes.get(lane), dict) and "unlockedScreen" not in lanes[lane]]


def health_of(host):
    """offload_host.host_health's reading of host, another Mac, or with host None of this Mac; None when it cannot be
    read, as from another Mac that cannot be reached or whose toolkit predates the reading."""
    if not host: return offload_host.host_health()
    try: return remote.reading_there(host, health=True)[0].get("health")
    except remote.Unavailable: return None


def memory_findings(read=None):
    """(findings, notes): a finding for each Mac, this one and each of the farm's that take work now, that is short of
    memory (host_health.assessed), naming its largest processes and how the owner frees them; a note for a Mac whose
    reading could not be made. On 2026-11-15 another Mac's fseventsd held 34 of its 64 GB and swap was full, and a
    gate timed out there with no test failed. It changes nothing: stopping a process takes the owner's password."""
    read = read or health_of
    findings, notes = [], []
    try: hosts = farm.destinations()
    except ValueError: hosts = ()
    for mac, asked in ((lane_wait.HERE, None), *((lane_wait.farm_mac(host), host) for host in hosts)):
        try: reading = read(asked)
        except Exception: reading = None  # noqa: BLE001 - a reading never fails the doctor
        if reading is None:
            notes.append(f"whether {mac} is short of memory is unknown, as its processes could not be read there")
            continue
        found = host_health.assessed(reading, mac)
        if found:
            findings.append({"signal": "short of memory", "diagnosis": found[0], "remedy": found[1], "mac": mac,
                             "largest": (reading.get("largest") or [])[:host_health.NAMED]})
    return findings, notes


def admission_hints(root, at=None):
    """Where to look next for each running gate that waits for admission, from the round's account (GateWatch): a
    pointer to `qk admissions now`, which shows who holds and who waits on each Mac. Doctor
    neither runs that report nor counts a wait as a finding: a gate waiting for admission is how a busy Mac looks."""
    try: state = Queue(root).round_state() or {}
    except Exception: return []  # noqa: BLE001 - a pointer never fails the doctor
    hints = []
    for role, gate in sorted((state.get("gates") or {}).items()):
        if not isinstance(gate, dict) or gate.get("waitingKind") != lane_wait.ADMISSION: continue
        since = gate.get("waitingSince")
        waited = f" {ago(since, at)}" if isinstance(since, (int, float)) else ""
        hints.append(f"the {role} gate's {gate.get('lane') or 'lane'} has waited{waited} for {gate.get('waiting')}; "
                     f"`{qk_said('admissions now', root)}` shows who holds and who waits for admission on each Mac")
    return hints


def checkout_hints(root, at=None):
    """A note, from the round's account, while the worker waits for the shared checkout to follow origin/main (catch_up):
    how long, and what holds it, in words (holder_line). Not a finding: the checkout follows by itself once they end."""
    try: state = Queue(root).round_state() or {}
    except Exception: return []  # noqa: BLE001 - a note never fails the doctor
    holders = [holder for holder in state.get("holders") or [] if isinstance(holder, dict)]
    if not holders or not state.get("waiting"): return []
    since = state.get("waitingSince")
    waited = f" {ago(since, at)}" if isinstance(since, (int, float)) else ""
    return [f"the worker has waited{waited} for {state['waiting']}; held by "
            + "; ".join(holder_line(holder, at) for holder in holders)]


def left_findings(root, named=False):
    """(findings, notes) for the shared checkout follow left behind origin/main (Queue.left_behind): a finding when a
    person must settle it, as for uncommitted changes in it, naming how far behind it is, why and what to do; a note
    when it follows by itself once the runs from it end, unless the worker's wait already names them (named,
    checkout_hints). Nothing when it is not behind (vocaro/queuekeeper#357)."""
    try: record = Queue(root).left_behind()
    except Exception: return [], []  # noqa: BLE001 - a reading never fails the doctor
    if not record: return [], []
    if record.get("cause") in LEFT_BY_ITSELF: return [], [] if named else [record["words"]]
    if record.get("cause") == "unfollowed": return [], [f"{record['words']}; next: {record['next']}"]
    return [{"signal": "shared checkout behind", "diagnosis": record["words"], "remedy": record["next"],
             "checkout": record.get("checkout"), "behind": record.get("behind"), "cause": record.get("cause"),
             "paths": record.get("paths") or []}], []


def idle_waits(root, at=None, busy=None, read=None):
    """(findings, notes) for each running gate that has waited IDLE_WAIT_SECONDS or more for admission on a Mac whose
    CPU busy share is under its limit (vocaro/queuekeeper#89): what it waits behind, in the waiter's own words, and each
    holder there, with its command, PID, hold time, CPU use and where its work comes from (its repository and
    worktree), so that the session that owns it can be found and asked. busy reads the Mac's busy share, as the gate's
    busy sampler does (busy_of); read reads its holders, as `qk admissions now` does (holders_on). A Mac at or above
    its limit is busy, and its wait no finding: a gate waiting for admission is how a busy Mac looks. One whose busy
    share or holders cannot be read is said to be unknown, never idle. It changes nothing."""
    busy, read, at = busy or busy_of, read or holders_on, time.time() if at is None else at
    try: state = Queue(root).round_state() or {}
    except Exception: return [], []  # noqa: BLE001 - a reading never fails the doctor
    findings, notes = [], []
    for role, gate in sorted((state.get("gates") or {}).items()):
        if not isinstance(gate, dict) or gate.get("waitingKind") != lane_wait.ADMISSION: continue
        since, mac = gate.get("waitingSince"), gate.get("waitingOn")
        if not isinstance(since, (int, float)) or at - since < IDLE_WAIT_SECONDS: continue
        host = lane_wait.host_of(mac)
        if mac != lane_wait.HERE and host is None: continue  # a record from before waitingOn names no Mac to read
        what = f"the {role} gate's {gate.get('lane') or 'lane'} has waited {ago(since, at)} for {gate.get('waiting')}"
        try: found = busy(host)
        except Exception: found = None  # noqa: BLE001
        if found is None:
            notes.append(f"{what}; whether {mac} has spare CPU is unknown, as its busy share could not be read")
            continue
        share, limit = found[0], found[1]
        if share >= limit: continue
        found = read(host)
        holders, why = found[:2]
        # What admission reclaimed there lately holds nothing now: named apart, never as a holder (vocaro/queuekeeper#23).
        reclaimed = found[2] if len(found) > 2 else []
        named = ("unknown: " + why if holders is None else "; ".join(map(holder_words, holders))
                 if holders else "none recorded, as admission's guard stood when read")
        freed = (f". Reclaimed lately, holding nothing now: {'; '.join(map(reclaimed_words, reclaimed))}"
                 if reclaimed else "")
        findings.append({
            "signal": "held back on a Mac with spare CPU",
            "diagnosis": f"{what}, while {mac} is {share:.0f}% busy, under its {limit:g}% limit: what holds admission "
                         f"there holds it back, not load. Holders: {named}{freed} (vocaro/queuekeeper#89)",
            **({"reclaimed": reclaimed} if reclaimed else {}),
            "remedy": "ask the session that owns each holder, found by its worktree, whether its run is still needed: "
                      f"stopping it is that session's to do; `{qk_said('admissions now', root)}` shows the same",
            "gate": role, "mac": mac, "waitingSince": since, "cpuBusy": share, "busyLimit": limit, "holders": holders})
    return findings, notes


def holders_on(host):
    """(the holders of admission on host, another Mac, or with host None on this Mac, as `qk admissions now` reads
    them; None when they cannot be read, with why; and the holders admission reclaimed there lately, which hold
    nothing now, vocaro/queuekeeper#23)."""
    try: reading = remote.admissions_there(host) if host else offload_host.admissions_now()
    except Exception as error: return None, str(error), []  # noqa: BLE001 - unknown, never idle
    holders = reading.get("holders") if isinstance(reading, dict) else None
    reclaimed = reading.get("reclaimed") if isinstance(reading, dict) else None
    reclaimed = [item for item in reclaimed if isinstance(item, dict)] if isinstance(reclaimed, list) else []
    if not isinstance(holders, list):
        reasons = reading.get("reasons") if isinstance(reading, dict) else None
        return None, "; ".join(reasons or []) or "the reading named no holders", reclaimed
    return holders, None, reclaimed


# How long the files a running holder's work writes may go unchanged before queue doctor notes it: as long as a running
# gate may show no movement before queue health calls it stuck (health.SILENT). A display rule, never a stopping bound.
UNMOVED_NOTE = health.SILENT


def quiet_findings(reported):
    """Report verified quiet holders even when no gate waits on them, and note each running holder that declares no
    `stall` whose files have not moved for UNMOVED_NOTE (unmoved_for). A Mac's long-wait finding already names
    its holders, so do not read or report them twice (vocaro/queuekeeper#70)."""
    findings, notes = [], []
    try: hosts = farm.destinations()
    except ValueError: hosts = ()
    for mac, host in ((lane_wait.HERE, None), *((lane_wait.farm_mac(host), host) for host in hosts)):
        if host in reported: continue
        holders, why, _ = holders_on(host)
        if holders is None:
            notes.append(f"quiet admission holders on {mac} could not be checked: {why}")
            continue
        for holder in holders:
            if isinstance(holder, dict) and quiet_lanes(holder):
                findings.append({
                    "signal": "quiet admission holder",
                    "diagnosis": f"{mac}: {holder_words(holder)}",
                    "remedy": "ask the session that owns the holder to check its run; "
                              f"`{qk_said('admissions now')}` shows its current progress",
                    "mac": mac, "holder": holder})
            elif isinstance(holder, dict) and unmoved_for(holder) is not None:
                # No lane of it declares `stall`, so no observation of its own judges it: a note, never a finding.
                notes.append(f"unmoved admission holder on {mac}: {holder_words(holder)}: longer than "
                             f"{unmoved_bound(holder, mac)[1]}; report only (vocaro/queuekeeper#70): ask the session "
                             "that owns it to check its run")
    return findings, notes


def unmoved_for(holder):
    """How long the files a running holder's work writes have gone unchanged (offload_host.holder_activity), when that
    is at least its bound (unmoved_bound) and no observation of its own covers it; else None."""
    activity = holder.get("activity")
    if holder.get("process") != "running" or holder.get("stranded") or holder.get("progress") or \
            not isinstance(activity, dict):
        return None
    quiet = activity.get("quietSeconds")
    return quiet if type(quiet) in (int, float) and unmoved_bound(holder)[0] <= quiet < float("inf") else None


def unmoved_bound(holder, mac="its Mac"):
    """(seconds, words) of how long a holder's files may go unchanged before queue doctor notes it: what its lane
    declares (unmovedMinutes, which admission records as unmovedSeconds), else what its lane's own past holds on its
    Mac measure (offload_host.quiet_bound), or UNMOVED_NOTE when they measure less or are too few to measure, or were
    not read, as on a Mac whose older version reads none. The words say which and where it came from. A display rule,
    never a stopping bound (vocaro/queuekeeper#70)."""
    said = resources.duration
    declared = holder.get("unmovedSeconds")
    if type(declared) is int and declared > 0:
        return declared, f"the {said(declared)} bound its lane declares (unmovedMinutes)"
    default = f"the {said(UNMOVED_NOTE)} a running gate may go unmoved, the default bound"
    bound = holder.get("quietBound")
    if not isinstance(bound, dict) or type(bound.get("holds")) is not int:
        return UNMOVED_NOTE, f"{default}, as no past holds of it were read on {mac}"
    holds, needed = bound["holds"], bound.get("needed")
    measured, longest = bound.get("seconds"), bound.get("longestSeconds")
    longest = said(longest) if type(longest) in (int, float) else None
    if type(measured) not in (int, float) or measured < 0:
        count = "no past holds of it are" if not holds else f"only {holds} past hold{'' if holds == 1 else 's'} " \
                                                             f"of it {'is' if holds == 1 else 'are'}"
        return UNMOVED_NOTE, (f"{default}, as {count} logged on {mac}"
                              + (f", of the {needed} a measured bound needs" if type(needed) is int else "")
                              + (f" (the longest {longest})" if longest and holds else ""))
    how = (f"{offload_host.QUIET_MARGIN:g} times the longest of them" + (f", {longest}" if longest else ""))
    if measured < UNMOVED_NOTE:
        return UNMOVED_NOTE, f"{default}, which is longer than the {said(measured)} measured from its {holds} past " \
                             f"holds on {mac} ({how})"
    return measured, f"the {said(measured)} bound measured from its {holds} past holds on {mac} ({how})"


def quiet_lanes(holder):
    """Only the live, attributable, currently over-bound observations in an admission reading."""
    progress = holder.get("progress")
    if holder.get("process") != "running" or holder.get("stranded") or not isinstance(progress, list):
        return []
    words = []
    # The admission reading has checked the holder and each reporter's process identity and the sample's age.
    for record in progress:
        if not isinstance(record, dict) or record.get("state") != "quiet": continue
        quiet, bound = record.get("quietSeconds"), record.get("thresholdSeconds")
        if type(quiet) not in (int, float) or type(bound) is not int or not 0 < bound <= quiet < float("inf"):
            continue
        lane = record.get("lane") or "a lane"
        words.append(f"{lane} observed quiet for {round(quiet)}s (stall bound {bound}s)")
    return words


def holder_words(holder):
    """An admission holder's command, PID, hold time, CPU use, origin and measured quiet lanes."""
    held = holder.get("heldSeconds")
    process, cpu = holder.get("process"), holder.get("cpuPercent")
    # Admission frees such a holder at its next attempt (vocaro/queuekeeper#23).
    if process == "ended": used = "its process has ended, and admission frees its slots at its next attempt"
    elif process == "unknown": used = ("its process could not be checked, so its CPU use is unknown, and admission frees "
                                       "its slots at its next attempt")
    elif isinstance(cpu, (int, float)): used = f"CPU {cpu:g}% of one core, with what it started"
    else: used = "CPU use unknown"
    origin = resources.whence(holder.get("origin"))
    quiet = quiet_lanes(holder)
    moved = resources.activity_words(holder.get("activity")) if process == "running" else None
    return (f"{holder.get('label') or 'an unnamed owner'} (PID {holder.get('pid')}, held "
            + (resources.duration(held) if isinstance(held, (int, float)) else "for an unknown time")
            + f", {used}, " + (f"from {origin}" if origin else "where its work comes from was not recorded")
            + (f"; {'; '.join(quiet)}" if quiet else "") + (f"; {moved}" if moved else "") + ")")


def reclaimed_words(item):
    """A holder admission reclaimed lately, as idle_waits names it: its command, PID, slots, when and why."""
    seconds = item.get("reclaimedSeconds")
    where = "every slot" if item.get("kind") == "exclusive" else \
        ", ".join(f"slot {slot}" for slot in item.get("slots") or []) or "no slot its files named"
    condition = {"ended": "its process had ended", "unknown": "its process could not be checked"}.get(
        item.get("process"), "its process could not be confirmed running")
    return (f"{item.get('label') or 'an unnamed owner'} (PID {item.get('pid')}, {where}, reclaimed "
            + (f"{resources.duration(seconds)} ago" if isinstance(seconds, (int, float)) else "at an unknown time")
            + f": {condition}" + (f", {item['why']}" if item.get("why") else "") + ")")


def placement_settings(config, name, root):
    """What decides where the lane name of config may go, as placement reads it, or None when config has no such lane:
    whether it stays here, takes the foreground, is a model run, takes the whole Mac or every slot, needs an unlocked
    screen, and the labels its Mac must have."""
    lane = lane_to_run(config, name, root)
    if lane is None: return None
    lanes = config["lanes"]
    return {"localOnly": stays(lanes, name), "foreground": bool(lane.get("foreground")),
            "model": bool(lane.get("model")), "wholeHost": bool(lane.get("wholeHost")),
            "exclusive": lane.get("resource") == "exclusive", "unlockedScreen": unlocked_screen(lanes, name),
            "labels": list(needed_labels(lanes, name)), "toolchains": list(needed_toolchains(lanes, name))}


def placement_config(root, worktree=False, ref=None):
    """(configuration, source, commit, words) that placement reads: by default origin/main's, or this checkout's while
    origin/main has none, as before a project's first landing (#10); with worktree, the working tree's
    queuekeeper.json, and with ref, the one at that commit, so that a change to a lane's placement is checked before
    it lands (vocaro/queuekeeper#278). source is main or worktree or ref, and words name the file read."""
    if worktree:
        return load(root), "worktree", None, f"this checkout's working tree ({root / 'queuekeeper.json'})"
    if ref is not None:
        found = git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if found.returncode: raise ValueError(f"{ref} names no commit in {root}")
        commit = found.stdout.strip()
        if not has_config(root, commit): raise ValueError(f"{ref} ({commit[:12]}) has no queuekeeper.json")
        return config_at(root, commit), "ref", commit, f"{ref} ({commit[:12]})"
    base = main_commit(root)
    if base and has_config(root, base): return config_at(root, base), "main", base, f"origin/main ({base[:12]})"
    return load(root), "worktree", None, "this checkout's queuekeeper.json, as origin/main has none yet"


def placement_differs(root, name, settings):
    """What placement says when the working tree's queuekeeper.json would place the lane name otherwise than
    settings, read from origin/main: the keys that differ, which --worktree checks before the change lands, or None
    when they agree or the working tree's file cannot be read (vocaro/queuekeeper#278)."""
    try: working = placement_settings(load(root), name, root)
    except (OSError, ValueError): return None
    if working is None: return f"this checkout's working tree has no lane {name}"
    changed = [key for key in settings if settings[key] != working[key]]
    return (f"this checkout's working tree changes {name}'s {', '.join(changed)}, which origin/main's reading does "
            f"not show; `qk queue placement {name} --worktree` checks the change before it lands") if changed else None


def placement(root, name=None, as_json=False, worktree=False, ref=None):
    """Inspect current capacity for a configured gate lane without dispatching or taking admission: by origin/main's
    configuration, or this checkout's while origin/main has none, as before a project's first landing (#10), or by
    the working tree's or a ref's (placement_config, vocaro/queuekeeper#278). It says which file it read."""
    config, source, base, where = placement_config(root, worktree, ref)
    name = name or (config.get("queue", {}).get("lanes") or ["gate"])[0]
    settings = placement_settings(config, name, root)
    if settings is None:
        raise ValueError(f"{name} is not a lane in {where}; give the lane to inspect")
    # A placement change not yet landed is said, so that origin/main's reading is not taken for the change's.
    differs = placement_differs(root, name, settings) if source == "main" else None
    local, foreground, model = settings["localOnly"], settings["foreground"], settings["model"]
    whole_host, exclusive, screen = settings["wholeHost"], settings["exclusive"], settings["unlockedScreen"]
    # The Macs the lane may go to: none for one that stays here, those that take foreground work for a foreground
    # lane, this Mac among them when its own settings say so, else all.
    hosts = () if local else remote.foreground_hosts() if foreground else farm.destinations()
    # The Macs whose pause keeps the lane from them (vocaro/queuekeeper#427).
    paused = [] if local else farm.paused()
    checked = []
    here = local or not foreground or offload_host.mac_settings()["takes"]["foreground"]
    candidates = hosts + ((None,) if here else ())
    eligible = remote.Eligibility(root, config, lane=name)
    for host in candidates:
        mac = lane_wait.farm_mac(host) if host else "this Mac"
        row = {"host": mac, **({"ssh": host} if host else {}),
               "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        checked.append(row)
        try:
            reading = remote.capacity_there(host, diagnostic=True) if host else offload_host.capacity(diagnostic=True)
        except remote.Unavailable as error:
            row.update(status="unavailable", reason=getattr(error, "problem", str(error)))
            continue
        if reading.get("error"):
            row.update(status="unavailable", reason=reading["error"])
            continue
        slots = reading["slots"]
        # By each Mac's own settings too: the kinds of work it takes and the labels the lane needs (remote.unfit).
        reason = remote.spare(reading, mac, whole_host, exclusive, screen, model, tuple(settings["labels"]))
        row.update(guaranteedSlots=slots, maximumSlots=reading["slotsMax"], busySlots=reading["busy"],
                   blockers=reading.get("blockers", []), status="waiting" if reason else "eligible", reason=reason)
        if not isinstance(reason, remote.Unfit):
            failure = eligible.refusal(host, reading, revision=base, recorded=True)
            if failure:
                row.update(status="unverified" if "unverified" in failure else "ineligible", reason=failure)
                continue
        if (foreground or model) and reason is None:
            kind = "foreground" if foreground else "model"
            row.update(status="unmeasured", reason=f"{kind} admission is separate from heavy-work capacity")
    report = {"lane": name, "commit": base, "source": source, "config": where, "wholeHost": whole_host,
              "exclusive": exclusive, "unlockedScreen": screen, "foreground": foreground, "model": model,
              "localOnly": local, "labels": settings["labels"], "toolchains": settings["toolchains"],
              **({"workingTreeDiffers": differs} if differs else {}), "remoteHosts": list(hosts), "hosts": checked,
              "paused": [{"host": mac["name"], "ssh": mac["ssh"], **farm.pause_record(mac)} for mac in paused]}
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{name} from {where} (whole host: {whole_host}, exclusive: {exclusive}, unlocked screen: {screen}, "
              f"labels: {', '.join(settings['labels']) or 'none'}"
              + (f", toolchains: {', '.join(settings['toolchains'])}" if settings["toolchains"] else "") + ")")
        if differs: print(f"note: {differs}")
        print(f"the farm's Macs: {', '.join(map(lane_wait.farm_mac, hosts)) or 'none'}"
              + (f"; local only: {local}" if local else ""))
        for mac in paused: print(f"paused: {mac['name']} ({farm.described(farm.pause_record(mac))})")
        for row in checked:
            slots = ""
            if "busySlots" in row:
                busy = row["busySlots"]
                guaranteed = sum(slot < row["guaranteedSlots"] for slot in busy)
                slots = (f" ({guaranteed}/{row['guaranteedSlots']} guaranteed slots busy, "
                         f"{len(busy)}/{row['maximumSlots']} total)")
            print(f"{row['checkedAt']} {row['host']}: {row['status']}{slots}"
                  + (f" — {row['reason']}" if row["reason"] else ""))
            for blocker in row.get("blockers", []):
                print(f"  {blocker['state']} {blocker['kind']}: PID {blocker['pid']}, "
                      f"admission {blocker['identity']}, process started {blocker['processStart']}")
    return 0


def diagnose(root):
    """(findings, the waiting entries, whether a worker runs): read the queue's entries, its hold, its worker and its
    newest gate logs for the signs of a queue that is stuck rather than testing, and say for each what it means and
    what would heal it: a hold; entries waiting with no worker (#287); gates that qk unittest
    refused before running anything, which give no failed test to rerun (#280), with the entry that brings the
    refusal; gates in a row with no verdict (#253, #268, #282); a waiting entry that qk unittest would refuse; and an
    entry that came back unchanged after the same change failed or was removed. It changes nothing, neither entries
    nor the hold. The worker acts on a refusal itself (Worker.blame_refusal, Worker.refused_again) and puts this
    diagnosis in the hold it makes when it cannot blame one entry."""
    queue = Queue(root)
    entries = queue.all()
    waiting = [entry for entry in entries if entry["state"] in WAITING]
    working, held = queue.working(), queue.held()
    findings = []

    def found(signal, diagnosis, remedy):
        findings.append({"signal": signal, "diagnosis": diagnosis, "remedy": remedy})

    if held:
        found("held", f"the queue is held {held}", "deal with the cause the hold names, then run `qk queue resume`, "
              "unless the hold says it is for the owner")
    elif waiting and not working:
        remedy = "`qk queue resume` starts one"
        if sys.platform == "darwin" and not queue.launcher_file().is_file():
            remedy += (". For automatic login recovery, the owner can install this repository's signed LaunchAgent "
                       "with `qk queue launcher-plist` and the installation steps in the user guide")
        found("no worker", f"{entries_word(len(waiting))} wait and no worker runs, so nothing gates them", remedy)
    # A closure refuses every landing until it lapses (vocaro/queuekeeper#286): said, with whether its closer's
    # worktree is gone, so that a closure that has outlived its closer is reopened rather than waited out.
    closure = queue.closed()
    if closure:
        gone = closure.get("worktree")
        gone = gone if isinstance(gone, str) and not Path(gone).is_dir() else None
        found("closed", f"the queue is {closed_words(closure)}, and refuses every new entry; {lapse_words(closure)}"
              + (f"; the worktree it was closed from, {gone}, is gone" if gone else ""),
              "once its maintenance is over, or the session that closed it is gone, any session runs "
              "`qk queue reopen`; its closer keeps it closed with `qk queue close --extend`")
    # Before a project's first landing, main has no configuration to be wrong (#10).
    config = {}
    try: suites = unittest_lanes(config := config_at(root, MAIN)) if has_config(root, MAIN) else {}
    except ValueError as error:
        suites = {}
        found("configuration", f"origin/main's queue lanes cannot be read: {error}", "fix queuekeeper.json on main")
    if config.get("lanes"):
        from . import environment_doctor
        try:
            rows = environment_doctor.inspect_lanes(config, isolation.operator(root), root=root)
            findings.extend(environment_doctor.attempt_findings(rows))
        except (OSError, ValueError) as error:
            found("environment diagnosis", str(error), "qk doctor --check-only")
    # Each waiting entry whose tree alone qk unittest refuses, as qk land now refuses before queuing: one queued
    # before that check, or by a toolkit without it.
    refusing = {}
    for entry in waiting if suites else []:
        try: own = refused_alone(root, entry["tip"], config)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError): own = []
        if own: refusing[entry["id"]] = own
    gates = gate_logs(queue, suites, working)
    refused = [gate for gate in gates if gate[1]]
    if refused:
        line = refused[0][1]
        same = [name for name, said, _ in gates if said and refused_modules(said) == refused_modules(line)]
        culprits = [identifier for identifier, own in refusing.items()
                    if any(refused_modules(said) & refused_modules(line) for said in own)]
        diagnosis = (f"{len(same)} gate{'' if len(same) == 1 else 's'} since the last verdict ran nothing, as qk "
                     f"unittest refused {'it' if len(same) == 1 else 'them'} before running anything: {line} (logs: "
                     f"{', '.join(same)}). A refusal is no test failure, so no rerun can confirm one, and a bisect "
                     "through it is blind")
        if len(culprits) == 1:
            remedy = (f"{culprits[0]} brings it, as its tree alone is refused so: the worker sends it back by itself "
                      "from the next gate that holds it, or take it out now with `qk queue "
                      f"remove {culprits[0]}`, and fix it in its session")
        elif culprits:
            remedy = (f"{', '.join(culprits)} each bring a module it names, so none is the one cause: fix each, or "
                      "let the bisect find them")
        else:
            remedy = ("no waiting entry's tree alone is refused so: the cause is on origin/main, in how entries "
                      "combine, or gone with an entry that left; read the newest log")
        found("refused gates", diagnosis, remedy)
    blank = [name for name, said, _ in gates if not said]
    if len(blank) >= DOCTOR_NO_VERDICTS:
        found("no verdict", f"{len(blank)} gates since the last verdict gave none, each leaving tests unmeasured or "
              f"printing no qk unittest summary: {', '.join(blank)}",
              f"the worker sends the batch back when it reaches queue.noVerdictRuns; read {blank[0]} for the "
              "cause: a lane that reached its limit, or another Mac out of reach")
    for identifier, own in refusing.items():
        found("refused before running", f"qk unittest refuses {identifier}'s tree before running anything: "
              + "; ".join(own) + ". Every gate holding it runs nothing",
              f"take it out with `qk queue remove {identifier}`, fix it and land it again, which now checks this")
    # An entry that came back as it was, after the same change from the same branch failed or was taken out.
    gone = [entry for entry in entries if entry["state"] in (FAILED, REMOVED)]
    patches = {}
    for entry in waiting:
        for other in gone:
            if other["submitted"] >= entry["submitted"]: continue
            if not ((entry.get("branch") and entry.get("branch") == other.get("branch"))
                    or entry.get("subject") == other.get("subject")): continue
            for each in (entry, other):
                if each["id"] not in patches: patches[each["id"]] = patch_of(root, each)
            if patches[entry["id"]] and patches[entry["id"]] == patches[other["id"]]:
                found("came back", f"{entry['id']} holds the very change {other['id']} held, which "
                      f"{'failed' if other['state'] == FAILED else 'was taken out'}"
                      + (f": {other['why']}" if other.get("why") else ""),
                      "unless that cause was outside the change, it comes back the same way: take it out with "
                      f"`qk queue remove {entry['id']}` and fix it first")
                break
    return findings, waiting, working


def result_files(folder):
    """How many files a lane's results folder holds and in which of its folders, in words, the fullest first and at
    most RESULT_FOLDERS_NAMED of them; empty when it holds none or cannot be read."""
    try: found = collections.Counter(str(path.parent.relative_to(folder)) for path in folder.rglob("*") if path.is_file())
    except OSError: return ""
    if not found: return ""
    named = found.most_common(RESULT_FOLDERS_NAMED)
    rest = len(found) - len(named)
    total = sum(found.values())
    return (f"{total} file{'' if total == 1 else 's'} ({', '.join(f'{name}: {count}' for name, count in named)}"
            + (f", and {rest} more folder{'' if rest == 1 else 's'}" if rest else "") + ")")


def dispatch_logs(directory):
    """The returned files of this exact dispatch, or what could not be read."""
    lines = []
    for name in ("run.log", "output.log"):
        path = Path(directory) / name
        try: present = path.is_file()
        except OSError: present = False
        lines.append(f"remote dispatch {name}: {path}" if present else
                     f"remote dispatch {name}: unavailable (not returned or pruned)")
    return lines


FAILURE_LINE_LIMIT = 500
FAILURE_EXCERPT_LIMIT = 4000
SWIFT_TESTING_ASSERTION = re.compile(
    lane_report.SWIFT_TESTING_ISSUE.pattern + r"(?::\d+)?: (?:Expectation|Requirement) failed\b[^\n]*", re.M)


def swift_test_assertions(log):
    """Distinct assertion lines for tests that Swift Testing reported failed."""
    if not lane_report.SWIFT_TESTING_FAILED_RUN.search(log):
        return []
    failed = set(lane_report.SWIFT_TESTING_FAILED.findall(log))
    return list(dict.fromkeys(issue[0] for issue in SWIFT_TESTING_ASSERTION.finditer(log) if issue[1] in failed))


def clean_gate_toolkit(receipt, commit):
    """The recorded execution revision of a lane on the clean tree it was asked to test."""
    project = receipt.get("project")
    if not isinstance(project, dict) or project.get("revision") != commit \
            or project.get("workingChangesSHA256") != remote.CLEAN:
        return None
    revision = lane_report.toolkit_revision(receipt)
    return revision if revision and receipt["toolkit"].get("workingChangesSHA256") == remote.CLEAN else None


def gate_toolkit(directory, commit, began, dispatched, outcomes):
    """Read only the fresh execution receipt of the completed gate command."""
    try:
        if (directory / "source.json").stat().st_mtime < began: return None
    except OSError:
        return None
    receipt = lane_report.lane_receipt(directory, dispatched=dispatched)
    if receipt.get("outcome") not in outcomes: return None
    return clean_gate_toolkit(receipt, commit)


def failed_lane_excerpt(lane_log, dispatch_output, lane, swift_assertions=()):
    """Read the outer unittest verdict or the dispatcher's lane report, with the confirmed assertions."""
    summaries = list(UNITTEST_SUMMARY.finditer(lane_log))
    summary = summaries[-1] if summaries else None
    assertions = []
    if summary and summary[1].startswith("FAILED: "):
        lines = [summary[0]]
        confirmed = set(failed_tests(lane_log)[0] or ())
        for failed in FAILED_TEST.finditer(lane_log, 0, summary.start()):
            method, where = failed.groups()
            identity = where if where.endswith(f".{method}") else f"{where}.{method}"
            if identity not in confirmed:
                continue
            end = lane_report.UNITTEST_END.search(lane_log, failed.end())
            traceback = lane_log[failed.end():end.start() if end else summary.start()]
            assertion = re.search(r"^AssertionError(?::[^\n]*)?$", traceback, re.M)
            if assertion:
                assertions.append(f"{failed[0]}: {assertion[0]}")
    else:
        # Do not repeat the report's inferred failed test names: for a group they can come from a nested fixture.
        rows = dispatch_output.splitlines()
        report = next((index for index in reversed(range(len(rows)))
                       if rows[index].startswith(f"qk run {lane}: failed")), None)
        lines = []
        if report is not None:
            lines.append(rows[report])
            if report + 1 < len(rows) and rows[report + 1].startswith("  tests: "):
                lines.append(rows[report + 1])
    assertions.extend(swift_assertions)
    lines.extend(assertions[:lane_report.SHOWN])
    if len(assertions) > lane_report.SHOWN:
        lines.append(f"{len(assertions) - lane_report.SHOWN} more assertions in the queue log")
    excerpt, remaining = [], FAILURE_EXCERPT_LIMIT
    for line in lines:
        limit = min(FAILURE_LINE_LIMIT, remaining)
        if limit < 4:
            break
        excerpt.append(line if len(line) <= limit else line[:limit - 3] + "...")
        remaining -= len(excerpt[-1]) + 1
    return excerpt


def followed(queue, looks, unqueued=None):
    """Print the progress each (Follow, entry) has to say, with one shared estimate pass when there is a line. An
    estimate names its entry when unqueued, the commit that waits for it (Unqueued), would read as the one landing."""
    try:
        working = queue.working()
        state = rerun_waits(queue.round_state()) if working else None
        progress_state = (state or {}) if working else None
        at = time.time()
        lines = []
        for follow, entry in looks:
            line = follow.look(queue, entry, progress_state, at)
            if line: lines.append((entry["id"], line))
        if not lines: return
        missing = landing_estimate.unknown("the entry is in no round ahead" if working else "no worker runs")
        found = {}
        if state is not None:
            try: found = landing_estimates(queue, queue.root, state, queue.waiting(), at)
            except Exception as error:  # noqa: BLE001 - the estimate must not hide progress
                missing = landing_estimate.unknown(f"the estimate could not be made: {error}")
        for identifier, line in lines:
            estimate = found.get(identifier, missing)
            whose = "" if unqueued is None else f"{identifier}'s " if "unknown" in estimate else f"{identifier} "
            print(f"{line}; {whose}{landing_estimate.words(estimate, at)}", flush=True)
    except Exception: pass  # noqa: BLE001 - a progress line must not end the wait


def wait(root, identifier, limit=WAIT_LIMIT):
    """Exit 0 once the entry lands, 1 when it comes back to its author, 75 while the queue is held or
    the limit passes with the entry still waiting. A worker a reboot ended starts again here."""
    queue = Queue(root)
    deadline = time.monotonic() + limit
    follow = Follow(identifier)
    while True:
        entry = queue.read(identifier)
        if entry is None: raise ValueError(f"The queue has no entry {identifier}")
        if entry["state"] not in WAITING:
            print(describe(entry))
            # In full, for the pin a dependent project moves to.
            if entry["state"] == LANDED:
                gate = entry.get("gate")
                # Where the gate's per-test results are (Worker.results_named), from a gate that named them.
                if isinstance(gate, dict) and gate.get("results"): print(f"{gate['results']}\ngate log: {gate['log']}")
                print(f"landed: {entry['landedAs']}")
            elif entry["state"] == FAILED and (dispatch := entry.get("failedDispatch")):
                print(*dispatch["excerpt"], *dispatch_logs(dispatch["directory"]), sep="\n")
            return 0 if entry["state"] == LANDED else 1
        why = queue.held()
        if why:
            print(f"{identifier} is waiting, and the queue is held {why}")
            return resources.BUSY
        if time.monotonic() >= deadline:
            print(f"{identifier} is still {entry['state']} after {limit:g}s")
            return resources.BUSY
        followed(queue, [(follow, entry)])
        queue.start()
        time.sleep(POLL)


def wait_for(root, identifiers, limit=WAIT_LIMIT, first_settled=False, unqueued=None):
    """`qk queue wait ID ID ...`, as an qk land refusal names it: return once none of the entries is queued, in its
    gate or passed, so that one a `--front` entry sends back to queued keeps the wait going, saying where each ended
    and what is worth doing next: 0 each landed, so rebase; 1 one came back, so the commit it conflicted with may
    apply as it is; 75 while the queue is held or the limit passes with one still waiting.
    `qk queue wait` with one ID is `wait`'s, which follows an entry of your own; qk land --wait waits here, with
    first_settled, which returns once any of the entries has settled: 1 while others still wait, as qk land checks
    again whatever the settled one's result, and with unqueued, its own commit (Unqueued), which each line then says is
    not queued."""
    identifiers = list(dict.fromkeys(identifiers))
    queue = Queue(root)
    unknown = [identifier for identifier in identifiers if queue.read(identifier) is None]
    if unknown: raise ValueError(f"The queue has no entr{'y' if len(unknown) == 1 else 'ies'} {', '.join(unknown)}")
    deadline = time.monotonic() + limit
    follows = {identifier: Follow(identifier, unqueued=unqueued) for identifier in identifiers}
    def checks_again():
        if unqueued is not None:
            print(f"{unqueued} is not queued yet: qk land --wait checks it again now", flush=True)
    while True:
        entries = [queue.read(identifier) or {"id": identifier, "state": REMOVED, "subject": "(no record)"}
                   for identifier in identifiers]
        waiting = [entry for entry in entries if entry["state"] in WAITING]
        if not waiting:
            for entry in entries: print(describe(entry))
            back = [entry["id"] for entry in entries if entry["state"] != LANDED]
            if not back:
                if all(entry.get("pullRequest") for entry in entries):
                    print("all landed: GitHub marks each pull request merged")
                else: print("all landed: rebase onto origin/main, then `qk land` again")
                checks_again()
                return 0
            print(f"{', '.join(back)} came back, so a commit that conflicted with {'them' if len(back) > 1 else 'it'} "
                  "may apply as it is: `qk land` again checks again")
            checks_again()
            return 1
        said = ", ".join(f"{entry['id']} ({entry['state']})" for entry in waiting)
        if first_settled and len(waiting) < len(entries):
            for entry in entries:
                if entry["state"] not in WAITING: print(describe(entry))
            back = [entry["id"] for entry in entries if entry["state"] not in (*WAITING, LANDED)]
            print((f"{', '.join(back)} came back, and " if back else "") + f"{said} still waiting: checks again now",
                  flush=True)
            checks_again()
            return 1
        why = queue.held()
        if why:
            held = f"{said} waiting, and the queue is held {why}"
            if unqueued is not None: unqueued.still(held, "Once the hold is cleared")
            else: print(held)
            return resources.BUSY
        if time.monotonic() >= deadline:
            if unqueued is not None: unqueued.still(f"{said} still waiting when this wait reached its limit")
            else: print(f"{said} still waiting after {limit:g}s")
            return resources.BUSY
        followed(queue, [(follows[entry["id"]], entry) for entry in waiting], unqueued)
        queue.start()
        time.sleep(POLL)


def running():
    """The commit the worker's own code came from: HEAD of the toolkit checkout that scripts/qk resolved, or
    None where that is no repository."""
    head = git(TOOLKIT_ROOT, "rev-parse", "--verify", "-q", "HEAD")
    return head.stdout.strip() if head.returncode == 0 and head.stdout.strip() else None


def execute(command, env):
    """Replace this process with command in env, for a test to replace: a worker's move to a newer toolkit
    (Worker.move_to). It returns only when the exec failed."""
    os.execve(command[0], command, env)


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}


def waiting_shells(processes, passed):
    """The PIDs of the shells, among processes, that started a process of passed and wait on it, directly or
    through other such shells. A dashboard started through a shell, as a session's background command or
    `zsh -c '…/bin/qk dashboard'` starts it, leaves that shell waiting with the command in its arguments; the shell
    runs nothing of the tree meanwhile, and what it starts once the dashboard ends reads the tree as it is then,
    so by its arguments it holds nothing back (vocaro/queuekeeper#159). Its working directory never counts for a
    shell (loads_from_working_directory), and a script it reads from the tree, an open file, still does."""
    by_pid = {process.pid: process for process in processes}
    found = set()
    for pid in passed:
        parent = by_pid.get(by_pid[pid].parent) if pid in by_pid else None
        while parent is not None and parent.pid not in found and parent.pid > 1 and \
                os.path.basename((parent.command or parent.args.split(" ")[0]).lstrip("-")) in SHELLS:
            found.add(parent.pid)
            parent = by_pid.get(parent.parent)
    return found


def loads_from_working_directory(process):
    """Whether process may load toolkit code from its working directory without naming it: Python, which puts that
    directory first on its import path for `-c`, `-m` and its prompt, or a process the census could not name. Any
    other program there, such as a session's shell left in src/python or a tool a run started there (on 2026-11-11
    zsh and idevicesyslog, historical issue 384), runs nothing of the tree but what an argument names, and what
    it starts later reads one toolkit, the tree as it is then."""
    names = [process.command, os.path.basename(process.args.split(" ")[0])]
    return not any(names) or any(name.lower().startswith("python") for name in names)


def signed_launcher(app):
    """Whether app is the queue launcher, signed as the LaunchAgent requires it (Queue.launcher_plist)."""
    try:
        checked = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", LAUNCHER_REQUIREMENT, str(app)],
                                 capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError): return False
    return checked.returncode == 0


def starts(toolkit, commit):
    """None when the toolkit at commit imports what a worker runs, else why not: a worker checks this in a
    process of its own, from commit's files, before it moves there (Worker.toolkit), so that a commit that does
    not start leaves the worker running on its own code rather than replacing it with nothing."""
    archive = subprocess.run(["git", "-C", str(toolkit), "archive", "--format=tar", commit, "src/python"],
                             capture_output=True, stdin=subprocess.DEVNULL, env=environment(), timeout=GIT_TIMEOUT)
    if archive.returncode:
        return f"`git archive` of it failed: {archive.stderr.decode(errors='replace').strip() or 'no output'}"
    with tempfile.TemporaryDirectory(prefix="queuekeeper-toolkit-") as folder:
        # By tar rather than tarfile, whose safe extraction Python 3.9 lacks; the archive is the toolkit's own.
        unpacked = subprocess.run(["tar", "-x", "-f", "-", "-C", folder], input=archive.stdout, capture_output=True,
                                  timeout=GIT_TIMEOUT)
        if unpacked.returncode:
            return f"its files could not be unpacked: {unpacked.stderr.decode(errors='replace').strip() or 'no output'}"
        script = ("import sys; sys.path.insert(0, sys.argv[1]); "
                  "import queuekeeper.cli, queuekeeper.merge_queue")
        try:
            tried = subprocess.run([sys.executable, "-c", script, str(Path(folder) / "src/python")], cwd=folder,
                                   capture_output=True, text=True, stdin=subprocess.DEVNULL, env=environment(),
                                   timeout=STARTS_LIMIT)
        except subprocess.TimeoutExpired: return f"importing it took more than {STARTS_LIMIT}s"
    if tried.returncode == 0: return None
    said = [line for line in tried.stderr.splitlines() if line.strip()]
    return f"importing it exited {tried.returncode}: {said[-1].strip() if said else 'no output'}"


def carried():
    """The bisect progress the worker this one replaces left in the environment (Worker.move_to), taken out of it
    so that no lane inherits it, or None."""
    kept = os.environ.pop(PROGRESS_VARIABLE, None)
    if not kept: return None
    try: progress = json.loads(kept)
    except ValueError: return None
    return progress if isinstance(progress, dict) else None


def kept_lock():
    """The worker's lock that the worker this one replaces left open for it, as its descriptor (Worker.move_to),
    taken out of the environment so that no lane inherits the name, or None."""
    kept = os.environ.pop(LOCK_VARIABLE, None)
    try: return int(kept) if kept else None
    except ValueError: return None


class Removal:
    """The cancel a gate's lanes run with (processes.run): set once cancel is, or once one of the entries ids that the
    gate tests has left the queue, as `qk queue remove` or a branch added again takes it out, which it looks for at
    most every REMOVAL_POLL seconds. gone names those entries. At the same looks, first, when
    given, names an entry that goes ahead of the gate, as Worker.first_ungated does while the gate's lane waits to
    start (vocaro/queuekeeper#26); ahead then names it."""
    def __init__(self, queue, ids, cancel=None, first=None):
        self.queue, self.ids, self.cancel, self.first = queue, tuple(ids), cancel, first
        self.gone, self.looked, self.ahead, self.seen = [], None, None, None

    def look(self):
        """Whether an entry of ids has left the queue, by its record now, or an entry goes ahead of the gate."""
        self.looked = time.monotonic()
        self.gone = [identifier for identifier in self.ids
                     if (self.queue.read(identifier) or {}).get("state") not in WAITING]
        if not self.gone and self.first is not None: self.ahead = self.first()
        # When the reason was first seen, which the supervise line of the cancel it brings about carries (#532).
        if (self.gone or self.ahead) and self.seen is None: self.seen = time.time()
        return bool(self.gone or self.ahead)

    def is_set(self):
        if self.cancel is not None and self.cancel.is_set(): return True
        if self.gone or self.ahead: return True
        if not self.ids or (self.looked is not None and time.monotonic() - self.looked < REMOVAL_POLL): return False
        return self.look()


def gate_fault_receipt(dispatch, lane_log, head, began, *, receiver=None):
    """This gate's terminal lane receipt, when it attributes its unmeasured outcome to the Mac, else None.

    With (destination, lane) as receiver, require a recognized host-specific cause and matching sender
    and receiver identities before changing the placement of a retry."""
    path = (dispatch or lane_log.parent) / "source.json"
    try:
        if path.stat().st_mtime < began: return None
        receipt = json.loads(path.read_text())
        if receiver is not None and dispatch is None: return None
        if dispatch is not None:
            if receipt["dispatched"] < began or receipt["head"] != head or receipt["commit"] != head: return None
            result = receipt["result"]
            # The receiving Mac can return a lane receipt even when it stopped the dispatch or never reached work.
            if result.get("stage") != "work" or result.get("exitStatus") != lane_results.UNMEASURED \
                    or result.get("stopped") is not False or result.get("error"):
                return None
            if receiver is not None:
                sender, mac = receipt["local"]["name"], result["host"]["name"]
                inner = result["receipt"]
                if (receipt["host"], receipt["lane"]) != receiver or not isinstance(sender, str) or not sender \
                        or not isinstance(mac, str) or not mac or mac == sender \
                        or inner.get("mac") != mac or inner.get("dispatchedFrom") != sender \
                        or inner.get("hostFaultKind") != plugins.HOST_BUILD_CACHE:
                    return None
            receipt = result["receipt"]
        if receipt["project"]["revision"] == head and receipt["outcome"] == "unmeasured" \
                and receipt.get("hostFault") is True:
            return receipt
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def gate_host_fault(dispatch, lane_log, head, began, *, receiver=None):
    """Whether this gate's terminal lane receipt attributes its unmeasured outcome to the Mac (gate_fault_receipt)."""
    return gate_fault_receipt(dispatch, lane_log, head, began, receiver=receiver) is not None


def gate_system_crash(dispatch, lane_log, head, began):
    """The system process crash this gate's terminal lane receipt says was all that failed the lane
    (cli.system_crashed), or None (vocaro/queuekeeper#12)."""
    crash = (gate_fault_receipt(dispatch, lane_log, head, began) or {}).get("systemCrash")
    return plugins.with_device(crash) if isinstance(crash, dict) and crash.get("process") else None


class Alone(NamedTuple):
    """What the reruns alone of a failed gate's tests saw (Worker.rerun_each)."""
    flakes: list        # those that passed every rerun, as flake records
    real: dict          # {test: the log of its failed rerun, or None if it gave no verdict}
    repeated: bool      # whether a test failed again
    stopped: bool = False  # a lone entry's rerun did not pass, so the rest never ran
    mixed: tuple = ()   # flake records of those that passed alone and then failed alone (failedRerun)


class Worker:
    def __init__(self, queue, progress=None):
        self.queue = queue
        self.checkout = queue.checkout
        self.limit = None  # how many of the oldest entries the next round takes, while bisecting
        self.suspects = 0  # how many of the oldest entries hold a commit that fails
        self.no_verdicts = 0  # the runs in a row that gave no verdict
        self.locked_screens = 0  # the runs in a row a screen locked during
        self.host_faults = 0  # this retry series' runs a verified fault of another Mac voided (HOST_FAULT_RUNS)
        self.only_host_faults = True  # every no-verdict attempt in this retry series has host fault evidence
        self.retrying = tuple(progress.get("retrying", ())) if progress else ()  # the batch that gave no verdict
        self.local_retry_lane = progress.get("local_retry_lane") if progress else None
        # The batches, as sets of entry ids, gated again once (gated_before): one whose isolated lane failed, or whose
        # gate was cut short and whose failed tests all passed alone. Durable across rounds, as bisect_failures is; what one look at a failed gate found
        # is its failure_evidence.Evidence alone, which no attribute of the worker keeps.
        self.regated = {frozenset(batch) for batch in progress.get("regated", ())} if progress else set()
        # The tests by which this bisect's measured gates failed, which a sleep-voided half repeats (slept_split).
        self.bisect_failures = set(progress.get("bisect_failures", ())) if progress else set()
        if progress:  # what the worker this one replaces had reached (progress)
            self.limit, self.suspects = progress.get("limit"), progress.get("suspects", 0)
            self.no_verdicts = progress.get("no_verdicts", 0)
            self.locked_screens = progress.get("locked_screens", 0)
            self.host_faults = progress.get("host_faults", 0)
            self.only_host_faults = progress.get("only_host_faults",
                                                 not (self.no_verdicts or self.locked_screens or self.host_faults))
        # The lanes whose next run goes only to a Mac whose screen reads unlocked, since a locked screen left their
        # last run without a verdict (screen_locked, historical issue 293).
        self.unlocked = set(progress.get("unlocked", ())) if progress else set()
        self.sent_unlocked = False  # whether the gate's last lane went as qk run --unlocked-screen (gate)
        self.code = running()  # the commit this worker's code came from, which toolkit compares with the copy's
        self.following = "origin/main"  # what toolkit moves the copy to: origin/main, or the installed release
        self.rounds = 0  # the rounds this worker has finished, which run reads to count its tries
        self.deferred = None  # why follow last left the shared checkout behind for a run from it, or None
        self.holders = []  # the (process, how, path) that stays last found running from the shared checkout
        self.dirty_paths = []  # the changed or untracked paths that stays last found in the shared checkout
        self.left = None  # why follow last left the shared checkout as it is, for any reason, or None
        self.timed_out = None  # why the last gate's lane reached its limit or a signal ended its qk run, or None (gate)
        self.failed_dispatch = None  # the last failed gate log and its dispatch evidence (gate)
        self.failed_toolkit = None
        self.ran_on = None  # another Mac that ran the last lane the gate ran, or None (gate)
        self.environment = environment()  # what the lanes, the hook and the carry-over checks run in
        self.pin_names, self.evaluated_pins = {}, {}
        self.protected = {}
        self.required_isolation = {}
        self.start_project = None
        self.measured = None  # the passing gate run of the last round, which its landed entries record
        # An ordinary round's entries, start and workload, which its pass records for landing estimates (keep).
        self.round_timing = None
        self.gate_executions = {}  # verified receipts for the whole lanes that passed in that round
        self.alone = False  # whether this round's batch is one entry an option of qk land put on its own (choose)
        self.ungating = False  # whether this round lands that entry without the gate (round, first_ungated)
        self.failed_lane = None  # the lane whose failure the last gate returned, or None (gate)
        self.failed_results = None  # that lane's results folder, where a failedTests lane names its failures (gate)
        self.failed_load = None  # load_words for that lane, or None (gate)
        self.tooling = None  # why Queuekeeper itself could not start for that lane, or None (tool_unstarted)
        self.pin_fetch_unavailable = False  # the gate could not establish whether its exact pin was available
        self.probed = ""  # what starting Queuekeeper with and without the batch found (batch_stops_start)
        # The lanes the last gate had not reached when it stopped, and the options it chose them by (gate, finish_gate).
        self.unrun, self.rest_options = [], {}
        self.group_failed = []  # the lanes of the last group lane that did not pass (read_group)
        self.group_cut = []  # the lanes its first failed lane cut short, under the group's failFast (read_group)
        # Whether flakes a batch would land by wait for the round to say what became of it (hold_flakes), as a bisect's
        # halves' do until the round knows whether the search for entries that fail together runs, and those waiting.
        self.withholding, self.withheld = False, []
        self.void_cause = None  # that cause while the queue weighs it as no verdict (voided_gate, no_verdict_cause)
        # {refusal_key: which gate} of the refusals that blamed no entry in the gates just before this one, the
        # previous gate's or a bisect's newer half beside it, which the same refusal again holds (older, Beside.weigh).
        self.refusals = {}
        self.blamed = False  # whether the last failed batch older settled sent back one entry by blame
        self.lane_now = None  # (lane, began, where) of the lane the gate runs or ran last (gate)
        self.checks = ()  # the lanes the gate runs unadmitted first, by the round's batch (quick_lanes, gate)
        self.stacked = None  # a Stack whose batch below landed, which the next round adopts as its own (after_stack)
        self.pending = None  # the Stack started on this round's batch while it gates (watched)
        # The toolkit commit the toolkit's own worker put off moving to so that this round adopts self.stacked
        # (toolkit), or None: the round stacks nothing on its batch, and the next round moves.
        self.lagging = None
        self.jumped = {}  # by docs entry of a round of docs entries, the older entries it went ahead of (docs_ahead)
        # The batch's settings while its gate may let an entry that needs no screen go ahead of a wait for an unlocked
        # screen (first_ungated, vocaro/queuekeeper#383); None at any other time and for any other gate.
        self.overtake_config = None
        self.stack_retry_after = 0  # monotonic time before which this round does not retry a declined stack
        self.parallel_prefix = set()  # a split whose older entries still need to settle before splitting again
        self.reused_gates = {}
        # An ordinary round's gate_reuse.account, the passes of the round before that it may use, and its own lanes'
        # passes, which it leaves for the next round when a lane gives no verdict (keep_round_passes).
        self.round_account, self.round_passes, self.round_ran = None, {}, {}
        self.narrowed = {}  # the gate lanes that ran only the test classes a function map chose, by lane (narrow)
        self.ran_whole = {}  # why the function map did not narrow a gate lane it might have, by lane (narrow)
        self.gating = ()  # the IDs of the entries integrate last put on top, which the gate tests (Removal)
        self.withdrawn = []  # those of them that left the queue, which stopped the last gate (gate)
        self.stopped_note = ""  # what the last gate said of a lane stopped in this checkout, for a rejection (gate)
        self.role = "batch"  # what its gate is in the round's account (GateWatch): the batch, or a bisect's older half
        # {"base", "entries"}: the entries the bisect going on landed, and the main before the first (bisected).
        self.bisect_landed = None
        self.early = None  # the Beforehand of this round's lone entry, gating beside its gate (beforehand)

    def say(self, words):
        print(f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True)

    def progress(self):
        """What a worker that takes over from this one, on a newer toolkit or after a cause that cleared, goes on
        from: its bisect and its count of runs with no verdict. Every entry's state is on disk already."""
        progress = {"limit": self.limit, "suspects": self.suspects, "no_verdicts": self.no_verdicts}
        if self.unlocked: progress["unlocked"] = sorted(self.unlocked)
        if self.locked_screens: progress["locked_screens"] = self.locked_screens
        if self.host_faults: progress["host_faults"] = self.host_faults
        if self.no_verdicts or self.locked_screens or self.host_faults:
            progress["only_host_faults"] = self.only_host_faults
        if self.retrying: progress["retrying"] = list(self.retrying)
        if self.local_retry_lane is not None: progress["local_retry_lane"] = self.local_retry_lane
        if self.suspects and self.bisect_failures: progress["bisect_failures"] = sorted(self.bisect_failures)
        # A batch one of whose entries has settled can never be gated whole again.
        waiting = {entry["id"] for entry in self.queue.waiting()} if self.regated else set()
        regated = sorted(sorted(batch) for batch in self.regated if batch <= waiting)
        if regated: progress["regated"] = regated
        return progress

    def gated_before(self, applied):
        """Whether every entry of some batch that was gated again (regated) is in applied. A round picks its commits
        anew, so the same batch has another commit id each time and only its entries say that it is the same; and one
        that newer entries joined meanwhile still holds what failed. A half of it is another batch, with a second
        gate of its own."""
        entries = {entry["id"] for entry in applied}
        return any(batch <= entries for batch in self.regated)

    def look(self, host, said, here="the host"):
        """(pressure, one-minute load, where it was read) of a Mac: host, another Mac, by
        remote.pressure_there, or with host None this Mac, which here names. Another Mac that cannot be read gives
        this Mac's reading, saying so when that starts, in said, and again once it can be read."""
        if host is not None:
            try:
                busy, load = remote.pressure_there(host)
                if said.get("fallback"): self.say(f"{host}'s load can be read again: reading it")
                said["fallback"] = False
                return (None if busy is None else (busy[0], f"on {host}, {busy[1]}")), load, host
            except remote.Unavailable as error:
                if not said.get("fallback"):
                    self.say(f"{host}, where the lanes ran, cannot be read, so the wait reads this Mac's load instead: "
                             f"{error}")
                said["fallback"] = True
        return resources.pressure(), resources.one_minute_load(), here

    def unjudged_here(self, config):
        """Why running the failed lane's tests on this Mac would say nothing of them, or None: this Mac may not take the
        lane (remote.Eligibility). It is for a run that no admission places."""
        if self.failed_lane not in config.get("lanes", {}): return None
        try:
            settings = remote.settings_here()
            eligible = remote.Eligibility(self.queue.root, config, lane=self.failed_lane)
            if isinstance(settings, str): return settings if eligible.tools else None
            return eligible.refusal(None, settings)
        except (OSError, ValueError) as error: return f"whether this Mac may run it cannot be told ({error})"

    def rerun_environment(self):
        """The environment of a rerun of the failed lane's tests, which goes only where that lane may."""
        return {**self.run_environment(), **({remote.JUDGED_LANE: self.failed_lane} if self.failed_lane else {})}

    def retry_macs(self, config, runner):
        """([each eligible Mac, None for this one], why them) for the settle wait before a retry. Placement can
        change while the lane waits for admission, so each look reads capacity anew."""
        lanes, lane = config.get("lanes", {}), runner.lane_now[0] if runner.lane_now else None
        required = getattr(runner, "required_isolation", {}).get(lane)
        if lane in lanes and isinstance(required, isolation.Requirement):
            lanes = {**lanes, lane: {**lanes[lane], 'isolation': required._asdict()}}
        isolated = lane in lanes and "isolation" in lanes[lane]
        if lane is not None and lane == self.local_retry_lane and not isolated:
            return [None], f"this Mac for the next {lane} attempt after a confirmed host build-cache fault"
        if lane not in lanes: return [runner.ran_on], None
        try: hosts = farm.destinations()
        except ValueError: hosts = ()
        if isolated:
            return remote.retry_macs(() if lane == self.local_retry_lane else hosts, lanes, lane, lane in self.unlocked,
                                     vm_placement=isolation.effective_vm_policy(config, getattr(self, "protected", {}))["placement"])
        if not hosts: return [runner.ran_on], None
        if stays(lanes, lane): return [None], f"this Mac, since {lane} runs only there"
        # A foreground lane goes only to a Mac marked for it, where it waits for the screen, never by capacity.
        if lanes[lane].get("foreground"):
            return [runner.ran_on], f"where {lane} ran on a Mac that foreground lanes may take the screen of"
        return remote.retry_macs(hosts, lanes, lane, lane in self.unlocked,
                                 eligible=remote.Eligibility(self.queue.root, config, lane=lane))

    def settle(self, what, host=None, macs=None, removal=None):
        """None once the host has spare capacity by admission's test (resources.pressure), so that the retry of
        what gave no verdict does not meet the load that voided it; else, past SETTLE_LIMIT, why it has none.
        With host, another Mac, the test reads that Mac (look). macs, instead, says at each look which Macs
        to read and why them (retry_macs), all of which must have settled. It logs what it saw, and a stop
        request ends it as one ends a lane (processes.Interrupted). A rerun can also stop once removal sees an
        entry leave the queue."""
        start = reported = now()
        looks, seen, read = 0, None, None
        loads, said = [], {}
        while True:
            if processes.requested():
                raise processes.Interrupted(processes.requested(), f"while {what} waited for the host to settle")
            if removal is not None and removal.look():
                self.queue.note(lambda state: state.update(waiting=None, waitingSince=None))
                return f"{', '.join(removal.gone)} left the queue"
            hosts, why = macs() if macs else ([host], None)
            if not hosts: return why or "no eligible Mac"
            if hosts != read:
                if why: self.say(f"{what} next on {why}")
                # One-minute loads of different Macs are not one series.
                loads, read = [], hosts
            found = [self.look(each, said, "this Mac" if why else "the host") for each in hosts]
            busy, load, where = next((each for each in found if each[0] is not None), found[-1])
            if busy is None: where = " and ".join(each[2] for each in found)
            looks += 1
            if load is not None: loads.append(load)
            waited = now() - start
            span = (f"; one-minute load first {loads[0]:g}, highest {max(loads):g}, last {loads[-1]:g}"
                    if loads else "; the load average was unavailable")
            if busy is None:
                if looks > 1: self.say(f"{where} settled after {int(waited)}s and {looks} looks{span}: {what} again")
                if looks > 1: self.queue.note(lambda state: state.update(waiting=None, waitingSince=None))
                return None
            kind, reason = busy
            if looks == 1:
                self.say(f"{reason}: {what} again once {where} settles, waiting up to {SETTLE_LIMIT}s")
                self.queue.note(lambda state: state.update(
                    waiting=f"{where} to settle before {what} again, since {reason}", waitingSince=time.time()))
            elif (kind, where) != seen or now() - reported >= SETTLE_REPORT:
                self.say(f"still waiting after {int(waited)}s: {reason}")
                reported = now()
            seen = kind, where
            if waited >= SETTLE_LIMIT:
                self.say(f"{where} did not settle in {int(waited)}s and {looks} looks{span}")
                self.queue.note(lambda state: state.update(waiting=None, waitingSince=None))
                return f"{where} did not settle in {int(waited)}s ({reason})"
            delay = min(SETTLE_POLL, max(0, SETTLE_LIMIT - waited))
            if removal is not None:
                # Keep the pressure sampling interval, but notice removals as often as a running gate does.
                while delay > REMOVAL_POLL:
                    pause(REMOVAL_POLL)
                    delay -= REMOVAL_POLL
                    if removal.look(): break
                if removal.gone: continue
            pause(delay)

    def prepare(self, start=MAIN):
        """The worker's own checkout, made at start when it is new: origin/main, or the tip of the landing that creates
        main (first_landing). Locked, so that no sweep takes it for an abandoned worktree."""
        self.place(self.queue.main_checkout, self.checkout, self.queue.old_checkout, CHECKOUT_REASON, start)

    def place(self, repository, path, old, reason, start=MAIN):
        """A locked worktree of repository at path, made at start, origin/main unless said. One an earlier worker kept
        at old moves there, with the
        ignored inputs its lanes provisioned, when no process uses it: this worker holds the queue, so no gate
        of its own runs there, and a process that does, a lane an earlier worker left running among them, keeps
        it where it is. Then path is made afresh, and old stays, locked as retired, for `qk disk` to list.
        First, a checkout at path whose link a renamed folder broke is linked again, when it is proven to be this one
        (relink). Then each registration of repository locked with reason whose folder has gone is forgotten once its HEAD is
        landed (forget_gone): another queue's, from a temporary folder since deleted, or this one's own, which was
        listed and so never made again (vocaro/queuekeeper#356)."""
        self.relink(repository, path, reason)
        self.forget_gone(repository, path, reason)
        listed = text(repository, "worktree", "list", "--porcelain").splitlines()
        if f"worktree {path}" in listed: return
        if path.exists():
            why = worktree_links.explain(path)
            raise Hold(SESSION, f"{path} exists and is no worktree of {repository}: "
                       + (f"{why}, or move it aside for the queue to make it again" if why else "move it"))
        path.parent.mkdir(parents=True, exist_ok=True)
        if f"worktree {old}" in listed:
            why = self.move(repository, old, path)
            if why is None: return
            self.say(f"{old} stays where it is, {why}: making {path} afresh and leaving {old} for removal")
            # Relocked as retired, so that `qk disk` can show the owner that nothing needs it.
            git(repository, "worktree", "unlock", str(old), hooks=False)
            git(repository, "worktree", "lock", "--reason", f"{disk.RETIRED}: replaced by {path}", str(old), hooks=False)
        git(repository, "worktree", "add", "--detach", "--lock", "--reason", reason, str(path), start, hooks=False,
            check=True)

    def relink(self, repository, path, reason):
        """Link the checkout at path to repository again when renaming a folder broke its link and it is proven to be
        the one this queue keeps there (worktree_links.relink), saying so (vocaro/queuekeeper#675). Otherwise nothing
        changes, and what uses the checkout next says what is wrong with it."""
        if worktree_links.stale(path) is None: return
        try:
            common = text(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
            before = worktree_links.relink(common, path, reason)
        except (OSError, ValueError) as error:
            self.say(f"could not link {path} to {repository} again: {error}")
            return
        if before: self.say(f"linked {path} to {repository} again: it named {before}, which a renamed or moved folder left behind")

    def forget_gone(self, repository, path, reason):
        """Forget the registrations of repository locked with reason whose folders have gone (worktree_ownership.
        forget_gone), saying which. A failure changes nothing and stops nothing."""
        try: results = worktree_ownership.forget_gone(repository, (reason,), mine=path)
        except Exception as error:  # noqa: BLE001 -- what only tidies up never stops a round
            self.say(f"could not look for registrations of {repository} whose folders have gone: {error}")
            return
        for result in results:
            self.say(f"{result['outcome']} the registration of {result['path']} ({reason}): {result['why']}")

    def move(self, repository, old, new):
        """Move the worktree at old to new and return None, or say why not, with it left as it was."""
        try: users = disk.users(disk.census(), old)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return f"since whether a process uses it is unknown: {error}"
        if users: return f"since {disk.described((users[0], 'working directory, an open file or an argument'))}"
        names = {str(old), str(old.resolve())}
        # Twice --force moves a locked worktree, which stays locked, with the reason it had.
        moved = git(repository, "worktree", "move", "--force", "--force", str(old), str(new), hooks=False)
        if moved.returncode: return f"since `git worktree move` failed: {moved.stderr.strip() or 'no output'}"
        self.say(f"moved {old} to {new}")
        for hook in plugins.CHECKOUT_MOVED:
            try: cleared = hook(new, names)
            except Exception as error:  # noqa: BLE001 -- the checkout has moved, whatever a plugin makes of it
                self.say(f"could not clear what a build left in {new} that names {old}: {error}")
            else:
                for state in cleared: self.say(f"cleared {state}, which named {old}")
        return None

    def toolkit(self):
        """Run this round's lanes on the toolkit at origin/main, in a copy no session edits: a shared
        checkout that lags, or holds a session's changes, says nothing of the commits.
        Each worker has its own, so that moving it changes no other project's running
        gate. The toolkit's own queue tests its batch, and an explicit QUEUEKEEPER_ROOT stands.
        A copy that cannot be made or moved holds the queue, as a fetch of the project that keeps failing does.
        A copy at another commit than this worker's own code then replaces the worker with one started from it
        (move_to): what judges main, config.load among it, is the copy's code too, not the older code the worker was
        started from. The toolkit's own queue moves its worker the same way, to a copy of its own that no lane
        reads, since a running worker keeps the modules it loaded when follow moves the shared checkout under it
        (historical issue 177). A toolkit at origin/main that does not start, or that a worker moved to and
        stopped in before it finished a round, is not moved to (refuses): the worker goes on with its own code, and
        a project's lanes with the toolkit it was started from, so that the fix can land through this queue. A
        toolkit that is no repository, or an explicit root, keeps the code the worker runs.

        The toolkit's own queue puts off a move for one round when it keeps a stacked gate for the round to adopt
        (lagging). The landing that made the stack adoptable is the one the copy would move to, and the move, a new
        process, threw away every such stack before it was adopted: 30 of 30 on 2026-11-19, one after its gate's
        twenty minutes had passed (vocaro/queuekeeper#276). No lane of the toolkit's own reads the copy, which only
        the worker runs from, and the stack's lanes ran on the tip of that landing, from their own checkout. So the
        worker that gated the batch below the stack settles the stack too, starts no stack of its own meanwhile, and
        moves in the next round, lagging origin/main by that one landing at most. A project's lanes do read its copy
        (QUEUEKEEPER_ROOT), so a project's stack is still thrown away before its copy moves.

        A project's queue whose toolkit is installed from a release, its main checkout detached at a release tag
        such as v1.1.0 (git_state.release), follows that release instead of origin/main, with no fetch: the copy and
        the worker stay on the release's commit until the owner checks out another, as the install steps say to
        update, so that no landing on the toolkit's main reaches a project that installed a release
        (vocaro/queuekeeper#351). The copy is a worktree of the same repository, so a worker moved to it still
        finds the release through the main checkout. The toolkit's own queue always follows origin/main. A release
        that a package manager installed is kept in a repository at its tag in the same way, which each round first
        brings to the release installed now (packaged.refresh, vocaro/queuekeeper#679)."""
        self.environment = environment()
        self.lagging = None
        self.following = "origin/main"
        if copies.explicit(): return
        common = git(TOOLKIT_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common.returncode: return  # a toolkit that is no repository has no origin/main to follow
        own = common.stdout.strip() == text(self.queue.main_checkout, "rev-parse", "--path-format=absolute",
                                            "--git-common-dir")
        installed = Path(common.stdout.strip())
        # A release that a package manager installed since the last round is followed from this one.
        if packaged.is_store(installed.parent): packaged.refresh(installed.parent, self.say)
        tag = None if own or installed.name != ".git" else git_state.release(installed.parent)
        if tag:
            self.following = f"the release {tag}"
            head = text(installed.parent, "rev-parse", "HEAD")
        else:
            # The toolkit's own origin/main is the queue's, which the round has just fetched.
            if not own: reach(TOOLKIT_ROOT, *FETCH, say=self.say, check=True)
            head = text(TOOLKIT_ROOT, "rev-parse", MAIN)
        if self.code and head != self.code and self.refuses(head): head = self.code
        if own and (not self.code or head == self.code): return
        if own and self.stacked:
            self.lagging = head
            self.say(f"moving to the toolkit at {head[:12]}, origin/main, after this round, which settles the gate "
                     f"stacked on {self.stacked.base[:12]} with the toolkit at {self.code[:12]} that gated it, and "
                     "stacks nothing on it")
            return
        copy = self.queue.toolkit_copy(common.stdout.strip(), own)
        old = self.queue.old_checkout.with_name(f"{self.queue.old_checkout.name}-toolkit")
        self.place(TOOLKIT_ROOT, copy, old, TOOLKIT_REASON, start=head)
        # A stacked gate runs with the copy as it is: it is thrown away before the copy moves.
        if self.stacked and text(copy, "rev-parse", "HEAD") != head:
            self.drop_stacked(f"the toolkit copy moves to {head[:12]}")
        git(copy, "checkout", "--force", "--detach", head, hooks=False, check=True)
        git(copy, "clean", "-fdq", hooks=False, check=True)
        head = text(copy, "rev-parse", "HEAD")
        self.say(f"toolkit {head[:12]} in {copy}")
        if not own: self.environment = {**environment(), TOOLKIT_VARIABLE: str(copy)}
        if self.code and head != self.code: self.move_to(copy, head)

    def fetch_sibling(self, clone):
        if git(clone, "remote", "get-url", "origin").returncode == 0:
            reach(clone, *FETCH, say=self.say, check=True)

    def pin(self):
        """Pin, for this round, the folders beside the project that its plugins load from, as main's
        queuekeeper.json names them: at their declared revisions or their origin/main, in checkouts no session edits
        (pins.make), carried to every lane and the qk commands nested in them by QUEUEKEEPER_SIBLINGS. A lane
        otherwise loaded them from the shared checkouts beside the project as those stood when each command began, so
        that a landing there mid-round, or a session's edit, changed what the round's later lanes ran
        (historical issue 497). run_environment applies changes to exact pins when a gate tests a candidate.

        Queuekeeper's origin/main and a folder's need not work together: a change across both lands in two steps.
        So a set this Queuekeeper has not started with before is tried first, as the command every lane begins
        with, in the checkout at origin/main (pin_starts). One that does not start is not adopted: the round runs
        with the last working floating commits alongside its exact pins, and the next round tries again. With no such
        set, or when that does not start either, the queue holds, sending nothing back, as for a lane Queuekeeper
        could not start for (vocaro/queuekeeper#158)."""
        queue = self.queue
        self.environment = {key: value for key, value in self.environment.items() if key != pins.VARIABLE}
        self.pin_names, self.evaluated_pins = {}, {}
        try: self.pin_names = siblings_in(json.loads(config_source(queue.main_checkout, MAIN)))
        except (ValueError, AttributeError): return  # main's configuration is unreadable, which the round says itself
        names = self.pin_names
        if not names: return
        try: made = pins.make(queue.main_checkout, names, fetch=self.fetch_sibling)
        except pins.Unpinned as error:
            raise Hold(SESSION, f"a folder the project's plugins load from could not be pinned for the round: {error}")
        if not made: return
        if self.required_isolation:
            # The ordinary startup probe invokes the project's launcher. The isolated guest
            # must be the first place that the selected pins and the project's plugins start.
            self.environment.update(pins.exported(made))
            self.environment[pins.VARIABLE] = pins.encoded(made)
            return
        kit = git(self.toolkit_root(), "rev-parse", "HEAD")
        found = {"queuekeeper": kit.stdout.strip() if kit.returncode == 0 else None,
                 "siblings": {name: pin["commit"] for name, pin in made.items()}}
        said = ", ".join(f"{name} at {pin['commit'][:12]}" for name, pin in made.items())
        last = self.pins_started()
        if found != last:
            self.drop_stacked("the folders the project's plugins load from are pinned afresh")
            log = queue.logs / f"{time.strftime('%Y%m%d-%H%M%S')}-pins.log"
            if self.pin_starts(made, log) is False:
                held = (last or {}).get("siblings") or {}
                earlier = {name: (pins.clone(queue.main_checkout, name), held[name], None)
                           for name, pin in made.items() if name in held and "revision" not in pin}
                source = "from its sibling declarations" if any("revision" in pin for pin in made.values()) \
                    else "each at its origin/main"
                why = (f"Queuekeeper does not start in the project at origin/main with {said}, {source} "
                       f"({log.with_name(f'{log.stem}-start.log')})")
                if not earlier or all(made[name]["commit"] == commit for name, (_, commit, _) in earlier.items()):
                    raise Hold(SESSION, f"{why}, and no earlier set started: bring Queuekeeper and those folders to "
                                        "commits that work together, which no entry of this queue can do")
                try: made = pins.make(queue.main_checkout, names, earlier)
                except pins.Unpinned as error: raise Hold(SESSION, f"{why}, and the earlier set could not be had: {error}")
                again = queue.logs / f"{time.strftime('%Y%m%d-%H%M%S')}-pins-earlier.log"
                said = ", ".join(f"{name} at {pin['commit'][:12]}" for name, pin in made.items())
                if self.pin_starts(made, again) is False:
                    raise Hold(SESSION, f"{why}, nor with {said}, which the last set that started held "
                                        f"({again.with_name(f'{again.stem}-start.log')}): bring Queuekeeper and those "
                                        "folders to commits that work together, which no entry of this queue can do")
                self.say(f"{why}: this round runs with {said}, which the last set that started held, and the next "
                         "round tries origin/main again")
            else:
                (queue.directory / PINS_STARTED).write_text(json.dumps(found) + "\n")
        self.say(f"folders beside the project: {said}")
        self.environment = {**self.environment, pins.VARIABLE: pins.encoded(made)}

    def run_environment(self):
        """Use the exact declarations of the checkout being evaluated. Other siblings keep the
        round's selection, including when the base and candidate are tested in different checkouts."""
        try: names = project_siblings(self.checkout)
        except (OSError, ValueError, AttributeError):
            return {**self.environment, **self.round_variable()}  # The lane's own configuration check can report this.
        exact, baseline = sibling_revisions(names), sibling_revisions(self.pin_names)
        if not (exact or baseline): return {**self.environment, **self.round_variable()}
        made = pins.held(self.environment) or {}
        if names != self.pin_names:
            key = pins.encoded(names)
            if key not in self.evaluated_pins:
                self.evaluated_pins[key] = pins.make(self.queue.main_checkout, names, fetch=True, reuse=made,
                                                     say=lambda said: self.say(f"the evaluated tree loads {said}"))
            made = self.evaluated_pins[key]
        return {**self.environment, **pins.exported(made), pins.VARIABLE: pins.encoded(made), **self.round_variable()}

    def round_variable(self):
        """The variable that names the round and its entries, for the admissions of the lanes to say they are the
        queue's (resources.QUEUE_ROUND, vocaro/queuekeeper#459); none outside a round."""
        round_ = getattr(self, "round_label", None)
        return {resources.QUEUE_ROUND: round_} if round_ else {}

    def pins_started(self):
        """The last pin set this queue's worker started Queuekeeper with: {"queuekeeper", "siblings"}, or None."""
        try: found = json.loads((self.queue.directory / PINS_STARTED).read_text())
        except (OSError, ValueError): return None
        return found if isinstance(found, dict) and isinstance(found.get("siblings"), dict) else None

    def pin_starts(self, made, log):
        """Whether Queuekeeper starts in the project at origin/main with the pin set made, as starts says of the
        checkout as it is: True, False when it exits TOOL_NOT_STARTED, or None when it says neither. The checkout is
        reset to origin/main first, as the round's integration resets it next: what an earlier batch left there may
        be what does not start. While origin has no main (#10), the checkout stays as it is."""
        main = main_commit(self.queue.main_checkout)
        if main: self.reset(main)
        command = toolkit_command(self.checkout, ["--version"], self.toolkit_root())
        try:
            status_ = processes.run(command, cwd=self.checkout, log_path=log.with_name(f"{log.stem}-start.log"),
                                    timeout=START_LIMIT, env={**self.environment, pins.VARIABLE: pins.encoded(made),
                                                               **plugin_approval.for_work(self.checkout)})
        except (OSError, processes.TimedOut): return None
        return True if status_ == 0 else False if status_ == lane_results.TOOL_NOT_STARTED else None

    def refuses(self, head):
        """Why this worker does not move to the toolkit at head, origin/main, or None: a worker moved there before
        and stopped before it finished a round (MOVED), dying or holding, or head does not start (starts). Either
        would leave this queue with no worker that can land the fix; this worker's own code can."""
        why = ("a worker moved to it before and stopped before it finished a round" if self.moved() == head
               else starts(TOOLKIT_ROOT, head))
        if why: self.say(f"staying on the toolkit at {self.code[:12]}, which this worker was started from, rather "
                         f"than moving to {head[:12]}, {self.following}: {why}")
        return why

    def moved(self):
        """The toolkit commit the last worker's move went to while no worker started there has finished a round."""
        try: return json.loads((self.queue.directory / MOVED).read_text()).get("to")
        except (OSError, ValueError, AttributeError): return None

    def arrived(self):
        """A worker that a move started (move_to) has finished a round: later workers may move to its code too."""
        if self.code and self.moved() == self.code: self.unmoved()

    def unmoved(self):
        """Forget the last move: its toolkit finished a round (arrived), or never ran, as an exec that failed."""
        with contextlib.suppress(OSError): (self.queue.directory / MOVED).unlink()

    def move_to(self, copy, head):
        """Go on as a worker started from copy, the toolkit at origin/main, in place of this process: the same
        command as Queue.start's, this process's environment, and this worker's progress. The worker judged main
        with the code it was started from, which lags origin/main once the toolkit lands under it: on 2026-11-04
        ExampleLibrary's worker, from a checkout older than historical issue 168, landed a commit whose gate lane set
        `wholeHost`, a key the copy accepted, and then held the queue on it, as its own config module refused it,
        until a person resumed it. Nothing of a round is in flight here: it runs before
        the round's entries are touched, so every entry's state is on disk, and the new process inherits the worker's
        lock, which is never free between the two. One that returns is a failed exec, which holds."""
        self.say(f"moving to the toolkit at {head[:12]}, {self.following}, from {self.code[:12]}, which this worker "
                 "was started from: the next worker is started from the copy")
        self.drop_stacked("the worker moves to a newer toolkit")
        sys.stdout.flush()
        (self.queue.directory / MOVED).write_text(json.dumps({"from": self.code, "to": head, "at": time.time()}) + "\n")
        # The lock goes with the exec, as a copy of its descriptor that the new process inherits (kept_lock). Closed
        # with the exec and taken again by the new process, it was free for the seconds Python takes to start, and a
        # session's `qk land --wait` that looked then started a worker from the shared checkout, which took it: the
        # moved worker found it taken and exited without a word, and the other read the move as one that had
        # stopped (ExampleLibrary's and ExampleProject's, 2026-11-15 21:54, vocaro/queuekeeper#158).
        lock = getattr(self.queue, "lock", None)
        kept = os.dup(lock.fileno()) if lock is not None else None
        if kept is not None: os.set_inheritable(kept, True)
        variables = {**environment(), PROGRESS_VARIABLE: json.dumps(self.progress()),
                     **({LOCK_VARIABLE: str(kept)} if kept is not None else {})}
        try: execute(self.queue.command(copy), variables)
        except OSError:
            if kept is not None: os.close(kept)
            self.unmoved()
            raise
        if kept is not None: os.close(kept)
        self.unmoved()
        raise RuntimeError(f"the worker could not start itself again from {copy}")

    def toolkits_own(self):
        """Whether this is the toolkit's own queue: the toolkit running the worker is a checkout of its repository."""
        # Asked at every round and landing, and neither checkout becomes another repository's while the worker runs.
        asked = (TOOLKIT_ROOT, self.queue.main_checkout)
        if getattr(self, "own_toolkit", (None, None))[0] != asked:
            common = git(TOOLKIT_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.own_toolkit = asked, common.returncode == 0 and common.stdout.strip() == \
                text(self.queue.main_checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return self.own_toolkit[1]

    def follows(self):
        """Whether this queue fast-forwards its main checkout after a landing: the toolkit's own, which every
        session's queuekeeper reads, always, and a project's unless its main sets queue.followLandings to false, so
        that the sessions cut from its main checkout start current (owner's decision, vocaro/queuekeeper#159)."""
        if self.toolkits_own(): return True
        try: return config_at(self.queue.main_checkout, MAIN).get("queue", {}).get("followLandings", True) is not False
        except ValueError: return False

    def follow(self, quiet=False):
        """After a landing in a queue that follows (follows), the toolkit's own among them, fast-forward the shared checkout, the toolkit's main
        checkout, which every session's queuekeeper and the next worker read, to origin/main. Only when it is on main,
        clean, holds no commit of its own (one landed through the queue, whose change origin/main holds under another
        SHA, is not), is behind, and no process started from it still runs there, since
        such a run would mix two toolkits (owner's decision, historical issue 104). Otherwise it is left as it
        is, and the log says why; nothing of this holds the queue. One left only for such a run is deferred, which
        catch_up tries again; quiet, for those tries, says only a fast-forward."""
        shared = self.queue.main_checkout
        self.deferred = self.left = None
        self.holders, self.dirty_paths = [], []
        try:
            why = self.stays(shared)
            if why is None:
                before = text(shared, "rev-parse", "HEAD")
                # A commit made in the checkout and landed through the queue is on origin/main under another
                # SHA, so the checkout is not behind it but beside it: move main to origin/main, which holds
                # every change of its own (stays checked each by its patch).
                landed = git(shared, "merge-base", "--is-ancestor", before, MAIN).returncode != 0
                dropped = text(shared, "rev-list", "--count", f"{MAIN}..{before}") if landed else "0"
                moved = git(shared, "reset", "--keep", "--quiet", MAIN, hooks=False) if landed else \
                    git(shared, "merge", "--ff-only", "--quiet", MAIN, hooks=False)
                how = "`git reset --keep`" if landed else "`git merge --ff-only`"
                why = None if moved.returncode == 0 else f"{how} failed: {moved.stderr.strip() or 'no output'}"
                if why is None:
                    after = text(shared, 'rev-parse', 'HEAD')[:12]
                    self.say(f"moved {shared} from {before[:12]} to {after}, past {dropped} commit(s) of its own "
                             "that origin/main already holds by their changes" if landed else
                             f"fast-forwarded {shared} from {before[:12]} to {after}")
                    self.queue.note_left(None)
                    return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            why = str(error)
        self.left = why
        if why and why.startswith((IN_USE, UNKNOWN_USE)): self.deferred = why
        if why and not quiet:
            self.say(f"left {shared} as it is: {why}" + ("; tried again once nothing waits" if self.deferred else ""))
        self.record_left(shared, why, landing=not quiet)

    def unfollowed(self):
        """After a landing in a queue that does not follow (follows), record its main checkout as left behind when it
        is on main and behind origin/main, and remove the record otherwise. Nothing moves it, so a session the Claude
        app cuts from its main begins behind; status and doctor say so and how to have it followed. On 2026-11-26
        ExampleLibrary's checkout stayed 6 commits behind over five landings while status said nothing, since only follow
        wrote the record (vocaro/queuekeeper#159)."""
        shared = self.queue.main_checkout
        try:
            on_main = git(shared, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() == "main"
            behind = int(text(shared, "rev-list", "--count", f"HEAD..{MAIN}")) if on_main else 0
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError): return
        if not behind:
            self.queue.note_left(None)
            return
        before, now = self.queue.left_record() or {}, time.time()
        if before.get("cause") != "unfollowed": before = {}
        self.queue.note_left({
            "checkout": str(shared), "cause": "unfollowed", "reason": UNFOLLOWED, "behind": behind,
            "since": before["since"] if isinstance(before.get("since"), (int, float)) else now,
            "landings": int(before.get("landings") or 0) + 1, "updated": now})

    def start_postflight(self, commit):
        """Record lanes from the confirmed landed commit, independently of follow."""
        try:
            names = postflight.configured(config_at(self.queue.main_checkout, commit))
            if postflight.request(self.queue.directory, self.queue.main_checkout, commit, names, environment()):
                self.say(f"starting the postflight lanes {', '.join(names)} at {commit[:12]} after the landing, "
                         f"in the background; see {self.queue.logs / 'postflight.log'}")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            self.say(f"could not request postflight at {commit[:12]}: {error}")

    def record_left(self, shared, why, landing):
        """Record why follow left the shared checkout behind origin/main, for `qk queue status` and `qk queue doctor`
        (Queue.left_behind): its cause, the reason in words, its changed paths, how many commits behind it is, since
        when and over how many landings. A checkout found current, or not behind, has none (vocaro/queuekeeper#357)."""
        try: behind = int(text(shared, "rev-list", "--count", f"HEAD..{MAIN}")) if why else 0
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError): behind = None
        if behind == 0:
            self.queue.note_left(None)
            return
        cause = ("changes" if self.dirty_paths else "running" if why.startswith(IN_USE)
                 else "unknown" if why.startswith(UNKNOWN_USE) else "branch" if why.startswith("it is on ")
                 else "commits" if why.startswith("its HEAD ") else "other")
        before, now = self.queue.left_record() or {}, time.time()
        self.queue.note_left({
            "checkout": str(shared), "cause": cause, "reason": why, "behind": behind,
            "changed": len(self.dirty_paths), "paths": self.dirty_paths[:SHOWN_PATHS],
            "since": before["since"] if isinstance(before.get("since"), (int, float)) else now,
            "landings": int(before.get("landings") or 0) + (1 if landing else 0), "updated": now})

    def stays(self, shared):
        """Why the shared checkout is not fast-forwarded now, '' when it is current, or None."""
        branch = git(shared, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
        if branch != "main": return f"it is on {branch or 'a detached HEAD'}, not main"
        changed = changed_paths(shared)
        if changed:
            self.dirty_paths = [line[3:] for line in changed]
            return f"it has {len(changed)} changed or untracked path(s), such as {changed[0][3:]}"
        head, target = text(shared, "rev-parse", "HEAD"), text(shared, "rev-parse", MAIN)
        if head == target: return ""
        if git(shared, "merge-base", "--is-ancestor", head, target).returncode and self.unlanded(shared, head):
            own = self.unlanded(shared, head)
            return (f"its HEAD {head[:12]} has commits origin/main lacks, whose changes it does not hold either: "
                    f"{len(own)}, such as {own[0][:12]}")
        # What runs in a session's worktree inside it, or opens Git's own files, is not running from its tree; nor
        # is what names only the checkout itself, as every session names its project root (disk.runners, #182).
        # Sessions' worktrees are passed over by their folder too, so that a shell left naming one that has since
        # been removed holds nothing back (vocaro/queuekeeper#159).
        listed = text(shared, "worktree", "list", "--porcelain").splitlines()
        apart = [Path(line[len("worktree "):]) for line in listed[1:] if line.startswith("worktree ")]
        apart += [Path(shared) / SESSION_WORKTREES, Path(text(shared, "rev-parse", "--path-format=absolute", "--git-common-dir"))]
        try:
            processes = disk.census()
            users = disk.runners(processes, shared, apart, placed=loads_from_working_directory)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return f"{UNKNOWN_USE}: {error}"
        launchers = self.launchers(users)
        # A process that restarts itself once the checkout moves, as the dashboard's server, or is pinned to what
        # it loaded, as an Apple build wrapper while its build runs, holds nothing back (restartable,
        # vocaro/queuekeeper#159); nor does a shell that started one and waits on it (waiting_shells).
        moving = restartable.passed(shared)
        waiting = waiting_shells(processes, moving)
        users = [use for use in users if not (use[0].pid in launchers and use[1] == "argument")
                 and use[0].pid not in moving and not (use[0].pid in waiting and use[1] == "argument")]
        self.holders = users
        if users:
            named = "; ".join(f"PID {process.pid} ({process.command or process.args.split(' ')[0] or '?'}), "
                              f"{how} {path}" for process, how, path in users[:SHOWN_USERS])
            more = f"; and {len(users) - SHOWN_USERS} more" if len(users) > SHOWN_USERS else ""
            return f"{IN_USE}: {named}{more}"
        return None

    @staticmethod
    def launchers(users):
        """The PIDs of the signed queue launchers among users. The LaunchAgent runs the launcher with a worker's
        command as its arguments, which name the shared checkout (its src/python in a plist pinned or made before
        LAUNCHER_SCRIPT, its root as the fallback in one made since), and the launcher, a native program
        (src/python/queuekeeper/_native/queue-launcher), only spawns that command once and waits on it: by its arguments alone it would hold
        back the checkout, its own worker's included, as it did on 2026-11-10 and 2026-11-11 (historical issue 374,
        #384). The worker it started counts by its own arguments while it runs from the checkout, until move_to
        replaces it with a command from a toolkit copy; LAUNCHER_SCRIPT replaces itself with a worker that names only
        the toolkit it chose. Only the launcher's executable in an app that verifies as
        signed is passed over; any other process with such arguments still counts."""
        found = {}
        for process, _, _ in users:
            match = LAUNCHER_ARGUMENTS.match(process.args)
            if match: found.setdefault(match.group(1), []).append(process.pid)
        return {pid for app, pids in found.items() if signed_launcher(app) for pid in pids}

    @staticmethod
    def unlanded(shared, head):
        """The commits of head that origin/main lacks and whose change it does not hold either, by
        `git cherry`'s patch identity: what a commit made in the checkout and landed through the queue,
        which gives it another SHA, does not leave."""
        listed = text(shared, "cherry", MAIN, head).splitlines()
        return [line[2:] for line in listed if line.startswith("+ ")]

    def catch_up(self):
        """After the worker's rounds, while nothing waits, try follow again every FOLLOW_POLL seconds for as long as
        only a process running from the shared checkout, or a census that failed, keeps it behind, so that it moves
        as soon as the last such run ends (owner's decision, 2026-11-11, historical issue 384); such a run ends by
        itself (#182). A checkout left for any other reason is a person's to settle. An entry that arrives, or a
        hold, ends the tries at once: the next round's landing follows again and comes back here. The tries target
        origin/main as the last round fetched it, so the worker's own code cannot change under them. It looks once
        first, since a worker that moved to a newer toolkit after a landing (move_to) has not followed itself. The
        log says the deferral when it begins, when what holds the checkout changes and when it ends, not each try,
        and the round's account says what the worker waits for, which `qk queue status` shows."""
        if self.queue.held() or not self.follows(): return
        shared = self.queue.main_checkout
        self.follow(quiet=True)
        deadline = None if FOLLOW_LIMIT is None else time.monotonic() + FOLLOW_LIMIT
        told, since = None, time.time()
        try:
            while self.deferred and (deadline is None or time.monotonic() < deadline):
                if self.deferred != told:
                    self.say(f"left {shared} behind for now, trying again every {FOLLOW_POLL}s until it moves: "
                             f"{self.deferred}")
                    told = self.deferred
                    holders = described_holders(self.holders)
                    self.queue.note(lambda state: state.update(
                        waiting="the shared checkout to follow origin/main once nothing runs from it", waitingSince=since,
                        holders=holders, catchingUp=True))
                pause(FOLLOW_POLL)
                if self.queue.held() or self.queue.waiting():
                    if told: self.say(f"stops trying to move {shared}: "
                                      f"{'the queue is held' if self.queue.held() else 'an entry waits'}")
                    return
                self.follow(quiet=True)
            if self.deferred:
                self.say(f"left {shared} behind after {FOLLOW_LIMIT}s of tries: {self.deferred}")
            elif told and self.left:
                self.say(f"left {shared} as it is: {self.left}")
        finally:
            if told: self.queue.note(lambda state: state.update(waiting=None, waitingSince=None, holders=None,
                                                                catchingUp=None))

    def reset(self, commit):
        """Exactly commit's tracked files. Ignored inputs a lane provisioned stay for the next round."""
        # Most resets find neither under way, and each asked Git to abort both (vocaro/queuekeeper#588).
        if git_state.under_way(self.checkout):
            git(self.checkout, "cherry-pick", "--abort", hooks=False)
            git(self.checkout, "merge", "--abort", hooks=False)
        git(self.checkout, "checkout", "--force", "--detach", commit, hooks=False, check=True)
        git(self.checkout, "clean", "-fdq", hooks=False, check=True)

    def head(self):
        return text(self.checkout, "rev-parse", "HEAD")

    def landed_here(self, other):
        """Whether the queue landed other, an entry's record, and HEAD holds that landing."""
        return bool(other and other["state"] == LANDED and other.get("landedAs")) and \
            git(self.checkout, "merge-base", "--is-ancestor", other["landedAs"], "HEAD").returncode == 0

    def own_commits(self, entry, ahead):
        """entry's commits less those HEAD holds through another entry: one of ahead, applied before it, or one of
        those it holds commits of (built_on) that has since landed (vocaro/queuekeeper#644). The same commit is the
        same ID, or for a replayed entry the ID it was replayed from (commit_identities), never a commit that only
        looks alike."""
        holders, applied = list(ahead), {other["id"] for other in ahead}
        for identifier in entry.get("heldFrom", {}):
            if identifier in applied: continue
            other = self.queue.read(identifier)
            if self.landed_here(other): holders.append(other)
        held = set().union(*map(held_by, holders))
        return [commit for commit in entry["commits"] if not commit_identities(entry, commit) & held]

    def lost(self, entry, ahead, left):
        """Why entry cannot go on HEAD on account of an entry it holds commits of (built_on), or None. Its commits
        would otherwise land them although that entry was sent back, withdrawn or replaced, so it comes back, for
        its author to say again that they should land (vocaro/queuekeeper#644). ahead holds the entries applied
        before it; left, {ID: state} of those this integration left out. While that entry waits and is not ahead,
        entry goes on only when an option of qk land put it ahead, or has it checked without what waits."""
        applied = {other["id"] for other in ahead}
        for identifier, commits in entry.get("heldFrom", {}).items():
            if identifier in applied or left.get(identifier) == LANDED: continue
            other = self.queue.read(identifier)
            state = other["state"] if other else None
            if state == LANDED:
                if self.landed_here(other): continue
                gone = "which landed, but what it is put on does not hold that landing"
            elif state == FAILED: gone = "which failed and was sent back"
            elif state == CONFLICT: gone = "which was sent back as a conflict"
            elif state not in WAITING:
                gone = (f"which {other['replacedBy']} replaced" if other and other.get("replacedBy")
                        else "which was removed from the queue")
            elif identifier in left: gone = "which a round would send back"
            elif any(entry.get(option) for option in OPTIONS): continue
            else: gone = "which is not ahead of it"
            named = ", ".join(commit[:12] for commit in commits)
            return (f"{entry['tip'][:12]} holds {named} of {identifier}, {gone}, so nothing of it lands without your "
                    "say: land it again if those commits should land, or rebase them off the branch first")
        return None

    def pick(self, entry, ahead=(), add_only=None):
        """Cherry-pick entry's commits onto HEAD, less those HEAD already holds through another entry (own_commits).
        None when they apply, else why, with HEAD as it was. ahead holds the entries applied before it, which a
        conflict names too, so that its author knows what to wait for before rebasing (#130, conflict)."""
        before = self.head()
        self.kept = []  # each conflict it settled, which integrate records on the entry
        if entry.get("pullRequest"): return self.merge(entry, before, ahead)
        if add_only is None:
            add_only = self.add_only_objects()
        commits = self.own_commits(entry, ahead)
        for commit in commits:
            previous = self.head() if add_only else None
            picked = git(self.checkout, "cherry-pick", commit, hooks=False)
            if picked.returncode == 0:
                dispute = self.check_json_merge(commit, previous, add_only) if add_only else None
                if not dispute:
                    continue
                conflicted = [dispute[0]]
            else:
                try:
                    diff = git(self.checkout, "diff", "--name-only", "--diff-filter=U", "-z", check=True)
                    conflicted = diff.stdout.split("\0")[:-1]
                except UnicodeDecodeError:
                    # Git's quoted names still let a non-UTF-8 conflict come back.
                    conflicted = git_paths(self.checkout, "diff", "--name-only", "--diff-filter=U")
                if not conflicted and not git(self.checkout, "status", "--porcelain").stdout.strip():
                    # main already has this commit's change, as another route may have landed it.
                    git(self.checkout, "cherry-pick", "--skip", hooks=False, check=True)
                    continue
                kept, dispute = self.keep_conflicts(conflicted, f"{commits[0]}^", before, commit, add_only)
                if kept:
                    if git(self.checkout, "diff", "--cached", "--quiet").returncode == 0:
                        # Both sides may have added the same JSON keys with the same values.
                        git(self.checkout, "cherry-pick", "--skip", hooks=False, check=True)
                    else:
                        # -C keeps the commit's message and author without Git's conflict note.
                        git(self.checkout, "commit", "--no-verify", "-C", commit, hooks=False, check=True)
                    for description in kept:
                        self.kept.append(f"{commit[:12]}: {description}")
                        self.say(self.kept[-1])
                    continue
            hunks = self.hunks_of(conflicted)
            self.reset(before)
            self.conflicted = conflicted  # which Trial reads, to name the entries ahead that change those files
            self.hunks = hunks
            files = ", ".join(f"{path} ({dispute[1]})" if dispute and path == dispute[0] else path
                              for path in conflicted)
            whole = {other["id"] for other in ahead if holds_all(entry, other)}
            return self.conflict(commit, conflicted, files or picked.stderr.strip(), ahead, whole)
        return None

    def merge(self, entry, before, ahead):
        """Merge a pull request's head onto HEAD with a merge commit, which GitHub reads as the pull request's merge
        once main holds it (vocaro/queuekeeper#376). None when it merges, else why, with HEAD as it was. Unlike a
        replay, a conflict here is never settled: the pull request's author rebases it."""
        from .pull_requests import merge_message
        merged = git(self.checkout, "merge", "--no-ff", "--no-edit", "-m", merge_message(entry["pullRequest"]),
                     entry["tip"], hooks=False)
        if merged.returncode == 0: return None
        conflicted = git_paths(self.checkout, "diff", "--name-only", "--diff-filter=U")
        git(self.checkout, "merge", "--abort", hooks=False)
        self.reset(before)
        self.conflicted, self.hunks = conflicted, []
        return self.conflict(entry["tip"], conflicted, ", ".join(conflicted) or merged.stderr.strip(), ahead)

    def conflict(self, commit, conflicted, files, ahead, whole=frozenset()):
        """Why commit, of an entry behind ahead, did not apply in conflicted, files in words: what it conflicts with
        (historical issue 247). When no entry ahead changes a file in conflict, HEAD's files are origin/main's, so
        origin/main; when some do and origin/main holds those files as commit's parent did, those entries alone, by
        ID; otherwise origin/main and every entry ahead. An entry of whole, all of whose commits the entry holds, is
        part of what it was written on, so it is not named as in conflict with it. only_ahead holds those entries in
        the second case alone, the ones `qk land --wait` waits for; maybe_ahead, in the last, what Trial needs to
        say the second once it finds the entry applies to origin/main alone."""
        self.only_ahead, self.maybe_ahead = [], None
        if not ahead:
            return f"{commit[:12]} conflicts with origin/main, in {files}: rebase onto origin/main and add it again"
        touching = [other["id"] for other in ahead if other["id"] not in whole and set(conflicted) & set(git_paths(
            self.checkout, "diff", "--name-only", "--no-renames", f"{other['commits'][0]}^", other["tip"]))]
        if conflicted and not touching:
            return f"{commit[:12]} conflicts with origin/main, in {files}: rebase onto origin/main and add it again"
        if touching and not git(self.checkout, "diff", "--quiet", f"{commit}^", MAIN, "--", *conflicted).returncode:
            self.only_ahead = touching
            return conflict_ahead(commit, touching, files)
        if touching: self.maybe_ahead = (commit, touching, files)
        return (f"{commit[:12]} conflicts with what is ahead of it, origin/main and {', '.join(o['id'] for o in ahead)}, "
                f"in {files}: once those land, rebase onto origin/main and add it again")

    def hunks_of(self, conflicted):
        """What a conflict in progress leaves to name, before the reset: nothing for a round, whose send-back names the
        files; Trial names the hunks."""
        return []

    def blob(self, identifier):
        return subprocess.run(["git", "-C", str(self.checkout), "cat-file", "blob", identifier], capture_output=True,
                              check=True, stdin=subprocess.DEVNULL, env=environment(), timeout=GIT_TIMEOUT).stdout

    def add_only_objects(self):
        """A branch cannot opt into settling its own conflicts."""
        with contextlib.suppress(ValueError):
            return config_at(self.checkout, MAIN).get("queue", {}).get("addOnlyJson", {})
        return {}

    def path_blobs(self, path, revisions):
        return [git(self.checkout, "rev-parse", "--verify", "-q", f"{rev}:{path}").stdout.strip()
                for rev in revisions]

    def regular_blobs(self, path, revisions):
        blobs = []
        for revision in revisions:
            listed = git(self.checkout, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path).stdout
            meta, _, named = listed.partition("\t")
            if named != path + "\0" or not meta.startswith("100"):
                return None
            blobs.append(meta.split()[2])
        return blobs

    def stage_resolution(self, path, content):
        (self.checkout / path).write_bytes(content)
        git(self.checkout, "--literal-pathspecs", "add", "--", path, hooks=False, check=True)

    def json_dispute(self, path, key):
        return path, f"both sides add JSON key {json.dumps(key)} with different values"

    def check_json_merge(self, commit, previous, add_only):
        """Git may put additions on separate lines without noticing that their keys overlap."""
        try:
            changed = git(self.checkout, "--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z",
                          f"{commit}^", commit, "--", *add_only, check=True).stdout
        except UnicodeDecodeError:
            return None
        corrected = []
        for path in (path for path in changed.split("\0") if path in add_only):
            blobs = self.regular_blobs(path, (f"{commit}^", previous, commit, "HEAD"))
            if blobs is None:
                continue
            base, ahead, incoming, combined = blobs
            if base == ahead or base == incoming:
                continue
            content, key = add_only_json.merge(*map(self.blob, (base, ahead, incoming)), add_only[path])
            if key is not None:
                return self.json_dispute(path, key)
            if content is not None and not add_only_json.same(content, self.blob(combined)):
                corrected.append((path, content))
        if corrected:
            for path, content in corrected:
                self.stage_resolution(path, content)
            if git(self.checkout, "diff", "--cached", "--quiet", previous).returncode == 0:
                self.reset(previous)
            else:
                git(self.checkout, "commit", "--no-verify", "--amend", "--no-edit", hooks=False, check=True)
            paths = ", ".join(path for path, _ in corrected)
            self.kept.append(f"{commit[:12]}: kept JSON key additions from both sides of {paths}")
            self.say(self.kept[-1])
        return None

    def conflict_stages(self, path):
        """Index blobs when all three sides are the same kind of regular file."""
        stages = {}
        listed = git(self.checkout, "--literal-pathspecs", "ls-files", "-uz", "--", path, check=True)
        for line in listed.stdout.split("\0"):
            if line:
                mode, identifier, stage = line.split("\t", 1)[0].split()
                stages[stage] = mode, identifier
        if (set(stages) == {"1", "2", "3"} and len({mode for mode, _ in stages.values()}) == 1
                and stages["1"][0].startswith("100")):
            return [stages[stage][1] for stage in ("1", "2", "3")]
        return None

    def keep_conflicts(self, conflicted, start, before, commit, add_only):
        """Settle the whole cherry-pick only if every conflicted file can be resolved.

        Changelogs merge an entry's entire edit so a follow-up can reword its added line (#130).
        Configured JSON objects merge only key additions from the three current Git stages.
        """
        settled, changelogs, objects = {}, [], []
        for path in conflicted:
            stages = self.conflict_stages(path)
            if not stages:
                return [], None
            if path in add_only:
                # All three blobs must name this path in their original trees as well.
                versions = (f"{commit}^", "HEAD", commit)
                if self.path_blobs(path, versions) != stages:
                    return [], None
                settled[path], disputed = add_only_json.merge(*map(self.blob, stages), add_only[path])
                if disputed is not None:
                    return [], self.json_dispute(path, disputed)
                objects.append(path)
            elif Path(path).name.lower() == CHANGELOG:
                sides = [git(self.checkout, "rev-parse", "--verify", "-q", f"{rev}:{path}").stdout.strip()
                         for rev in (start, before, commit)]
                if not all(sides):
                    return [], None
                settled[path] = keep_both(*map(self.blob, sides))
                changelogs.append(path)
            else:
                return [], None
            if settled[path] is None:
                return [], None
        for path, content in settled.items():
            self.stage_resolution(path, content)
        kept = []
        if changelogs:
            kept.append(f"kept both sides of {', '.join(changelogs)}, the new lines first")
        if objects:
            kept.append(f"kept JSON key additions from both sides of {', '.join(objects)}")
        return kept, None

    def integrate(self, batch, base, below=(), exact_pull_requests=False):
        """The entries of batch that are now on top of base, in order; the rest are settled (left_out). below holds
        the entries that base already holds on top of origin/main, as for a stacked gate (Stack), which a conflict
        names as it does those of batch ahead of it. qk land's trial of a new entry runs this same code in a scratch
        checkout, settling nothing (Trial)."""
        self.reset(base)
        self.gating = ()
        applied = []
        add_only = self.add_only_objects()
        left = {}
        for entry in batch:
            if exact_pull_requests and entry.get("pullRequest"):
                how = None  # The hosted queue must preserve original ancestry, even when patches already match.
            else:
                how = contained(self.queue, self.checkout, base, entry["tip"])
            if how:
                left[entry["id"]] = LANDED
                self.left_out(entry, LANDED, landedAs=base, why=f"origin/main already holds it ({how})")
                continue
            why = self.lost(entry, [*below, *applied], left)
            # What an earlier entry's conflict left is not this one's.
            if why: self.conflicted, self.hunks, self.only_ahead, self.maybe_ahead = [], [], [], None
            else: why = self.pick(entry, [*below, *applied], add_only)
            if not why and self.kept: self.noted(entry, kept=self.kept)
            if why:
                self.say(f"{entry['id']}: {why}")
                left[entry["id"]] = CONFLICT
                self.left_out(entry, CONFLICT, why=why)
                continue
            applied.append(entry)
        self.gating = tuple(entry["id"] for entry in applied)
        return applied

    def left_out(self, entry, state, **fields):
        """What becomes of an entry that integrate does not put on top: the queue settles it."""
        self.queue.settle(entry, state, **fields)

    def noted(self, entry, **fields):
        """What integrate records of an entry it put on top, the conflicts it settled: in the queue."""
        self.queue.record(entry, **fields)

    def gate_ended(self, lane, round_name, status_, log, seconds=None, *, isolation_record=None, reused=None):
        """Tell the journal how a lane of a gate ended: its exit status, or WITHDRAWN for one stopped as its entries
        left the queue, and the Mac it ran on, where a record says. reused is the source of a pass used in place of a
        run (gate_reuse), which has no seconds, so that nothing counts it as one."""
        # Keep every exact gate log on each entry, including successful, custom and documentation lanes.
        # The live round stops naming it when the lane ends; a terminal session or cursor may resume later.
        with contextlib.suppress(OSError), self.queue.locked():
            for identifier in self.gating:
                entry = self.queue.read(identifier)
                if entry is None: continue
                reference = {"lane": lane, "path": str(log), "mac": self.ran_where.removeprefix(" on ") or None,
                             "status": status_, **({"reused": reused} if reused else {})}
                logs = [item for item in entry.get("logs", []) if item.get("path") != str(log)]
                entry["logs"] = [*logs, reference]
                self.queue.save(entry)
        details = {"reused": reused} if reused else {}
        if isolation_record:
            from . import environment_views
            details["isolation"] = environment_views.receipt(isolation_record, lane, status_)
        self.queue.emit("gate.ended", lane=lane, round=round_name, role=self.role, status=status_, log=str(log), **details,
                        mac=self.ran_where.removeprefix(" on ") or None,
                        seconds=None if seconds is None else round(seconds))

    def narrow(self, base, head, lanes, changed):
        """{lane: the test names its gate runs} for each of lanes, a batch's gate lanes, that main's settings let a function
        map narrow (function_map, vocaro/queuekeeper#378): a lane that sets testMap and runs qk unittest, for which a map of a
        recent commit says which test classes the batch's changes reach. A lane the map cannot say it for runs whole, and
        the worker says why. Only main's settings count, so a batch cannot narrow its own gate. The tests of a docs lane
        that the gate runs in its place (gate_held) are always among those it runs."""
        try: main = config_at(self.queue.main_checkout, base)
        except ValueError: return {}
        found, held = {}, gate_held(main, changed, affected_lanes(main, changed))
        self.ran_whole = {}
        required = Worker.isolation_for(self, isolation.working_tree(self.checkout), lanes)
        for lane in lanes:
            if lane in required: continue
            settings = main.get("lanes", {}).get(lane)
            enabled, limit = function_map.settings(settings)
            if not enabled or not isinstance(settings, dict) or "parallel" in settings: continue
            suite = suite_of(settings.get("command"))
            # A lane that is not qk unittest narrows only if a plugin's recorder records it (function_map.recorder_of).
            recorder = None if suite is not None else function_map.recorder_of(settings)
            if suite is None and (recorder is None or isinstance(recorder, function_map.PythonRecorder)): continue
            try:
                unread = lambda path: configuration.unread(main, path)
                always = {name: f"the {docs} lane's tests, for the documents the batch changes"
                          for docs, (gate, names) in held.items() if gate == lane for name in names}
                choice = function_map.choose(self.checkout, lane, head, suite, unread, limit, always=always) \
                    if suite is not None \
                    else function_map.choose_recorded(self.checkout, lane, head, recorder, unread, limit)
            except (function_map.Whole, OSError, ValueError, subprocess.SubprocessError, KeyError, IndexError) as error:
                self.say(f"{lane}: runs whole, not by a function map: {error}")
                self.ran_whole[lane] = str(error)
                continue
            found[lane] = choice
        return found

    def isolation_for(self, candidate, lanes):
        policy = isolation.operator(self.queue.main_checkout)
        for name, request in getattr(self, "required_isolation", {}).items():
            policy[name] = isolation.resolve(name, policy.get(name), request)
        return isolation.requirements(candidate, lanes, policy, protected=getattr(self, "protected", {}))

    def gate(self, lanes, round_name, where=(), cancel=None, quick=None, members=None, reuse=None, narrowed=None):
        """(status of the first of lanes that did not pass or 0, its log). ran_on is another Mac that ran
        that lane, by its dispatch's record (remote.dispatched), or None when it ran here or nowhere. A pass of
        the gate lane leaves its wall time, its own work and its wait for admission apart (budgets.timed), and the
        parts its log reports in self.measured, for the gate's budget (budgets.py). where is qk run's placement options
        for each lane, those that keep the second gate of a pair off the first gate's Mac (apart), and none
        otherwise, so that qk run chooses among every Mac. A set cancel ends the lane as its limit would
        (processes.Canceled), for a stacked gate thrown away (Stack) or a probe no longer needed (Beforehand): no
        verdict, recorded as CANCELED rather than unmeasured (vocaro/queuekeeper#302). So does an entry it tests that
        leaves the queue, as `qk queue remove` takes it out, and the gate then returns WITHDRAWN, with self.withdrawn
        naming those entries (Removal, historical issue 247). A lane that still waits to start is stopped in the same way for
        an entry qk land --front --no-gate put first (first_ungated), and the gate returns WITHDRAWN with self.ahead
        naming it (vocaro/queuekeeper#26). lane_now is (the lane running, when it began, where), by which a gate
        stacked on this one goes to another Mac (Worker.admitted_mac). quick names the lanes run unadmitted first
        (quick_lanes, Worker.quick): self.checks, which the round sets for its batch, unless given. Reuse holds the
        main policy and submitted entries of an ordinary batch whose candidates may satisfy a whole lane. unrun names
        the lanes after the one it stopped at, which finish_gate runs once that one's failed tests pass alone."""
        self.unrun, self.rest_options = [], {name: value for name, value in (
            ("members", members), ("narrowed", narrowed), ("quick", quick)) if value is not None}
        log, self.ran_on, self.measured, self.timed_out, self.ran_where = None, None, None, None, ""
        self.gate_executions = {}
        self.void_cause = None
        self.last_isolated_attempt = None
        self.failed_lane, self.failed_load, self.withdrawn, self.ahead = None, None, [], None
        self.stopped_note = ""
        self.failed_results = None
        self.failed_dispatch = self.failed_toolkit = None
        self.tooling = None
        self.pin_fetch_unavailable = False
        self.altered_files = self.altered_paths = None
        self.gate_host_fault = None
        self.gate_remote_host_fault = None
        self.gate_missing_tool = None
        self.gate_system_crash = None
        # Check every lane together, including gates beside this one, before the first quick command,
        # setup, reuse probe or invocation of the batch's scripts/qk.
        try: candidate = isolation.working_tree(self.checkout)
        except json.JSONDecodeError: candidate = {}
        required = self.isolation_for(candidate, lanes)
        self.required_isolation.update(required)
        if required:
            with self.queue.locked():
                for identifier in self.gating:
                    entry = self.queue.read(identifier)
                    if entry is None: continue
                    entry['isolationRequirements'] = {**entry.get('isolationRequirements', {}),
                                                      **{name: str(request) for name, request in required.items()}}
                    self.queue.save(entry)
        isolated_execution.check_queue(candidate, required, protected=getattr(self, "protected", {}))
        if required:
            # A provision inserted for an input probe or later native check belongs only to that
            # check. Earlier preflight lanes do not justify provisioning an isolated gate here.
            lanes = [lane for index, lane in enumerate(lanes) if not isinstance(lane, ImplicitProvision)
                     or any(after not in required for after in lanes[index + 1:])]
        removal = Removal(self.queue, self.gating, cancel, first=self.first_ungated)
        if quick is None: quick = self.checks
        for identifier in self.gating: self.queue.record({"id": identifier}, stopsWhenRemoved=REMOVAL_POLL)
        # A lane an earlier worker left recorded as running here ended with that worker (stopped_lane).
        stopped_lane.adopt(self.checkout)
        pending, rerun = collections.deque(lanes), {}  # rerun: lane -> what was set aside before it ran again
        whole = set()  # the lanes that ran whole and passed in this checkout, which alone clear its stops
        while pending:
            lane = pending.popleft()
            self.unrun = list(pending)
            if removal.look() and removal.gone:
                self.withdrawn = removal.gone
                self.say(f"{lane} not started, as {', '.join(removal.gone)} left the queue")
                return WITHDRAWN, log
            # Only this lane's own wait, once it runs, lets an entry go ahead of the gate (first_ungated).
            removal.ahead = None
            log = self.queue.logs / f"{round_name}-{lane}.log"
            # A lane run here logs to its own file, and one on another Mac to its dispatch's run.log. What an
            # earlier round left in the lane's own file is not this one's.
            lane_log = self.checkout / ".build/queuekeeper" / lane / "run.log"
            with contextlib.suppress(OSError): lane_log.unlink()
            lane_wait.remove(lane_wait.path_of(self.checkout, lane))
            shutil.rmtree(lane_log.parent / "lanes", ignore_errors=True)
            tested = self.head()
            self.say(f"{lane} on {tested[:12]}")
            self.queue.emit("gate.began", lane=lane, round=round_name, role=self.role, head=tested,
                            entries=list(self.gating))
            self.last_isolated_attempt = None
            if lane in required:
                status_ = self.isolated_gate(lane, required[lane], round_name, log, tested, where, removal, cancel)
                if status_:
                    self.failed_lane = lane
                    return status_, log
                continue
            try: env = self.run_environment()
            except pins.Unpinned as error:
                self.pin_fetch_unavailable = isinstance(error, pins.FetchUnavailable)
                log.write_text(f"{lane_results.TOOL_SAID}Unpinned: {error}\n")
                self.failed_lane, self.tooling = lane, self.tool_said(log, False)
                self.gate_ended(lane, round_name, lane_results.TOOL_NOT_STARTED, log)
                return lane_results.TOOL_NOT_STARTED, log
            if lane in quick:
                # In the round's account while it runs, as any lane is, with no wait to read (GateWatch).
                watch = GateWatch(self, lane, time.time(), log)
                try: status_ = self.quick(lane, log, removal)
                finally: watch.finish()
                if status_ is not None:
                    self.gate_ended(lane, round_name, status_, log)
                    if not status_: status_ = self.unaltered(lane, tested, log)
                    if not status_: continue
                    self.failed_lane = lane
                    # The check is Queuekeeper's own command, so its exit is Queuekeeper's and leaves no receipt.
                    if status_ == lane_results.TOOL_NOT_STARTED: self.tooling = self.tool_said(log, False)
                    return status_, log
            if (reuse and lane in reuse[0].get("queue", {}).get("reuseGate", {})
                    and lane not in quick and lane not in (members or {})):
                config, entries = reuse
                toolkit = env.get(TOOLKIT_VARIABLE) or (
                    self.checkout if (self.checkout / "src/python/queuekeeper/cli.py").is_file() else TOOLKIT_ROOT)
                probing = {**env, remote.QUEUE_GATE: "1", PROJECT_CHECKOUT_VARIABLE: project_checkout(self.checkout)}
                source = gate_reuse.reusable(self.checkout, config, lane, entries, tested, toolkit, probing)
                if not source and (earlier := self.round_passes.get(lane)):
                    source = gate_reuse.from_round(self.checkout, config, lane, earlier, tested, toolkit, env,
                                                   probing, self.round_account["conditions"])
                    if not source:
                        self.say(f"{lane}: runs again: its pass in round {earlier.get('round')} could not be verified "
                                 "for this round")
                if source:
                    line = f"{lane}: {gate_reuse.words(source)}"
                    log.write_text(line + "\n")
                    if status_ := self.unaltered(lane, tested, log):
                        self.failed_lane = lane
                        self.gate_ended(lane, round_name, status_, log)
                        return status_, log
                    self.ran_where = ""
                    self.reused_gates[lane] = source
                    self.say(line)
                    self.queue.note(lambda state: state.setdefault("reused", {}).update({lane: source}))
                    self.gate_ended(lane, round_name, 0, log, reused=source)
                    continue
            began = time.time()  # wall clock, to match the dispatch records' start times
            started = time.monotonic()  # for the gate's measured duration
            placed = tuple(where)
            retry_here = not placed and lane == self.local_retry_lane and self.retrying == tuple(self.gating)
            # Nor does a pass on another Mac say anything of what a stopped lane left here.
            if retry_here or (lane in rerun and not placed): placed = ("--here",)
            self.lane_now = (lane, began, placed)
            admission = Admission(self.checkout, lane, began).start() if lane == budgets.GATE else None
            sampler = BusySampler(self.checkout, lane, began, admission).start() if lane == budgets.GATE else None
            loads = LoadSampler(self.checkout, lane, began).start()
            # A lane a locked screen left without a verdict goes only to a Mac whose screen reads unlocked (#293).
            screen = ["--unlocked-screen"] if lane in self.unlocked else []
            self.sent_unlocked = bool(screen)
            if screen: self.say(f"{lane}: only on a Mac whose screen reads unlocked, since a locked screen left its "
                                "last run without a verdict")
            # The project's launcher, or the toolkit's own qk where it has none (vocaro/queuekeeper#108).
            # Of a lane group, only the lanes the batch's paths select by their inputs, as the group's arguments
            # (group_members); members is given only by a caller that chose them for the paths these lanes test.
            only = (members or {}).get(lane)
            chose = (narrowed or {}).get(lane)
            if only: self.say(f"{lane}: only {', '.join(only)} of its lanes, which main's lane inputs select for "
                              "the batch's paths")
            elif chose:
                only = chose.get("arguments") or chose["names"]
                self.say(f"{lane}: only {function_map.said(chose)}")
                self.narrowed[lane] = {key: chose[key] for key in ("selected", "total", "map", "behind", "left")}
                note = self.queue.logs / f"{round_name}-{lane}-selection.json"
                with contextlib.suppress(OSError):
                    note.write_text(json.dumps({**self.narrowed[lane], "names": chose["names"][:50],
                                                "why": chose["why"]}, indent=2) + "\n")
                env = {**env, function_map.SELECTION_VARIABLE: str(note)}
            command = toolkit_command(self.checkout, ["run", *placed, *screen, lane, *(["--", *only] if only else [])],
                                      self.toolkit_root())
            if lane == DOCS and not self.has_lane(lane):
                self.say(f"{lane}: the project has no {lane} lane, so qk run runs the toolkit's: "
                         f"{shlex.join(self.implicit(lane))}")
            watch = GateWatch(self, lane, began, log).start()
            if lane != PROVISION: stopped_lane.begin(self.checkout, lane, began)
            try:
                try:
                    status_ = processes.run(command, cwd=self.checkout, log_path=log, timeout=LANE_LIMIT,
                                            env={**env, remote.QUEUE_GATE: remote.QUEUE_GATE_RETRY_HERE
                                                 if retry_here else "1"}, cancel=removal)
                finally: watch.finish()
            except processes.TimedOut as error:
                loads.stopped.set()
                if sampler: sampler.stopped.set()
                if admission: admission.stopped.set()
                self.unlocked.discard(lane)
                if retry_here: self.local_retry_lane = None
                self.ran_on = remote.dispatched(self.checkout, lane, began)
                self.ran_where = self.mac(lane, began)
                if isinstance(error, processes.Canceled) and removal.ahead:
                    stopped_lane.finished(self.checkout)  # it never started its work
                else:
                    self.lane_stopped(lane, began, error, removal)
                if isinstance(error, processes.Canceled) and removal.gone:
                    self.withdrawn = removal.gone
                    self.say(f"{lane}: stopped{self.ran_where}, as {', '.join(removal.gone)} left the queue")
                    self.gate_ended(lane, round_name, WITHDRAWN, log, time.monotonic() - started)
                    return WITHDRAWN, log
                if isinstance(error, processes.Canceled) and removal.ahead:
                    self.ahead = removal.ahead
                    self.say(f"{lane}: stopped before it started, as {self.stopped_for()}")
                    self.gate_ended(lane, round_name, WITHDRAWN, log, time.monotonic() - started)
                    return WITHDRAWN, log
                if isinstance(error, processes.Canceled) and cancel is not None and cancel.is_set():
                    # Thrown away on purpose, which says nothing of the lane: no verdict, but not unmeasured either.
                    self.say(f"{lane}: canceled{self.ran_where}: {error}")
                    self.gate_ended(lane, round_name, CANCELED, log, time.monotonic() - started)
                    return lane_results.UNMEASURED, log
                self.timed_out = f"{lane} reached its limit: {error}"
                self.say(f"{lane}: unmeasured: {error}")
                self.gate_ended(lane, round_name, lane_results.UNMEASURED, log, time.monotonic() - started)
                return lane_results.UNMEASURED, log
            except BaseException:
                loads.stopped.set()
                if sampler: sampler.stopped.set()
                if admission: admission.stopped.set()
                raise
            loads.stopped.set()
            ended = time.monotonic()
            if status_ < 0:
                # qk run ends each lane it runs with its summary, even one it is told to stop. One a signal ended
                # before that, as SIGKILL or a stop it forwards does, judged nothing, and its log names no test: a
                # verdict there sent an entry back for no failure of its own (vocaro/queuekeeper#373).
                name = next((each.name for each in signal.Signals if each == -status_), f"signal {-status_}")
                stopped = f"qk run {lane} ended by {name} before its summary"
                with contextlib.suppress(OSError), log.open("a") as kept: kept.write(f"\nqueuekeeper: {stopped}\n")
                self.timed_out = f"{stopped}, so it gave no verdict"
                self.say(f"{lane}: unmeasured: {stopped}")
                if lane != PROVISION: stopped_lane.stopped(self.checkout, lane, began, stopped)
                status_ = lane_results.UNMEASURED
            ran, self.ran_on = remote.dispatch(self.checkout, lane, began)
            if (remote.GATE_OFFER_HOSTS in placed and status_ in (2, lane_results.TOOL_NOT_STARTED)
                    and ran is None and not self.mac(lane, began)):
                # A candidate may launch an older qk that refuses the scope before it can run the lane.
                status_ = resources.BUSY
            # It ran, unless no Mac admitted it or a host's configuration stopped it: it is placed as before next.
            if status_ not in UNRUN:
                self.unlocked.discard(lane)
            if retry_here and status_ != resources.BUSY: self.local_retry_lane = None
            # What the lane printed: here in its own file; on another Mac in its dispatch's run.log, whose qk
            # unittest summary names the failed tests that rerun reruns alone.
            printed = lane_log if ran is None else ran / "run.log"
            if isinstance(lane, ImplicitProvision) and status_ and status_ not in NO_VERDICT:
                mac = self.ran_on or f"this Mac ({offload_host.mac_name()})"
                with contextlib.suppress(OSError), log.open("a") as kept:
                    kept.write(f"\nqueuekeeper: remaining checks not run: {mac} {remote.UNPROVISIONED}: "
                               f"the standalone provision lane exited {status_}; its log is {printed}\n")
                status_ = remote.MISCONFIGURED
            remote_failure = ran is not None and status_ and status_ not in NO_VERDICT
            dispatch_output, lane_text = "", ""
            if remote_failure:
                with contextlib.suppress(OSError):
                    dispatch_output = log.read_text(errors="replace")
            with contextlib.suppress(OSError), log.open("a") as kept:
                lane_text = printed.read_text(errors="replace")
                kept.write(lane_text)
            member_log, group_assertions = self.read_group(lane, printed.parent / "lanes", log,
                                                           include_swift=remote_failure)
            self.ran_where = self.mac(lane, began)
            busy = sampler.finish() if sampler else {}
            admitted = admission.finish() if admission else None
            self.say(f"{lane} exited {status_}{self.placed(lane, began)}")
            self.gate_ended(lane, round_name, status_, log, ended - started)
            if status_ >= 0: stopped_lane.finished(self.checkout)
            if (status_ and status_ not in UNITTEST_RERUN_NO_VERDICT and ran is None and lane not in rerun
                    and (aside := self.set_aside_for(lane, log))):
                # What a stopped lane may have left part-written is aside: the lane runs once more before any
                # entry is blamed for its failure (vocaro/queuekeeper#438).
                rerun[lane] = aside
                pending.appendleft(lane)
                continue
            if not status_: status_ = self.unaltered(lane, tested, log, ran)
            if status_ and self.altered_files is not None:
                self.failed_lane = lane
                return status_, log
            if status_:
                self.failed_lane = lane
                if lane in rerun:
                    self.stopped_note = f"{rerun[lane]}, and it failed again"
                    with contextlib.suppress(OSError), log.open("a") as kept:
                        kept.write(f"\nqueuekeeper: {self.stopped_note}\n")
                if status_ == lane_results.UNMEASURED \
                        and (fault := gate_fault_receipt(ran, lane_log, tested, began)) is not None:
                    self.gate_host_fault = log
                    if fault.get("hostFaultKind") == plugins.HOST_MISSING_TOOL:
                        self.gate_missing_tool = (log, " ".join(str(fault.get("error")).split()))
                    if ran is not None and self.ran_on and gate_host_fault(
                            ran, lane_log, tested, began, receiver=(self.ran_on, lane)):
                        self.gate_remote_host_fault = log
                    crash = gate_system_crash(ran, lane_log, tested, began)
                    if crash is not None: self.gate_system_crash = (log, lane, tested, crash)
                # Its results folder came back beside what it printed, here or from another Mac.
                self.failed_results = printed.parent / "results"
                self.tooling = self.tool_unstarted(lane, began, status_, ran, log)
                if ran is not None and status_ == lane_results.UNMEASURED:
                    if stop := lane_report.interruption(lane_report.source_receipt(ran).get("result"), lane_text):
                        self.failed_dispatch = (log, {"directory": str(ran), "interruption": stop,
                                                      "excerpt": [lane_report.interruption_reason(stop)]})
                if status_ not in NO_VERDICT:
                    if not only:
                        self.failed_toolkit = gate_toolkit(printed.parent, tested, began, ran is not None,
                                                           ("failed", "build-failed"))
                    self.failed_load = loads.finish(self.ran_on)
                    if remote_failure:
                        swift_assertions = swift_test_assertions(lane_text) if member_log is None else group_assertions
                        # A sharded simulator run can name its failures only in the returned results.
                        recorded = lane_report.recorded_assertions(lane_report.records(self.failed_results))
                        swift_assertions = list(dict.fromkeys([*swift_assertions, *recorded]))
                        excerpt = failed_lane_excerpt(lane_text if member_log is None else member_log,
                                                      dispatch_output, lane, swift_assertions)
                        self.failed_dispatch = (log, {"directory": str(ran), "excerpt": excerpt})
                        with contextlib.suppress(OSError), log.open("a") as kept:
                            kept.write("\n" + "\n".join([*group_assertions, *recorded, *dispatch_logs(ran)]) + "\n")
                return status_, log
            if lane in rerun: self.reran_after_stop(lane, log, rerun[lane])
            if ran is None and not only: whole.add(str(lane))
            if not only:
                # A whole pass refreshes the lane's function map, brought back from another Mac if it ran there.
                with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError, function_map.Whole):
                    function_map.keep(self.checkout, str(lane), tested, printed.parent / "results" / function_map.MAP_FILE)
            if not only and (revision := gate_toolkit(printed.parent, tested, began, ran is not None, ("passed",))):
                self.gate_executions[lane] = {"testedRevision": tested, "toolkitRevision": revision}
                if (reuse and self.round_account and ran is None and lane not in rerun
                        and lane in reuse[0].get("queue", {}).get("reuseGate", {})
                        and (passed := gate_reuse.lane_pass(self.checkout, lane, tested, printed.parent, round_name, log))):
                    self.round_ran[str(lane)] = passed
            if lane == budgets.GATE:
                with contextlib.suppress(OSError):
                    # The budget keeps whole-host samples even when host-wide CPU reaches the busy limit.
                    if busy and self.whole_host(lane): busy["wholeHost"] = True
                    self.measured = {**budgets.timed(ended - started, admitted, began),
                                     "parts": budgets.parts(log.read_text(errors="replace"))[:budgets.KEPT_PARTS], **busy}
                if self.measured: self.say(f"{lane} took {budgets.time_words(self.measured)}; {budgets.busy_words(busy)}")
                said = self.results_named(lane, ran, began)
                if said:
                    with contextlib.suppress(OSError), log.open("a") as kept: kept.write(said + "\n")
                    self.say(said)
                    if self.measured: self.measured.update(results=said, log=str(log))
        stopped_lane.passed(self.checkout, whole)
        return 0, log

    def isolated_gate(self, lane, request, round_name, log, tested, where, removal, cancel):
        """Run the entire lane via the worker's trusted supervisor, never the candidate launcher."""
        dispatch = secrets.token_hex(16)
        receipt_path = isolation_receipts.path_of(self.checkout, dispatch)
        placement = {'here': '--offload-only' not in where and '--offload-wait' not in where,
                     'if_free': '--if-free' in where or '--offload-only' in where, 'entries': list(self.gating),
                     'vmPolicy': isolation.effective_vm_policy(isolation.working_tree(self.checkout), getattr(self, 'protected', {}))}
        if '--here' in where: placement['hosts'] = []
        if remote.GATE_OFFER_HOSTS in where:
            placement['hosts'] = json.loads(where[where.index(remote.GATE_OFFER_HOSTS) + 1])
        try:
            env = self.run_environment()
        except pins.Unpinned as error:
            log.write_text(f"queuekeeper: isolated inputs unavailable: {error}\n")
            self.gate_ended(lane, round_name, lane_results.UNMEASURED, log)
            return lane_results.UNMEASURED
        if excluded := env.get(remote.QUEUE_GATE_EXCLUDE):
            placement['hosts'] = [host for host in placement.get('hosts', farm.destinations()) if host != excluded]
        # -I prevents the candidate's Python path or current directory from selecting the supervisor.
        toolkit = str(TOOLKIT_ROOT)
        bootstrap = ('import sys; sys.path.insert(0, sys.argv.pop(1)); '
                     'from queuekeeper.checkout import activate; activate(sys.argv[2]); '
                     'from queuekeeper.isolated_execution import queue_main; sys.exit(queue_main(*sys.argv[1:]))')
        command = [sys.executable, '-I', '-c', bootstrap, str(Path(toolkit) / 'src/python'),
                   str(self.checkout), toolkit, str(lane), str(request), dispatch, json.dumps(placement)]
        began = time.time()
        self.lane_now = lane, began, tuple(where)
        watch = GateWatch(self, lane, began, log, environment=request, dispatch=dispatch).start()
        self.ran_on, self.ran_where = None, ''
        self.void_cause = None
        status_ = lane_results.UNMEASURED
        try:
            status_ = processes.run(command, cwd=self.checkout, log_path=log, timeout=LANE_LIMIT,
                                    env=env, cancel=removal)
        except processes.Canceled:
            if removal.gone:
                self.withdrawn = removal.gone
                status_ = WITHDRAWN
            elif removal.ahead:
                self.ahead = removal.ahead
                status_ = WITHDRAWN
            else: status_ = CANCELED if cancel is not None and cancel.is_set() else lane_results.UNMEASURED
        except (OSError, processes.TimedOut) as error:
            self.void_cause = f'isolated supervisor interrupted: {error}; inspect the original dispatch before retrying'
        finally: watch.finish()
        try: record = json.loads(receipt_path.read_text())
        except (OSError, ValueError) as error:
            # The supervisor writes a receipt before it sends a Mac anything (isolation_receipts.begin), so one stopped
            # with none was still waiting for a Mac, and no VM can be left.
            waited = isinstance(error, FileNotFoundError) and status_ in (WITHDRAWN, CANCELED)
            record = {'dispatch': dispatch, 'requested': str(request),
                      'state': 'not-started' if waited else 'not-confirmed', 'exitStatus': status_}
        self.last_isolated_attempt = record
        if record.get('physicalHost'):
            self.ran_where = f" on {record['physicalHost']}"
        if status_ not in (WITHDRAWN, CANCELED, resources.BUSY):
            if not isolation_receipts.verified(record, lane, request, tested, dispatch, vm_policy=placement['vmPolicy']) or status_ != record.get('exitStatus'):
                status_ = lane_results.UNMEASURED
            elif status_ == 0:
                self.gate_executions[lane] = {'testedRevision': tested, 'toolkitRevision': record['workload']['toolkit'],
                                               'isolation': record}
        if status_ == lane_results.UNMEASURED:
            self.void_cause = (f"isolated {request} dispatch {dispatch}: {record.get('stage', record['state'])}; "
                               'inspect the original attempt with qk doctor --isolation')
        with self.queue.locked():
            for identifier in self.gating:
                entry = self.queue.read(identifier)
                if entry is None: continue
                attempt = {**record, 'lane': lane, 'round': round_name, 'log': str(log), 'status': status_}
                entry['environmentAttempts'] = [*entry.get('environmentAttempts', []), attempt]
                self.queue.save(entry)
        self.gate_ended(lane, round_name, status_, log, time.time() - began, isolation_record=record)
        return lane_results.UNMEASURED if status_ == CANCELED else status_

    def lane_stopped(self, lane, began, error, removal):
        """Stop a dead dispatcher's remote run, then record how lane was stopped (stopped_lane)."""
        # Supervision can end the dispatcher's SSH child before it carries the stop across the connection.
        # A journaled run outlives that connection: recover it now, not at the next worker or dispatch.
        # Only proven-dead dispatcher identities are stopped; a live sender's work is left alone.
        remote.stop_dead_dispatches()
        if lane == PROVISION: return
        how = (f"stopped as {', '.join(removal.gone)} left the queue" if removal.gone
               else "stopped for a stack or probe thrown away" if isinstance(error, processes.Canceled)
               else f"stopped at its limit: {error}")
        stopped_lane.stopped(self.checkout, lane, began, how)

    def set_aside_for(self, lane, log):
        """Of a lane that failed here, what was set aside before it runs once more: a sentence, or None when no lane
        was stopped in this checkout since a whole gate passed here or nothing a stopped lane wrote is left to set aside.
        The failed run's log stays beside the new one's as its own file (vocaro/queuekeeper#438)."""
        found = stopped_lane.stops(self.checkout)
        if not found: return None
        try: folder, moved = stopped_lane.set_aside(self.checkout, found)
        except (OSError, subprocess.SubprocessError) as error:
            self.say(f"{lane} failed after a lane was stopped here, and what that lane wrote could not be set aside: {error}")
            return None
        if not moved: return None
        first = log.with_name(f"{log.stem}-before-set-aside.log")
        with contextlib.suppress(OSError): shutil.copyfile(log, first)
        words = (f"A lane was stopped in this checkout before ({stopped_lane.words(found)}), so "
                 f"{moved} ignored {'file' if moved == 1 else 'files'} it wrote {'was' if moved == 1 else 'were'} set "
                 f"aside in {folder} and {lane} ran again")
        self.say(f"{lane} failed: {words}; its first run's log is {first}")
        return words

    def reran_after_stop(self, lane, log, words):
        """Say, in the log and the records of the entries gating, that lane passed only once the files a stopped lane
        wrote were set aside: the failure it gave first may have been a real one that the files' absence hides."""
        said = f"{words} and passed"
        with contextlib.suppress(OSError), log.open("a") as kept: kept.write(f"\nqueuekeeper: {said}\n")
        self.say(f"{lane}: {said}")
        for identifier in self.gating: self.queue.record({"id": identifier}, stoppedLane=said)

    def unaltered(self, lane, tested, log, ran=None):
        """0 when lane, which passed on tested, left the tracked tree as it found it, here and, when ran names its
        dispatch, on the Mac that ran it; else ALTERED, with self.altered_files saying what changed, which the batch's
        rejection names (rejection_facts). The queue pushes tested, so a lane that rewrote it ran on a tree that would
        not land."""
        where, files = "", altered(self.checkout, tested)
        if not files and ran is not None:
            files = altered_remotely(ran)
            if isinstance(files, str):
                self.say(f"{lane}: what it changed on {self.ran_on or 'another Mac'} is unknown, as {files}")
                files = []
            elif files: where = f" on {self.ran_on or 'another Mac'}"
        if not files: return 0
        self.altered_files = altered_words(lane, files, where)
        self.altered_paths = (files, where)
        self.say(self.altered_files)
        with contextlib.suppress(OSError), log.open("a") as kept: kept.write(f"\nqueuekeeper: {self.altered_files}\n")
        return ALTERED

    def main_alters(self, base, round_name, config):
        """The hold's reason when the lane that changed the tree a gate tested (unaltered) changes origin/main's, base,
        too, without the batch, or None when it does not or that cannot be told: the change is then main's, from its
        own configuration or files, such as a formatter lane that rewrites files main already has, and a bisect would
        send back every entry, one by one, for what none of them brings (vocaro/queuekeeper#264). It runs the lane
        once at base in this checkout, as any gate's lane runs, here or on another Mac, and leaves the checkout, and
        what the failed gate recorded, as it found them."""
        lane, head = self.failed_lane, self.head()
        if not lane or not base or head == base or not self.altered_files: return None
        kept = {name: getattr(self, name, None) for name in (
            "ran_on", "measured", "timed_out", "ran_where", "failed_lane", "failed_load", "withdrawn", "ahead",
            "failed_results", "failed_dispatch", "failed_toolkit", "gate_executions", "tooling", "altered_files",
            "altered_paths", "lane_now", "stopped_note", "unrun", "rest_options")}
        self.say(f"{lane} changed the tree it tested: running it on origin/main at {base[:12]}, without the batch")
        try:
            self.reset(base)
            status_, log = self.gate([lane], f"{round_name}-origin-main", quick=quick_lanes(config))
            found = self.altered_paths
        except (OSError, subprocess.SubprocessError, processes.TimedOut) as error:
            self.say(f"whether {lane} changes origin/main's tree too could not be determined: {error}")
            return None
        finally:
            for name, value in kept.items(): setattr(self, name, value)
            with contextlib.suppress(OSError, subprocess.SubprocessError): self.reset(head)
        if not found:
            self.say(f"{lane} exited {status_} on origin/main at {base[:12]}, without changing its tree: the batch's "
                     "commits change it")
            return None
        self.say(f"{lane} changes origin/main's tree too, without the batch: no entry is sent back")
        files, where = found
        named = ", ".join(files[:10]) + (f" and {len(files) - 10} more" if len(files) > 10 else "")
        return (f"{lane} changes the tracked files it tests on origin/main at {base[:12]} itself, without any "
                f"entry{where}: {named}. Every batch fails {lane} so, whatever its entries, so none is sent back. Queue "
                f"a change that leaves main as {lane} leaves it, such as {lane}'s own rewrite committed, or one that "
                f"stops {lane} writing tracked files, and resume the queue once it waits; see {log}")

    def quick(self, lane, log, cancel=None):
        """The status of lane, one of a batch's quick lanes (quick_lanes), run in this checkout without
        admission, so that seconds of checks never wait behind heavy or whole-host work (historical issue 394 for a
        docs-only batch, vocaro/queuekeeper#169 for one that changes code): a
        preflight lane as its command, which must be one command (NOT_PREFLIGHT), `qk docs check`, or a quick check
        (config.quick_check) that queue.quick lists or that is the project's own docs lane (vocaro/queuekeeper#255): a
        project's docs lane runs so only when it runs exactly `qk docs check` or is such a check. None for any other
        lane, or one that did not end within DOCS_CHECK_LIMIT, which qk run then runs admitted as before. With no lane of that name, the toolkit's check
        runs as qk run would run it (implicit). A set cancel stops it as it stops any lane (gate): None then too, and
        the admitted run that follows stops at once and says why."""
        command = self.quick_command(lane)
        if command is None: return None
        try:
            status_ = processes.run(command, cwd=self.checkout, log_path=log, timeout=DOCS_CHECK_LIMIT, cancel=cancel,
                                    env={**self.run_environment(), PROJECT_CHECKOUT_VARIABLE: project_checkout(self.checkout)})
        except processes.Canceled: return None
        except processes.TimedOut as error:
            self.say(f"{lane}: did not end unadmitted within {DOCS_CHECK_LIMIT}s ({error}): running it admitted")
            return None
        except OSError as error:
            self.say(f"{lane}: could not run unadmitted ({error}): running it admitted")
            return None
        short = None
        if status_:
            # A check that failed on a full disk says nothing of the batch: qk run, admitted, judges it as the host's
            # (vocaro/queuekeeper#162).
            from . import disk
            with contextlib.suppress(ValueError): short = disk.short_of_space(disk.RUN_FREE, (disk.DATA_VOLUME, str(self.checkout)), root=self.checkout)
        if short:
            self.say(f"{lane}: exited {status_} unadmitted with the disk short of space ({short}): running it admitted")
            return None
        self.say(f"{lane} exited {status_} in the queue's checkout, unadmitted, as a check that takes seconds")
        return status_

    def quick_command(self, lane):
        """The command by which quick runs lane in the checkout as it is, or None when quick does not run it."""
        try: raw = isolation.working_tree(self.checkout)
        except (OSError, ValueError): return None
        if self.isolation_for(raw, [lane]):
            return None
        try: checkout = load(self.checkout)
        except (OSError, ValueError): return None
        # Main's preflight lanes and quick checks, as gate's quick says, that the batch's own configuration lists too.
        # A quick check is one by the batch's own lane, so that a branch that makes it heavy has it admitted.
        preflight_, listed = lane in preflighted(checkout), lane in quick(checkout)
        if lane != DOCS and not preflight_ and not listed: return None
        configured = checkout.get("lanes", {}).get(lane)
        if configured is None:
            if lane != DOCS: return None
            command = self.implicit(lane)
        elif not isinstance(configured, dict) or any(configured.get(key) for key in (*NOT_PREFLIGHT, *plugins.LANE_KEYS)):
            return None
        # A preflight lane other than docs, the toolkit's docs check, or else a quick check by its own lane.
        elif not (preflight_ and lane != DOCS) and quick_check(configured) is not None \
                and not (lane == DOCS and configured.get("command") in (IMPLICIT_DOCS, ["qk", "docs", "check"])):
            return None
        else: command = launched(configured.get("command"), self.checkout, self.toolkit_root())
        return command if isinstance(command, list) and command else None

    def main_fails(self, base, log, config):
        """A sentence saying whether origin/main, base, fails the failed lane too without the entry the gate sent back,
        when that lane is a check that takes seconds, one of main's config's quick_lanes that quick runs, so that a session whose entry cannot pass alone,
        because main fails the same lane, looks for the fix main needs instead of adding the entry again: on 2026-11-15
        two of ExampleProject's entries each fixed the lane the other failed, and five failed over four hours before a
        session saw that main failed both (vocaro/queuekeeper#180). It runs the lane's command at base in this
        checkout, unadmitted as quick does, and leaves the checkout at the head it found. "" when the lane is no such
        check, or the gate ran on base itself."""
        lane, head = self.failed_lane, self.head()
        if not lane or not base or head == base or lane not in quick_lanes(config, code=True) \
                or self.quick_command(lane) is None: return ""
        output = log.with_name(f"{log.stem}-origin-main.log")
        try:
            self.reset(base)
            command = self.quick_command(lane)
            if command is None: return ""
            status_ = processes.run(command, cwd=self.checkout, log_path=output, timeout=DOCS_CHECK_LIMIT,
                                    env={**self.run_environment(), PROJECT_CHECKOUT_VARIABLE: project_checkout(self.checkout)})
        except (OSError, processes.TimedOut, subprocess.SubprocessError, pins.Unpinned) as error:
            return f" Whether origin/main at {base[:12]} fails {lane} too could not be determined: {error}."
        finally: self.reset(head)
        self.say(f"{lane} exited {status_} on origin/main at {base[:12]}, without the entry sent back")
        if not status_: return f" origin/main at {base[:12]} passes {lane} without this entry."
        # A finding is a line that starts PATH:LINE:, as qk docs check's and a preflight lane's do.
        try:
            printed = set(log.read_text(errors="replace").splitlines())
            found = [line for line in output.read_text(errors="replace").splitlines() if FINDING.match(line)]
        except OSError: found = []
        same = sum(line in printed for line in found)
        count = f"{len(found)} finding{'' if len(found) == 1 else 's'}"
        words = ("" if not found else f", with the same {count}" if same == len(found)
                 else f", with {count}, {same} of them this entry's too")
        return (f" origin/main at {base[:12]} fails {lane} too, without this entry{words}: main may need a fix first, "
                f"perhaps another entry's, before this entry can land alone; see {output}.")

    def read_group(self, lane, folder, log, *, include_swift=False):
        """For a lane that is a group, whose own output gives only the end of a failed lane's log: add its qk unittest
        lane's whole log to log, which rerun and `qk queue doctor` read as any qk unittest gate's, and note in
        self.group_failed the lanes in folder, its lanes' logs and receipts, that did not pass (#289), and in
        self.group_cut those that the group's first failed lane cut short under its failFast, which are no failures
        of their own but leave the gate unfinished (parallel.CUT_SHORT, vocaro/queuekeeper#256).
        Return the unittest member's log (empty if unavailable, None for a single lane) and the distinct Swift
        Testing assertions from failed members when requested."""
        self.group_failed, self.group_cut = [], []
        try: lanes = load(self.checkout).get("lanes", {})
        except (OSError, ValueError): return None, []
        members = lanes.get(lane, {}).get("parallel") if isinstance(lanes.get(lane), dict) else None
        if not members: return None, []
        member = unittest_member(lanes, lane)
        member_log = ""
        if member:
            with contextlib.suppress(OSError), log.open("a") as kept:
                member_log = (folder / f"{member}.log").read_text(errors="replace")
                kept.write(member_log)
        assertions = []
        for name in members:
            try: own = json.loads((folder / f"{name}.json").read_text())
            except (OSError, ValueError): own = None
            status_ = own.get("status") if isinstance(own, dict) else None
            if isinstance(own, dict) and status_ is None and own.get("outcome") == parallel.CUT_SHORT:
                self.group_cut.append(name)
            elif status_ != 0: self.group_failed.append(name)
            if include_swift and name != member and isinstance(status_, int) and status_ and status_ not in NO_VERDICT:
                with contextlib.suppress(OSError):
                    assertions.extend(swift_test_assertions((folder / f"{name}.log").read_text(errors="replace")))
        return member_log, list(dict.fromkeys(assertions))

    def has_lane(self, lane):
        """Whether the checkout's own queuekeeper.json, which qk run reads, configures lane: where it does not, qk run
        runs the toolkit's docs check as that lane (lane_to_run)."""
        try: return lane in load(self.checkout).get("lanes", {})
        except (OSError, ValueError): return False

    def whole_host(self, lane):
        """Whether the checkout's own queuekeeper.json makes lane a whole-host lane, beside which admission admits no
        other heavy work. One that cannot be read says nothing, so no."""
        try: return load(self.checkout).get("lanes", {}).get(lane, {}).get("wholeHost") is True
        except (OSError, ValueError, AttributeError): return False

    def toolkit_root(self):
        """The toolkit this worker runs the project's lanes with: the copy that QUEUEKEEPER_ROOT names in its
        environment (toolkit), else its own."""
        return self.environment.get(TOOLKIT_VARIABLE) or str(TOOLKIT_ROOT)

    def implicit(self, lane):
        """The command of the toolkit's docs check in this checkout, as the qk run this worker starts runs
        it where the project has no such lane (implicit_command): by the project's launcher, else by the toolkit."""
        return implicit_command(self.checkout, lane, self.toolkit_root())

    def tool_unstarted(self, lane, began, status, ran, log):
        """Why Queuekeeper itself could not start for lane, which began at began and exited status, or None. It
        exited TOOL_NOT_STARTED, as cli.main does when composing its checkout or loading a project's plugin raises
        before any command is read, and the run left no receipt of the lane, which qk run writes for every lane whose
        command it reaches: here, none in the lane's folder since began; on another Mac, in ran, its dispatch's
        folder, the work stage's exit with no receipt come back (offload_host returns one only when the run wrote it).
        A lane whose own command exits 70 leaves its receipt, and stays a failure. Such a run tested no commit: on
        2026-11-15 an adapter that three projects load from a shared sibling checkout refused the older Queuekeeper
        their workers ran, and each lane's traceback sent an entry back (vocaro/queuekeeper#158)."""
        if status != lane_results.TOOL_NOT_STARTED: return None
        if ran is not None:
            try: there = json.loads((ran / "source.json").read_text()).get("result")
            except (OSError, ValueError, AttributeError): return None
            if not isinstance(there, dict) or there.get("stage") != "work" or there.get("exitStatus") != status \
                    or "receipt" in there:
                return None
        else:
            with contextlib.suppress(OSError):
                if (self.checkout / ".build/queuekeeper" / lane / "source.json").stat().st_mtime >= began: return None
        return self.tool_said(log, ran is not None)

    def tool_said(self, log, there):
        """A hold's words for a lane that Queuekeeper could not start for, there on another Mac, which the hold
        names (mac), or on this Mac, where no receipt says so: the last line of log in which it says why
        (lane_results.TOOL_SAID), cut as an unmeasured test's line is."""
        try: said = [line for line in log.read_text(errors="replace").splitlines() if lane_results.TOOL_SAID in line]
        except OSError: said = []
        why = shortened(said[-1].partition(lane_results.TOOL_SAID)[2].strip()) if said else ""
        return (f"Queuekeeper itself did not start {'there' if there else 'on this Mac'}, before "
                f"the lane's command, with exit {lane_results.TOOL_NOT_STARTED}: " + (why or "its log says why"))

    def starts(self, log):
        """Whether Queuekeeper starts in this checkout as it is now, on this Mac: True when the command every lane
        begins with, the project's launcher or the toolkit's qk, loads the project's plugins and exits 0, False
        when it exits TOOL_NOT_STARTED, and None when it says neither, as one that did not end within START_LIMIT.
        It runs no lane and waits for no admission: `--version` is read once the plugins have loaded (cli.main), the
        project's own among them, since the lane it stands for loads them (plugin_approval.for_work).
        What it printed is kept beside log."""
        command = toolkit_command(self.checkout, ["--version"], self.toolkit_root())
        try:
            status_ = processes.run(command, cwd=self.checkout, log_path=log.with_name(f"{log.stem}-start.log"),
                                    timeout=START_LIMIT,
                                    env={**self.run_environment(), **plugin_approval.for_work(self.checkout)})
        except (pins.FetchUnavailable, OSError, processes.TimedOut): return None
        except pins.Unpinned: return False
        return True if status_ == 0 else False if status_ == lane_results.TOOL_NOT_STARTED else None

    def batch_stops_start(self, base, head, log):
        """Whether the batch's own commits are why Queuekeeper could not start for the last gate's lane (tooling):
        on this Mac, with this Queuekeeper and the folders beside the project as they are, it starts in the project at
        base, without the batch, and not at head, with it. Then the lane's exit is a failure of the batch, as an entry
        that names a plugin that does not load is, and the batch is bisected and an entry sent back as for any
        failed lane, where a hold would stop every project's entry behind it until a session found the one to remove
        (the owner's decision of 2026-11-15, vocaro/queuekeeper#158). Any other reading leaves the hold: it starts at
        neither, as on 2026-11-15, when a folder beside the project had moved; or the lane ran on another Mac and
        Queuekeeper starts here at head, so that the fault is in what that Mac holds. The checkout is at head when
        this is asked, and is left there. probed says what was found, for the hold's reason (start_fix)."""
        self.probed = ""
        if self.pin_fetch_unavailable: return False
        if self.ran_on and (started := self.starts(log)) is not False:
            if started:
                self.probed = ("Queuekeeper starts on this Mac with the batch's commits, "
                               "so the fault is in what that Mac holds")
            return False
        try:
            self.reset(base)
            without = self.starts(log)
        finally: self.reset(head)
        if without:
            self.probed = ""
            return True
        self.probed = ("Queuekeeper does not start on this Mac without the batch's commits either, so no entry is why"
                       if without is False else "")
        return False

    def start_fix(self):
        """What a session does about the lane the last gate could not start (unstarted), in a hold's reason."""
        if self.pin_fetch_unavailable:
            return "restore access to the sibling's origin and run `qk queue resume`"
        if self.tooling:
            return ((f"{self.probed}: " if self.probed else "")
                    + "bring Queuekeeper and the folders the project's plugins load from to commits that work "
                    "together on that Mac, as `qk queue resume` does for the worker's own Queuekeeper by starting one "
                    "from the current checkout, or remove the entry whose commits changed what the project loads")
        return "make the lane's command start, or remove the entry whose commits took away what it runs"

    def unstarted(self, result):
        """Why the lane at which the last gate stopped with result could not start, or None: qk run exited
        NOT_STARTED and its receipt since the lane began says not-started, with why under notStarted
        (lane_report.not_started). The dispatch's receipt holds the lane's own from another Mac, as for
        receipt_error. A lane's own command that exits 127 leaves no such receipt, and stays a failure. Or Queuekeeper
        itself could not start for the lane (tool_unstarted, vocaro/queuekeeper#158)."""
        if self.tooling and result == lane_results.TOOL_NOT_STARTED: return self.tooling
        if result != lane_results.NOT_STARTED or not self.lane_now: return None
        lane, began = self.lane_now[0], self.lane_now[1]
        ran = remote.dispatch(self.checkout, lane, began)[0]
        paths = ([ran / "source.json"] if ran is not None else []) \
            + [self.checkout / ".build/queuekeeper" / lane / "source.json"]
        for path in paths:
            try:
                if path.stat().st_mtime < began: continue
                why = lane_report.not_started(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue
            if why: return why
        return None

    def placed(self, lane, began):
        """Where the lane ran, for the log, which qk run chose by each Mac's capacity:
        on another Mac, by its dispatch's record, or on this Mac, with why, by the receipt the run wrote here
        since began (cli.placement); nothing when neither says."""
        if self.ran_on: return f" on {self.ran_on}"
        receipt = self.checkout / ".build/queuekeeper" / lane / "source.json"
        try:
            if receipt.stat().st_mtime < began: return ""
            said = json.loads(receipt.read_text())
        except (OSError, ValueError):
            return ""
        if not isinstance(said, dict) or said.get("ranOn") != "this Mac": return ""
        return f" on this Mac ({said.get('hereBecause')})"

    def mac(self, lane, began):
        """The Mac the lane ran on, for a hold's reason: ` on another Mac (HOST)` by its
        dispatch's record, ` on this Mac (NAME)` by the receipt the run wrote here since began, or nothing when
        neither says."""
        if self.ran_on: return f" on {lane_wait.farm_mac(self.ran_on)}"
        receipt = self.checkout / ".build/queuekeeper" / lane / "source.json"
        try:
            if receipt.stat().st_mtime < began: return ""
            said = json.loads(receipt.read_text())
        except (OSError, ValueError):
            return ""
        if not isinstance(said, dict) or said.get("ranOn") != "this Mac": return ""
        return f" on this Mac ({said.get('mac') or 'unnamed'})"

    def results_named(self, lane, ran, began):
        """The line that says where a passing lane's per-test results are, for its log and `qk land --wait`, naming
        them and copying none; ran is the lane's dispatch, or None when it ran here. Results
        another Mac wrote came back with its dispatch, so they are on this Mac. Another Mac sends back all that
        the lane's command writes in its results/, so a dispatch with none is a command that wrote none there, such as
        a `qk unittest` lane's, and is said to be that, not a failure to send them (#38); a lane run here that wrote
        none says nothing, as before."""
        if ran is not None:
            folder = ran / remote.RESULTS
            kept = result_files(folder)
            if not kept:
                return (f"{lane} per-test results: none: its command wrote none in its results/ on "
                        f"{lane_wait.farm_mac(self.ran_on)}, which sends back all it writes there")
            return (f"{lane} per-test results: {kept} in {folder}, on this Mac, sent back by {lane_wait.farm_mac(self.ran_on)}; "
                    f"queuekeeper keeps them until a later dispatch of {lane} files its own")
        folder = self.checkout / ".build/queuekeeper" / lane / "results"
        try:
            if folder.stat().st_mtime < int(began): return None  # an earlier run's
        except OSError:
            return None
        kept = result_files(folder)
        return f"{lane} per-test results: {kept} in {folder}, on this Mac; its next run here replaces them" if kept else None

    def changed(self, old, new):
        """The paths that differ between two commits, a moved file by both its old name and its new one."""
        return git_paths(self.checkout, "diff", "--name-only", "--no-renames", old, new)

    def carry_passes(self, commands):
        """Whether every command exits 0 in the checkout, each bounded and with a log of its own. One that
        fails, times out or cannot start says nothing of the commits: it only ends the carry-over."""
        for number, command in enumerate(commands):
            log = self.queue.logs / f"{time.strftime('%Y%m%d-%H%M%S')}-{self.head()[:8]}-carry-{number}.log"
            self.say(f"carry-over check: {shlex.join(command)}")
            try: status_ = processes.run(command, cwd=self.checkout, log_path=log, timeout=LANE_LIMIT, env=self.run_environment())
            except (OSError, pins.Unpinned) as error: status_ = error
            if status_:
                self.say(f"carry-over check {shlex.join(command)} ended with {status_}: gating again; see {log}")
                return False
        return True

    def carry(self, config, batch, base, head, ran=None, members=None):
        """(new base, new head) with the batch on origin/main, when main moved past base only by files the
        lanes do not read and the batch does not touch, else None: unread files (carried_over), or, for a batch whose
        own paths selected the gate lanes ran, files whose lanes, by the lanes' inputs, are none of
        those (carried_by_rules).
        The patch must be the one that passed, and the documents and the project's
        carry-over checks must pass on the rebased tree, and its preflight lanes too after a carry by those rules,
        since every batch runs them."""
        new_base = text(self.checkout, "rev-parse", MAIN)
        batch_files = set(self.changed(base, head))
        moved = self.changed(base, new_base)
        ruled = [path for path in moved if not carried_over(path, config, batch_files)
                 and carried_by_rules(path, config, batch_files, ran, members)]
        refused = [path for path in moved if not carried_over(path, config, batch_files) and path not in ruled]
        if refused:
            self.say(f"main moved by {refused[0]}, which the result does not cover: gating again")
            return None
        if ruled:
            self.say(f"main moved by {', '.join(ruled[:5])}, which select by {selects_by(config)} none of the lanes the "
                     f"batch ran ({', '.join(ran)})")
        patch = text(self.checkout, "diff", base, head)
        self.reset(new_base)
        if any(self.pick(entry, batch[:index]) for index, entry in enumerate(batch)):
            self.say("the batch no longer applies to main: gating again")
            return None
        if text(self.checkout, "diff", new_base, "HEAD") != patch:
            self.say("the batch's patch changed on main: gating again")
            return None
        checks = [launched(check, self.checkout, self.toolkit_root())
                  for check in carry_checks(config, moved, base, self.implicit(DOCS))]
        if ruled and preflighted(config): checks.append(toolkit_command(self.checkout, ["preflight"], self.toolkit_root()))
        if not self.carry_passes(checks): return None
        self.say(f"carried the result over {len(moved)} file(s) on main: {', '.join(moved[:5])}")
        return new_base, self.head()

    def push(self, config, batch, base, docs=None, ungated=None, flakes=None):
        """Push HEAD to main. LANDED on a push, QUEUED to gate again, FAILED on a publication refusal scoped
        to this batch. Repository-wide access problems and unanswered pushes follow the hold and recovery paths.
        The project's pre-push hook runs here rather than inside the push, unless main's queue.hookCoveredBy
        says which passed lanes cover it: a long hook then holds no connection open, and its refusal is its own.
        A docs-only batch, whose lanes docs names, skips it too: the hook is part of lanes that read none of the
        batch's paths. The landed entries record docs, since such a landing is no gate of the pushed commit.
        An ungated landing, whose lanes ungated names, runs the hook unless those lanes cover it, which the gate's then
        do and it skips; its entry records ungated, and its tip carries the UNGATED trailer, again after a carry-over.
        A landing whose gate failed only flaky tests (rerun) carries a FLAKY trailer for each, again after a carry-over.
        Any other landing records gatedOn, the base its gate ran on, by which `qk queue status` knows that a gate on
        main has passed over an earlier ungated landing (covered).
        Before each push its entries record it (publishing): a push cut off before its answer came, by a timeout, a
        dropped connection or the worker's death, may have landed, and is publication-unverified until a fetch of
        origin/main says. The fetch at the top of each try asks first, so that a push that landed before main moved
        on settles as landed rather than carrying over or gating commits main already holds, and the next round's
        start asks for what a hold or a dead worker left (reconcile)."""
        attempts = []
        try:
            pushed = self.pushing(config, batch, base, docs, ungated, flakes, attempts)
        except Hold as hold:
            # Only a remote out of reach leaves a push's answer unknown: any other hold had one, or pushed nothing.
            if hold.kind == CLEARS: self.unanswered(batch)
            else: self.drop_answered_publication(batch)
            raise
        if pushed == QUEUED: self.drop_answered_publication(batch)
        return pushed

    def isolated_pass(self, lane, request, head):
        record = self.gate_executions.get(lane, {}).get('isolation', {})
        return isolation_receipts.verified(record, lane, request, head) and record.get('exitStatus') == 0

    def pushing(self, config, batch, base, docs, ungated, flakes, attempts):
        """push's tries, each attempt it pushes added to attempts."""
        head = self.head()
        gated_on = base
        changed = self.changed(base, head)
        required = self.isolation_for(isolation_data(self.checkout, head), docs or lanes_of(config, changed))
        if any(not self.isolated_pass(name, request, head) for name, request in required.items()):
            self.say('the landing candidate lacks a verified required isolation receipt; gating again')
            return QUEUED
        named = unread_named(config, changed) if docs else {}
        # The lanes the batch's own paths select, by which main moving under it may carry over (carried_by_rules).
        ran = None if docs or ungated or not selects_by(config) else lanes_of(config, changed)
        # What the landing's record says of a gate its paths narrowed (partial_gate).
        partial = None if ungated else partial_gate(config, changed) if not docs else \
            {"lanes": [], "skipped": gate_lanes(config)} if any(skips_by_inputs(config, path) for path in changed) else None
        if self.narrowed and not docs and not ungated:
            # The lanes whose gate ran only the classes a function map chose: a partial gate, which the full run covers.
            partial = {**(partial or {"lanes": lanes_of(config, changed), "skipped": []}), "tests": dict(self.narrowed)}
        configured = gate_lanes(config) if not docs and not ungated else docs or ()
        executions = {lane: self.gate_executions[lane] for lane in configured if lane in self.gate_executions}
        unsure = False
        checked = None
        covered = config.get("queue", {}).get("hookCoveredBy")
        if covered and self.reused_gates.keys() & covered.keys(): covered = None
        # A lane that covers the hook covers it only when it ran: the lanes' inputs may have left it out.
        # Nor does a lane group cover it of which only some lanes ran.
        partly = group_members(config, lanes_of(config, changed), changed) if covered and not docs and not ungated else {}
        skipped = [lane for lane in covered if lane not in lanes_of(config, changed) or lane in partly] \
            if covered and not docs and not ungated else []
        if skipped:
            self.say(f"the pre-push hook runs: main's queue.hookCoveredBy names {', '.join(skipped)}, which the "
                     f"batch's paths did not select by {selects_by(config)}")
            covered = None
        for _ in range(CARRIES):
            reach(self.checkout, *FETCH, say=self.say, check=True)
            landed = self.landed_attempt(attempts)
            if landed:
                self.say(f"origin/main holds {landed['head'][:12]}, pushed before its answer came: it landed")
                self.settle_pushed(batch, landed["base"], landed["head"], gated_on, docs, named, ungated, self.measured,
                                   partial=partial, reused=self.reused_gates, executions=executions)
                return LANDED
            # An earlier push of some of the batch, whose answer never came, may have landed since (reconcile).
            kept = [current for entry in batch if (current := self.queue.read(entry["id"])) and current.get("pushedBefore")]
            if kept and self.settle_kept(kept):
                self.say("an earlier push of part of the batch landed before this one: the rest gate again")
                return QUEUED
            if git(self.checkout, "merge-base", "--is-ancestor", MAIN, head).returncode:
                if self.reused_gates or any(execution.get("isolation") for execution in executions.values()):
                    self.say("main moved after a receipt-bound gate: gating the new landing candidate")
                    return QUEUED
                carried = self.carry(config, batch, base, head, ran, group_members(config, ran, changed))
                if carried is None: return QUEUED
                base, head = carried
                if ungated: head = self.mark_ungated(ungated, base)
                if flakes: head = self.mark_flaky(flakes, base)
            if docs:
                self.say("no pre-push hook: documentation landing passed its docs lanes; code hooks are skipped")
            elif covered:
                self.say(f"no pre-push hook: main's queue.hookCoveredBy says {', '.join(covered)} cover it"
                         + (", and this landing skips them" if ungated and not set(covered) <= set(ungated["lanes"]) else ""))
            elif checked != head:
                result, log = self.pre_push(head, bool(required))
                if result in NO_VERDICT and not unsure:
                    unsure = True
                    self.say(f"the pre-push hook gave no verdict (exit {result})")
                    busy = self.settle("the pre-push hook runs")
                    if busy:
                        return self.send_back_publication(batch, log, f"the pre-push hook gave no verdict, "
                                                          f"exit {result}, on {head[:12]}, and {busy}")
                    continue
                if result in NO_VERDICT:
                    return self.send_back_publication(batch, log, f"the pre-push hook gave no verdict, "
                                                      f"exit {result}, twice on {head[:12]}")
                if result:
                    return self.send_back_publication(batch, log, f"the pre-push hook refused {head[:12]}, exit {result}"
                                                      + hooks_elsewhere(self.checkout))
                checked = head
            # A saved pass can resume here after a worker restart, and a pre-push hook or carry can take time.
            # Ask again at the publication boundary, including every retry after main moves.
            current_policy = isolation_data(self.checkout, MAIN)
            if configuration.validation_mode(current_policy) != "local":
                return QUEUED
            if self.original_checks_failed(batch, current_policy):
                return QUEUED
            if self.pull_requests_lapsed(self.queue, batch):
                return QUEUED
            attempts.append({"head": head, "base": base, "at": time.time()})
            marker = {
                "batch": [entry["id"] for entry in batch], "attempts": attempts, "gatedOn": gated_on,
                **({"docsOnly": docs} if docs else {}), **({"docsNamed": named} if named else {}),
                **({"ungated": ungated} if ungated else {}), **({"gate": self.measured} if self.measured else {}),
                **({"partialGate": partial} if partial else {}),
                **({"gateExecution": executions} if executions else {}),
                **({"reusedGates": self.reused_gates} if self.reused_gates else {})}
            started, retrying = self.publication_callbacks(batch, marker)
            # A connection that dropped pushes again here, without running the hook again.
            try:
                pushed = reach(self.checkout, "push", "--no-verify", "origin", "HEAD:refs/heads/main", say=self.say,
                               started=started, retrying=retrying)
                pushed, status = self.push_again(pushed, started, retrying)
            except subprocess.TimeoutExpired as error:
                raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: the push of {head[:12]} gave no answer in "
                                   f"{error.timeout:g}s, so whether origin/main took it is unknown until a fetch "
                                   "says") from error
            if pushed.returncode == 0:
                git(self.checkout, *FETCH)
                self.say(f"pushed {head[:12]}" + (", landed without the gate, which the next gate on main covers"
                                                  if ungated else ""))
                self.settle_pushed(batch, base, head, gated_on, docs, named, ungated, self.measured,
                                   partial=partial, reused=self.reused_gates, executions=executions)
                return LANDED
            said = pushed.stderr.strip()
            if "rejected" in said and ("fetch first" in said or "non-fast-forward" in said): continue
            if unreached(said):
                raise Hold(CLEARS, f"the push of {head[:12]} did not reach the remote in {len(BACKOFF) + 1} tries: "
                                   f"{said}; {PUBLICATION_UNVERIFIED} until a fetch says whether it landed")
            if REJECTED_MAIN.search(said) and self.same_push_remote():
                # A previous attempt of this push can have landed before a later one was refused. Read origin/main
                # before taking the refusal, letting reconciliation keep the marker if the read cannot be made.
                try: reach(self.checkout, *FETCH, say=self.say, check=True)
                except (Hold, subprocess.SubprocessError) as error:
                    raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: could not verify {head[:12]} after the remote "
                                       f"rejected the push: {error}") from error
                if landed := self.landed_attempt(attempts):
                    self.settle_pushed(batch, landed["base"], landed["head"], gated_on, docs, named, ungated,
                                       self.measured, reconciled=True, partial=partial, reused=self.reused_gates,
                                       executions=executions)
                    return LANDED
                if kept and self.settle_kept(kept): return QUEUED
                return self.rejected_push(batch, head, pushed)
            if REFUSED.search(said) or REJECTED_MAIN.search(said):
                reason = f"the push of {head[:12]} was refused: {said or 'no output'}{status}"
                self.check_unanswered(batch, reason)
                raise Hold(OWNER, reason)
            raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: the push of {head[:12]} ended without a definitive "
                               f"answer: {said or 'no output'}")
        return QUEUED

    def settle_pushed(self, batch, base, head, gated_on, docs, named, ungated, gate, reconciled=False, partial=None,
                      reused=None, executions=None):
        """Settle batch as landed by head, pushed on base: each entry its own commit (landed), the push's event,
        the app kept and the shared checkout followed, as after any landing. reconciled says the push's answer
        never came, and a later fetch found head on origin/main (reconcile)."""
        # Record the confirmed push before settling entries, so a crash during settlement cannot lose it.
        self.start_postflight(head)
        own = self.landed(batch, base, head)
        replaced = self.keep_replaced(batch, base, head)
        self.queue.emit("batch.pushed", head=head, base=base, entries=[entry["id"] for entry in batch],
                        ungated=bool(ungated) or None, reconciled=reconciled or None)
        for entry in batch:
            commit, count = own.get(entry["id"], (head, 0))
            self.queue.settle(entry, LANDED, landedAs=commit, landedTip=head,
                              **({"landedCommits": count} if count else {}),
                              **replaced.get(entry["id"], {}),
                              **({"docsOnly": docs} if docs else {}),
                              **({"docsNamed": named} if named else {}),
                              **({"ungated": ungated} if ungated else {}),
                              **({"partialGate": partial} if partial else {}),
                              **({"reusedGates": reused} if reused else {}),
                              **({"gate": gate} if gate and not docs else {}),
                              **({"gateExecution": executions} if executions else {}),
                              **({} if docs or ungated else {"gatedOn": gated_on}))
        if not docs and not ungated: self.keep_app(head)
        if self.follows(): self.follow()
        else: self.unfollowed()

    def landed_attempt(self, attempts):
        """The newest of attempts, a push's {head, base, at}, whose head origin/main holds as last fetched: a push
        that landed, whatever came after it there. None when it holds none of them."""
        return next((attempt for attempt in reversed(attempts) if not git(
            self.queue.main_checkout, "merge-base", "--is-ancestor", attempt["head"], MAIN).returncode), None)

    def drop_answered_publication(self, batch):
        answered = [entry for entry in batch
                    if not ((self.queue.read(entry["id"]) or {}).get("publishing") or {}).get("unanswered")]
        self.queue.drop_field(answered, "publishing")

    def publication_callbacks(self, batch, marker):
        """Record the active child and any earlier lost reply before another attempt can replace it."""
        attempt = marker["attempts"][-1]
        earlier = [previous["unanswered"] for previous in marker["attempts"] if previous.get("unanswered")]
        if earlier: marker["unanswered"] = earlier[-1]
        self.queue.mark_publishing(batch, marker)

        def started(pid):
            # Reconcile waits for a child that outlives a killed worker before asking what landed (#265).
            attempt.update(pid=pid, start=pushing_start(pid))
            self.queue.mark_publishing(batch, marker)

        def retrying():
            attempt["unanswered"] = marker["unanswered"] = time.time()
            self.queue.mark_publishing(batch, marker)

        return started, retrying

    def check_unanswered(self, batch, reason):
        """A later refusal answers only that attempt. Keep earlier unanswered pushes for reconciliation."""
        for entry in batch:
            current = self.queue.read(entry["id"]) or {}
            marker = current.get("publishing") or {}
            if current.get("pushedBefore") or marker.get("unanswered"):
                self.unanswered(batch)
                raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: {reason}; an earlier push may still land")

    def unanswered(self, batch):
        """Mark the push batch's entries record as one whose answer did not come (publication-unverified)."""
        for entry in batch:
            current = self.queue.read(entry["id"])
            if current and current["state"] in WAITING and current.get("publishing"):
                self.queue.record(entry, publishing={**current["publishing"], "unanswered": time.time()})

    def reconcile(self):
        """Settle what a push whose answer never came left publishing, as a timeout, a dropped connection or a worker
        that died mid-push leaves it, by a fetch of origin/main: entries whose push it holds land as that push would
        have landed them, without a push or a gate of commits main already has; the others are pushed or gated as
        before. Whether it landed anything, a remote out of reach holding as for any fetch.
        A push the fetch does not find is not forgotten: the entries keep it (pushedBefore) until they settle, and each
        round's start and each push's try ask again, since a push ended mid-flight may still land once the remote
        applies what it had taken (vocaro/queuekeeper#265)."""
        marked = [entry for entry in self.queue.waiting() if entry.get("publishing") or entry.get("pushedBefore")]
        if not marked: return False
        self.outlive([attempt for entry in marked for marker in pushes_of(entry)
                      for attempt in marker.get("attempts", [])])
        fetch_main(self.queue.main_checkout, self.say)
        return self.settle_kept(marked, keep=True)

    def settle_kept(self, entries, keep=False):
        """Land those of entries whose recorded pushes, publishing or kept (pushedBefore), origin/main holds as last
        fetched, each group as the push that carried it would have landed it: True when any landed. With keep, a
        push still unanswered that main does not hold moves from publishing to pushedBefore."""
        main, landed, markers = main_commit(self.queue.main_checkout) or "", False, []
        for entry in entries:
            markers += [marker for marker in pushes_of(entry) if marker not in markers]
        for marker in markers:
            order = marker.get("batch", [])
            group = sorted((current for entry in entries if (current := self.queue.read(entry["id"]))
                            and current["state"] in WAITING and marker in pushes_of(current)),
                           key=lambda entry: order.index(entry["id"]) if entry["id"] in order else len(order))
            if not group: continue
            ids = ", ".join(entry["id"] for entry in group)
            attempts = marker.get("attempts", [])
            attempt = self.landed_attempt(attempts)
            if attempt is None:
                fresh = [entry for entry in group if entry.get("publishing") == marker]
                if keep and fresh:
                    where = f"origin/main at {main[:12]}" if main else "origin, which has no main yet,"
                    self.say(f"{where} holds no push of {', '.join(a['head'][:12] for a in attempts)}, "
                             "whose answer never came: "
                             f"{', '.join(entry['id'] for entry in fresh)} did not land, and are pushed or gated as "
                             "before, keeping that push should it land later")
                    for entry in fresh:
                        self.queue.record(entry, pushedBefore=[*entry.get("pushedBefore", []), marker])
                    self.queue.drop_field(fresh, "publishing")
                continue
            self.say(f"origin/main at {main[:12]} holds {attempt['head'][:12]}, pushed before its answer came: "
                     f"{ids} landed")
            self.settle_pushed(group, attempt["base"], attempt["head"], marker.get("gatedOn"), marker.get("docsOnly"),
                      marker.get("docsNamed"), marker.get("ungated"), marker.get("gate"), reconciled=True,
                      partial=marker.get("partialGate"), reused=marker.get("reusedGates"),
                      executions=marker.get("gateExecution"))
            landed = True
        return landed

    def outlive(self, attempts):
        """Wait until no git push of attempts (Worker.pushing's records) still runs, before a fetch says whether they
        landed. A worker killed alone, as by SIGKILL to its Python process, leaves its push running, and a push that
        lands after the fetch said it had not would be pushed or gated again over commits main then holds
        (vocaro/queuekeeper#265). Each push has the GIT_TIMEOUT from its start that its own worker would have given
        it; one still running then is ended, as that worker would have ended it, and the fetch waits PUSH_SETTLE more
        for a remote that took its whole pack to apply it. A push known by its PID and start alone: a PID that now
        runs another process is no push of these."""
        live = {attempt["pid"]: attempt for attempt in attempts if push_runs(attempt)}
        if not live: return
        self.say(f"waiting for the push of {', '.join(a['head'][:12] for a in live.values())}, still running as PID "
                 f"{', '.join(map(str, live))} from a worker that is gone, to end before asking origin whether it landed")
        while live:
            overdue = [a for a in live.values() if time.time() >= a.get("at", 0) + GIT_TIMEOUT]
            for attempt in overdue:
                self.say(f"ending the push of {attempt['head'][:12]}, PID {attempt['pid']}, which ran past "
                         f"{GIT_TIMEOUT}s")
                for sent in (signal.SIGTERM, signal.SIGKILL):
                    if not push_runs(attempt): break
                    with contextlib.suppress(ProcessLookupError, PermissionError): os.kill(attempt["pid"], sent)
                    for _ in range(PUSH_SETTLE):
                        if not push_runs(attempt): break
                        pause(1)
                live.pop(attempt["pid"])
                pause(PUSH_SETTLE)
            live = {pid: attempt for pid, attempt in live.items() if push_runs(attempt)}
            if live: pause(PUSH_POLL)

    def keep_app(self, head):
        """Start keeping the app built at head, the gated commit just pushed, in the background, when head's
        queuekeeper.json keeps one after landing (plugins.AFTER_LANDING): the round goes on while it builds, and a build
        that fails leaves the build kept before it. A docs-only or ungated landing keeps none. Head's settings, not
        main's at the batch's base as the gate's: keeping a build gates nothing, and so the commit that first gives
        `app` keeps its build too (ExampleProject's, 2026-11-06, kept none)."""
        try:
            config = config_at(self.checkout, head)
        except ValueError as error:
            self.say(f"keeping no app build of {head[:12]}: {error}")
            return
        log = self.queue.logs / f"app-keep-{head[:12]}.log"
        for keep in plugins.AFTER_LANDING:
            try:
                started = keep(self.checkout, config, head, log, self.run_environment())
            except (OSError, pins.Unpinned) as error:
                self.say(f"could not start keeping the app built at {head[:12]}: {error}")
                continue
            if started: self.say(f"keeping the app built at {head[:12]} in the background; see {log}")

    def landed(self, batch, base, head):
        """{entry id: (its last commit in base..head, how many of its commits that range holds)}, so that each entry
        records its own commit on main rather than the batch's tip. A pushed commit is its
        entry's by author, author date and subject, which a cherry-pick, a carry-over and the UNGATED amend all keep,
        matched in order, as the batch was picked in order. An entry none of whose commits the range holds, as when
        main already had each, is left out, and records the tip, which holds it. A base of None, for the landing that
        created main (first_landing), reads every commit to head."""
        own = {}
        for identifier, _, commit in self.matched(batch, base, head):
            own[identifier] = (commit, own.get(identifier, (None, 0))[1] + 1)
        # A pull request landed as the merge whose second parent is its head (merge, vocaro/queuekeeper#376).
        merges = {line.split()[2]: line.split()[0] for line in text(
            self.checkout, "rev-list", "--merges", "--parents", f"{base}..{head}" if base else head).splitlines()
            if len(line.split()) == 3}
        for entry in batch:
            if entry.get("pullRequest") and entry["tip"] in merges:
                own[entry["id"]] = (merges[entry["tip"]], own.get(entry["id"], (None, 0))[1] + 1)
        return own

    def matched(self, batch, base, head, commits_of=lambda entry: entry["commits"]):
        """[(entry id, its commit of commits_of(entry), the commit in base..head that is it)], in order: a pushed
        commit is an entry's by author, author date and subject, as landed says."""
        form = "--format=%H%x00%an%x00%ae%x00%ad%x00%s"
        def keyed(output):
            return [(line.split("\0", 1)[0], line.split("\0", 1)[1]) for line in output.splitlines() if line]
        expected = []
        for entry in batch:
            commits = commits_of(entry)
            if not commits: continue
            expected += [(entry["id"], commit, key)
                         for commit, key in keyed(text(self.checkout, "show", "-s", "--date=raw", form, *commits))]
        found, position = [], 0
        for commit, key in keyed(text(self.checkout, "log", "--reverse", "--topo-order", "--date=raw", form,
                                      f"{base}..{head}" if base else head)):
            match = next((index for index in range(position, len(expected)) if expected[index][2] == key), None)
            if match is None: continue
            found.append((expected[match][0], expected[match][1], commit))
            position = match + 1
        return found

    def branch_commits(self, entry, base):
        """The commits of entry's branch that a landing on base gives main: its own commits, or, for an entry queued
        as a replay of its branch (add's replays: a merge refresh, or commits main already held), the branch's own
        non-merge commits that base lacks, which it cites under their own hashes. The queued commits when the branch's
        tip can no longer be read."""
        if not entry.get("replays") or not base: return entry["commits"]
        listed = git(self.checkout, "rev-list", "--reverse", "--no-merges", entry["replays"], f"^{base}")
        return listed.stdout.split() if listed.returncode == 0 else entry["commits"]

    def keep_replaced(self, batch, base, head):
        """Keep each of the batch's branch commits that landed in base..head under another hash (#368): a ref
        LANDED_REF + OLD at it, made here and pushed to origin beside main, so that a hash a landed tree cites, such as
        the commit a recording was captured from, still resolves once the branch goes. {entry id: the fields its
        record takes}: replaced, each {commit, landedAs, ref}, and replacedRefs, whether origin took the refs, with
        git's answer when it did not. A failure here is said and recorded, and never undoes the landing."""
        try:
            pairs = [(identifier, old, new) for identifier, old, new in
                     self.matched(batch, base, head, lambda entry: self.branch_commits(entry, base)) if old != new]
        except (subprocess.SubprocessError, OSError, UnicodeError) as error:
            self.say(f"could not read which commits landed under new hashes, so kept no refs for them: {error}")
            return {}
        if not pairs: return {}
        refs = {old: f"{LANDED_REF}{old}" for _, old, _ in pairs}
        try:
            made = [git(self.checkout, "update-ref", ref, old) for old, ref in refs.items()]
            unmade = next((done.stderr.strip() or f"exit {done.returncode}" for done in made if done.returncode), None)
            if unmade:
                unpushed = f"the refs could not be made here: {unmade}"
            else:
                unpushed = self.push_kept(list(refs.values()))
        except (subprocess.SubprocessError, OSError) as error:
            unpushed = str(error) or type(error).__name__
        outcome = {"remote": "origin", "pushed": unpushed is None, **({"error": unpushed} if unpushed else {})}
        if unpushed:
            self.say(f"landed, but origin did not take the {len(refs)} ref(s) under {LANDED_REF} that keep the commits "
                     f"replaced by new hashes: {unpushed}")
        else:
            self.say(f"kept {len(refs)} replaced commit(s) under {LANDED_REF} on origin")
        fields = {}
        for identifier, old, new in pairs:
            fields.setdefault(identifier, {"replaced": [], "replacedRefs": outcome})["replaced"].append(
                {"commit": old, "landedAs": new, "ref": refs[old]})
        return fields

    def push_kept(self, refs):
        """Push refs, keep_replaced's, to origin under their own names, in a push of their own after main's: None
        when origin took them, else git's answer."""
        pushed = reach(self.checkout, "push", "--no-verify", "origin", *(f"{ref}:{ref}" for ref in refs), say=self.say)
        return None if pushed.returncode == 0 else pushed.stderr.strip() or f"exit {pushed.returncode}"

    def same_push_remote(self):
        return text(self.checkout, "remote", "get-url", "--push", "origin") == \
            text(self.checkout, "remote", "get-url", "origin")

    def rejected_push(self, batch, head, pushed):
        """Record the server's answer after confirming no earlier attempt landed."""
        log = self.queue.logs / f"push-refusal-{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}.log"
        with contextlib.suppress(OSError):
            log.write_text(pushed.stdout + pushed.stderr)
        refusal = REJECTED_MAIN.search(pushed.stderr).group().strip()
        return self.send_back_publication(batch, log, f"the remote refused the push of {head[:12]}: {refusal}")

    def push_again(self, pushed, running=None, retrying=None):
        """(the last push, what a hold adds of GitHub's status). A push the remote refused for its credentials, when
        the fetch at the top of push went through from the same URL a moment before, is tried again after each of
        BACKOFF; and then, on GitHub, while its status says Git Operations is not operational, every REFUSAL_POLL
        seconds for up to SETTLE_LIMIT, since a hold costs a gate. Any other answer ends
        the tries: a push, a rejection that push handles, a refusal of another kind, or one with Git Operations
        operational, which holds as before."""
        said = pushed.stderr.strip()
        if pushed.returncode == 0 or not AUTHENTICATION.search(said): return pushed, ""
        if not self.same_push_remote(): return pushed, ""
        url = text(self.checkout, "remote", "get-url", "--push", "origin")
        backoff, started, status = list(BACKOFF), now(), None
        while True:
            if backoff: delay = backoff.pop(0)
            else:
                if not on_github(url): return pushed, ""
                status, why = git_operations()
                if status is None: return pushed, f"; {why}"
                if status == OPERATIONAL: return pushed, f"; GitHub's {GIT_OPERATIONS} is {status}"
                waited = now() - started
                if waited >= SETTLE_LIMIT:
                    return pushed, f"; GitHub's {GIT_OPERATIONS} was still {status} after {int(waited)}s of tries"
                delay = min(REFUSAL_POLL, SETTLE_LIMIT - waited)
            self.say(f"the push was refused as the fetch before it was not, so trying again in {delay:g}s"
                     + (f" while GitHub's {GIT_OPERATIONS} is {status}" if status else "") + f": {said.splitlines()[-1]}")
            pause(delay)
            pushed = reach(self.checkout, "push", "--no-verify", "origin", "HEAD:refs/heads/main", say=self.say,
                           started=running, retrying=retrying)
            said = pushed.stderr.strip()
            if pushed.returncode == 0 or not AUTHENTICATION.search(said): return pushed, ""

    def hook_of_batch(self):
        """The pre-push hook's path in the checkout, when the hook is a file of the commit it checks, as a relative
        core.hooksPath makes it, or None: none, or one that stays outside, as in Git's own folder. A link counts by
        where it is and by where it leads, since the commit chooses the one or holds the other."""
        # As Git's settings name them: --path-format=absolute would follow the links.
        path, metadata = (Path(os.path.abspath(Path(self.checkout) / text(self.checkout, "rev-parse", *words)))
                          for words in (("--git-path", "hooks/pre-push"), ("--git-common-dir",)))
        if not path.is_file(): return None
        tops = {Path(os.path.abspath(self.checkout)), Path(self.checkout).resolve()}
        for place in (path, path.parent.resolve() / path.name, path.resolve()):
            if any(place.is_relative_to(own) for own in (metadata, metadata.resolve())): continue
            for top in tops:
                if place.is_relative_to(top): return place.relative_to(top)
        return None

    def configured_hooks(self):
        """The Git settings, as words of a Git command, that turn off the hooks which the configuration defines as
        hook.NAME.command (Git 2.54): Git runs those in the checkout, where a command may name a file of the commit."""
        named = git(self.checkout, "config", "--name-only", "--get-regexp", r"^hook\..*\.command$").stdout
        return [word for key in dict.fromkeys(named.splitlines())
                for word in ("-c", key.removesuffix("command") + "enabled=false")]

    def pre_push(self, head, isolated=False):
        """(status, log) of the project's pre-push hook for pushing head to main, called as Git would
        call it, before any connection to the remote. Status 0 when the project has none, and when head's lanes
        required isolation (isolated) and the hook is a file of head: it would run head's own code on this Mac."""
        log = self.queue.logs / f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}-pre-push.log"
        own, off = (self.hook_of_batch(), self.configured_hooks()) if isolated else (None, [])
        if own:
            said = (f"no pre-push hook: {own} is part of the commit, whose lanes must run in isolation, so it does not "
                    "run on this Mac. Make what it checks a lane")
            self.say(said)
            log.write_text(said + "\n")
            return 0, log
        told = self.queue.directory / "pre-push.stdin"
        # Git's all-zero name for a main the push creates (#10).
        told.write_text(f"HEAD {head} refs/heads/main {main_commit(self.checkout) or '0' * 40}\n")
        url = text(self.checkout, "remote", "get-url", "--push", "origin")
        self.say(f"pre-push hook on {head[:12]}" + (
            ", without those that Git's settings define (hook.NAME.command), since its lanes must run in isolation" if off else ""))
        try:
            result = processes.run(["git", *off, "hook", "run", "--ignore-missing", f"--to-stdin={told}", "pre-push", "--",
                                    "origin", url], cwd=self.checkout, log_path=log, timeout=LANE_LIMIT,
                                   env={**self.run_environment(), pre_push.QUEUE_VARIABLE: "1"})
        except pins.Unpinned as error:
            log.write_text(f"{lane_results.TOOL_SAID}Unpinned: {error}\n")
            return lane_results.TOOL_NOT_STARTED, log
        except processes.TimedOut as error:
            self.say(f"pre-push hook: unmeasured: {error}")
            return lane_results.UNMEASURED, log
        self.say(f"pre-push hook exited {result}")
        return result, log

    def rerun(self, config, applied, base, head, log, round_name):
        """What one look at a failed gate found (failure_evidence.Evidence): LAND with the flakes the batch lands with,
        or what to do instead, BISECT to bisect it as before (owner's decision of 2026-11-07, historical issue 231).
        When the failed lane is qk unittest and its log names the failed tests, the worker waits for this Mac, where
        they run, to settle as for a retry, and reruns each alone on head up to RERUNS times. A first rerun that fails
        makes the failure real. One that fails after another passed makes the test a flake that lands nothing: the
        batch gates again (gate_flaky_again, vocaro/queuekeeper#692). When every rerun passes, each test is a flake,
        recorded in the entries and on the tracker (hardening), and the batch lands only when none of its commits
        changes a file the test's module is or imports (imported_files); otherwise it bisects. In a batch of several
        entries, a rerun that fails goes on to rerun the other failed tests, so that blame can weigh them all. A test
        that passes alone but that origin/main at base lacks, as the batch adds it (added_test), has no history to be
        a flake by: it is recorded nowhere, and when every test that passed alone is such a test, the one entry that
        adds them is sent back by blame (adder, vocaro/queuekeeper#129). So is a test origin/main has whose method's
        own body exactly one entry changes (changer, owner's decision of 2026-11-19 on #129); one no entry or several
        change is a flake as any. Beside an old test that passed alone, which is recorded as a flake, no entry explains
        them all, and the batch bisects. Beside a real failure, though, the flakes stop no blame: when the confirmed
        failures all point at one entry, blame sends it back, files the flakes and gates the rest at once (owner's
        decision of 2026-11-19, vocaro/queuekeeper#88); when they point at several entries or none, it bisects.

        Meanwhile the round's account has a failure record (failure_note), which `qk queue status` and `qk land
        --wait` read: the failed lane, its entries and log, then the failed tests, and each rerun's test, count, log
        and wait record (vocaro/queuekeeper#41). It goes once the verdict is in."""
        entries = [entry["id"] for entry in applied]
        self.queue.note(lambda state: state.update(failure={"lane": self.failed_lane, "entries": entries,
                                                            "log": str(log), "since": time.time()}))
        try: return self.weigh_failure(config, applied, base, head, log, round_name)
        finally: self.queue.note(lambda state: state.pop("failure", None))

    def landing_said(self):
        """What a batch whose failed tests all passed alone does next, for the log."""
        if not self.unrun: return "landing the batch"
        return f"the batch can land once {', '.join(self.unrun)}, which the gate had not reached, passed too"

    def weigh_gate(self, config, applied, base, head, result, log, round_name):
        """(result, log, the Evidence) that a failed gate, which exited result, comes to: rerun's, and when that says
        LAND, only once the lanes the gate had not reached ran and passed too, or failed by flakes of their own. A gate
        stops at its first failed lane, so tests of that lane that pass alone say nothing of the lanes after it. A lane
        among those that does not pass gives its own result and log, to be judged as any gate's, with its Evidence if
        its failed tests were looked at, else None. A batch that lands keeps result and log, and its Evidence holds
        every flake on the way. The flakes are recorded once what became of the batch is known (hold_flakes). A batch
        that no flake can land, as a lane of it was reused or is isolated (whole_again), gates again at once."""
        cleared, held, name, why = [], [], round_name, ""
        now, said, landing = result, log, False
        withholding, withheld = self.withholding, self.withheld
        self.withholding, self.withheld = True, []
        try:
            while True:
                found = self.rerun(config, applied, base, head, said, name)
                if found.outcome != failure_evidence.LAND: break
                rest = [str(lane) for lane in self.unrun]
                cleared += found.flakes or []
                held += [(*kept, rest) for kept in self.withheld]
                self.withheld = []
                if rest and self.whole_again(rest):
                    # The same pass must not be reused again, or the next gate meets the same end.
                    for entry in applied: self.queue.record(entry, gateCandidates={})
                    self.say("a reused or isolated lane's pass cannot land beside a flake: gating the batch again")
                    found = Evidence(failure_evidence.REGATE, passed_alone=True)
                    why = "which the gate had not reached, did not run, and the batch gated again"
                    break
                if rest: now, said = self.finish_gate(head, round_name)
                if not rest or not now:
                    landing, found = True, Evidence(failure_evidence.LAND, flakes=cleared, passed_alone=True)
                    break
                why = (f"which the gate had not reached, did not all pass ({self.failed_lane} exited {now}), and that "
                       "failure decided what became of the batch")
                if now == WITHDRAWN: why = "which the gate had not reached, were stopped, so the batch gated again"
                elif now in NO_VERDICT or self.unstarted(now):
                    why = "which the gate had not reached, gave no verdict, so the batch did not land by this gate"
                if now in NO_VERDICT or now == WITHDRAWN or self.unstarted(now):
                    found = None
                    break
                name = f"{round_name}-{self.failed_lane}"
        except BaseException:
            # What the reruns proved outlives a stop of the lanes after them.
            with contextlib.suppress(Exception):
                self.flakes_that_did_not_land(held, "which the gate had not reached, were interrupted, so the batch did "
                                                    "not land by this gate")
            raise
        finally: self.withholding, self.withheld = withholding, withheld
        if not landing: self.flakes_that_did_not_land(held, why)
        else:
            for flakes, entries, outcome, rest in held:
                self.hold_flakes(flakes, entries, {}, outcome + (f" The lanes after it, {', '.join(rest)}, ran before "
                                                                 "that, and none kept it back." if rest else ""))
        return (result, log, found) if landing else (now, said, found)

    def flakes_that_did_not_land(self, held, why):
        """Record the flakes weigh_gate held for a batch that did not land by them, why saying what the lanes after each did."""
        for flakes, entries, _, rest in held:
            self.keep_flakes(flakes, entries, {flake["test"]: "the later lanes did not pass" for flake in flakes},
                             f"The lanes after it, {', '.join(rest)}, {why}.")

    def whole_again(self, rest):
        """Whether a flake cannot land this gate whatever rest, the lanes it had not reached, do: recording one amends
        the commit, for which a reused pass or an isolated lane's receipt does not stand (older, isolated_pass)."""
        return bool(self.reused_gates or any(record.get("isolation") for record in self.gate_executions.values())
                    or self.isolation_for(isolation.working_tree(self.checkout), rest))

    def finish_gate(self, head, round_name):
        """Run the lanes the last gate had not reached when it stopped at a lane whose failed tests all passed alone,
        on head, the commit it tested, and by the same choice of lanes: gate's (status, log). What the lanes before
        them measured stands, so that the landing's record covers the whole gate. They are placed as any lane, not as
        a half that ran beside another, whose gate has ended."""
        lanes, options, measured, executions = self.unrun, self.rest_options, self.measured, self.gate_executions
        self.round_account = None  # a round with a failure leaves the next no passes (leave_passes)
        # The failed lane, whose tree no check reads, may have left tracked files changed, which are no later lane's.
        self.reset(head)
        result, log = self.gate(lanes, round_name, **options)
        self.gate_executions = {**executions, **self.gate_executions}
        if self.measured is None: self.measured = measured
        return result, log

    def failure_note(self, **fields):
        """Set fields of the round's failure record (rerun), while it has one."""
        def change(state):
            if isinstance(state.get("failure"), dict): state["failure"].update(fields)
        self.queue.note(change)

    def weigh_failure(self, config, applied, base, head, log, round_name):
        """rerun's verdict."""
        lane = self.failed_lane
        if lane and self.isolation_for(isolation.working_tree(self.checkout), [lane]):
            found = Evidence(failure_evidence.once(self.gated_before(applied)))
            self.regated.add(frozenset(entry["id"] for entry in applied))
            self.say(f"{lane}: an isolated lane's failed tests are not rerun alone: "
                     + ("gating the batch again, in a fresh environment"
                        if found.outcome == failure_evidence.REGATE else
                        "the batch failed again in a fresh environment"))
            return found
        if self.altered_files:
            self.say(f"{lane} changed the tree it tested, which the same tree does again: no rerun")
            return Evidence()
        lanes = config.get("lanes", {})
        member = unittest_member(lanes, lane) if lane else None
        command = rerun_command(lanes[member].get("command")) if member else None
        if command is None and lane:
            # A qk unittest lane whose command has an option a rerun does not know bisects, but not without a word
            # (vocaro/queuekeeper#259).
            settings = lanes.get(lane) if isinstance(lanes.get(lane), dict) else {}
            for name in [member] if member else settings.get("parallel", []):
                unread = rerun_unread(lanes.get(name, {}).get("command")) if isinstance(lanes.get(name), dict) else None
                if unread: self.say(f"{name}'s qk unittest command cannot be rerun one test at a time, as {unread}: "
                                    "its failed tests are not rerun alone")
        if command is None:
            moved = self.moved_count(applied, lane, log, base)
            if moved: return moved
            declared = declared_failures(lanes, lane, self.group_failed) if lane else None
            return self.rerun_declared(config, declared, applied, base, head, log, round_name) if declared else Evidence()
        others = [name for name in self.group_failed if name != member]
        if others:
            self.say(f"{lane}'s lane{'' if len(others) == 1 else 's'} {', '.join(others)} did not pass, which no rerun of "
                     "a Python test can clear: bisecting")
            return Evidence()
        try: said = log.read_text(errors="replace")
        except OSError as error:
            self.say(f"{lane}'s log cannot be read, so no failed test is rerun: {error}")
            return Evidence()
        tests, why = failed_tests(said)
        refusals = REFUSAL.findall(said)
        refusal = refusals[-1] if refusals and not UNITTEST_SUMMARY.findall(said) else None
        step = failure_evidence.read_log(tests, refusal, unittest_passed(said), RERUN_MOST)
        if step == failure_evidence.REFUSED:
            # A refusal is no test failure, and the same tree gives it again: blame reads it, with no rerun (#290).
            self.say(f"{lane} ran nothing, as qk unittest refused it before running anything, which no rerun would "
                     f"change: {refusal}")
            return Evidence(failure_evidence.REFUSED, refusal=(lane, refusal, config))
        if step == failure_evidence.PASSED:
            return self.weigh_passed(applied, lane, said, config)
        if step == failure_evidence.UNNAMED:
            self.say(f"{lane} failed with no failed test to rerun alone ({why}): bisecting")
            return Evidence()
        if step == failure_evidence.TOO_MANY:
            self.say(f"{lane} failed {len(tests)} tests, more than the {RERUN_MOST} a flake would: bisecting")
            return Evidence()
        self.say(f"{lane} failed {len(tests)} test{'' if len(tests) == 1 else 's'} at {head[:12]}: {', '.join(tests)}; "
                 f"rerunning each alone up to {RERUNS} times on that commit before a bisect")
        self.failure_note(tests=list(tests), reruns=RERUNS)
        stopped = self.settle_rerun()
        if stopped: return stopped
        # A lane's bare qk runs this worker's toolkit, as the gate's qk run ran it (config.launched).
        command = launched(command, self.checkout, self.toolkit_root())
        ran = self.rerun_each(tests, lambda test: [*command, test], applied, head, log, round_name,
                              no_verdict_codes=UNITTEST_RERUN_NO_VERDICT)
        # A lone entry's confirmed failure goes on, to be tried on origin/main (trace).
        if ran.stopped and not any(ran.real.values()): return Evidence(repeated=ran.repeated)
        flakes, real, mixed = [*ran.flakes, *ran.mixed], ran.real, ran.mixed
        # What a probe of the search for entries that fail together reads, whatever the outcome (#260).
        seen = {"repeated": ran.repeated, "passed_alone": not real}
        top = self.suite_top(command)
        added, changed = self.owned_tests(flakes, applied, top, base)
        if real:
            confirmed = {test: path for test, path in real.items() if path is not None}
            if not confirmed:
                self.say("no rerun confirmed a failure, so no commit is blamed: bisecting")
                return Evidence(**seen)
            owners = self.owners(applied, added, changed) if added or changed else {}
            if owners is None: return Evidence(**seen)
            # Confirmed failures name the entry. The next gate reruns unresolved tests (#294), and the worker files
            # flakes once the entry is sent back (#88).
            rest = [flake for flake in flakes if flake["test"] not in owners]
            if rest:
                self.say(f"{', '.join(flake['test'] for flake in rest)} passed alone beside the real failure, so blame "
                         "weighs the confirmed failures alone, and the flakes are filed only if one entry is blamed")
            return Evidence(failure_evidence.CONFIRMED, confirmed={
                "tests": confirmed, "top": top, "command": command, "base": base, "head": head, "round": round_name,
                "flakes": rest, "owners": owners, "allConfirmed": len(confirmed) == len(tests),
                "passesOnMain": False, "gateLog": str(log)}, **seen)
        if added or changed:
            flakes = [flake for flake in flakes if flake["test"] not in added and flake["test"] not in changed]
            if not flakes:
                named = self.adder(applied, added, changed, [flake["test"] for flake in mixed])
                return Evidence(failure_evidence.NAMED, named=named, **seen) if named else Evidence(**seen)
        elif mixed: return Evidence(self.gate_flaky_again(applied, flakes, mixed), **seen)
        paths = set(git_paths(self.checkout, "log", "--format=", "--name-only", "--no-renames", f"{base}..{head}"))
        touching = {}
        # A gate --fail-fast stopped at a failure that repeated alone there ran only part of the suite, as did a group
        # its first failed lane ended under failFast, so failures that all pass alone here cannot land the batch: it
        # gates again, once for its commit, and then bisects.
        short = cut_short(said) or bool(self.group_cut)
        again = short and not self.gated_before(applied)
        # Old tests that passed alone beside a test the batch adds, or one whose body one entry changes, are flakes,
        # recorded as any; but no one entry explains every failed test, so none is blamed and the batch bisects (owner's
        # decision of 2026-11-07, which vocaro/queuekeeper#88 relaxed only beside a confirmed real failure).
        for test in added: touching[test] = "which the batch adds, so origin/main has no such test"
        for test, entry in changed.items(): touching[test] = f"whose body only {entry['id']} changes"
        for flake in flakes:
            files = imported_files(self.checkout, top, flake["test"])
            reached = sorted(paths & set(files)) if files is not None else None
            if reached is None: touching[flake["test"]] = "whose module the worker cannot find"
            elif reached: touching[flake["test"]] = f"which changes {', '.join(reached[:5])}, which it imports"
        outcome = failure_evidence.after_passing_alone(bool(touching), short, self.gated_before(applied))
        # Only flakes the batch lands by may wait for the round to say otherwise (hold_flakes).
        (self.hold_flakes if outcome == failure_evidence.LAND else self.keep_flakes)(flakes, applied, touching,
                         "The batch was bisected, as it also adds a failed test that passed alone, which is no flake."
                         if added else
                         "The batch was bisected, as one of its entries alone also changes a failed test that passed "
                         "alone, which is no flake." if changed else
                         "The batch was bisected, as one of its commits changes the module of a failed test, or a file "
                         "it imports." if touching else
                         f"The gate had stopped at this failure before the rest of {self.unfinished()} ran, so the "
                         "batch gated again." if again else
                         f"The gate had stopped at this failure before the rest of {self.unfinished()} ran, again, so "
                         "the batch was bisected." if short else
                         f"No commit of the batch's {len(applied)} changes its module or a file it imports, so the "
                         "batch landed.")
        if touching:
            self.say(f"every failed test passed alone, but the batch reaches {'; '.join(f'{test}, {why}' for test, why in touching.items())}: bisecting")
            return Evidence(**seen)
        if short:
            return Evidence(self.cut_short_again(lane, applied), **seen)
        self.say(f"every failed test passed alone {RERUNS} times and no commit of the batch changes its module or a file "
                 f"it imports: {self.landing_said()}")
        return Evidence(failure_evidence.LAND, flakes=flakes, **seen)

    def settle_rerun(self):
        """Wait until the host settles, unless an entry of the failed gate leaves the queue: None to rerun, else the
        Evidence that says why not."""
        removal = Removal(self.queue, self.gating)
        busy = self.settle("the failed tests run alone", removal=removal)
        if removal.gone or removal.look():
            self.withdrawn = removal.gone
            self.say(f"{', '.join(removal.gone)} left the queue while the failed tests waited to run alone: "
                     "gating what is left")
            return Evidence(failure_evidence.WITHDRAWN)
        if busy:
            self.say(f"the failed tests are not rerun, as {busy}: bisecting")
            return Evidence()
        return None

    def unfinished(self):
        """What a gate cut short left unfinished, as rerun's verdict names it: its group's lanes, or its suite."""
        return f"its group, {', '.join(self.group_cut)}," if self.group_cut else "the suite"

    def cut_short_again(self, lane, applied):
        """Gate again applied, a batch whose gate was cut short, once (gated_before), or else bisect it: its failed tests
        all passed alone, but what the gate left unfinished never ran (rerun, rerun_declared). Returns the outcome,
        REGATE or BISECT."""
        outcome = failure_evidence.once(self.gated_before(applied))
        again = outcome == failure_evidence.REGATE
        self.regated.add(frozenset(entry["id"] for entry in applied))
        stopped = (f"{lane} stopped at its first failed lane, {', '.join(self.group_failed)}, before "
                   f"{', '.join(self.group_cut)} finished" if self.group_cut else
                   f"{lane} stopped at the first that failed again alone there, before the rest of the suite ran")
        self.say(f"every failed test passed alone {RERUNS} times, but {stopped}: "
                 + ("gating the batch again" if again else "it did so before with these entries, so bisecting"))
        return outcome

    def gate_flaky_again(self, applied, flakes, mixed, where="on this commit", then="bisect"):
        """Record flakes, among them mixed, the tests that both passed and failed alone on one commit, and gate the
        batch again instead of bisecting for a failure no entry need have brought (vocaro/queuekeeper#692). It cannot
        land, as an entry may have made such a test flaky. Returns the outcome: REGATE, or BISECT once an entry of the
        batch was already tested again for one of mixed, which its record says, as each gate picks its commits anew.
        where says what the runs that disagree were on, and then what the caller does at BISECT."""
        tests = {flake["test"] for flake in mixed}
        before = [entry["id"] for entry in applied
                  if any(flake.get("failedRerun") and flake.get("test") in tests
                         for flake in (self.queue.read(entry["id"]) or entry).get("flakes", []))]
        outcome = failure_evidence.once(bool(before))
        again = outcome == failure_evidence.REGATE
        named = ", ".join(sorted(tests))
        self.keep_flakes(flakes, applied, {flake["test"]: "a flaky test failed alone" for flake in flakes},
                         f"{named} both passed and failed alone {where}, so "
                         + ("the batch gated again." if again else
                            f"{'the queue was held' if then == 'hold' else 'the batch was bisected'}, as it had already "
                            "gated again for that."))
        self.say(f"{named} both passed and failed alone {where}, so no commit is blamed: "
                 + ("gating the batch again" if again else
                    f"{', '.join(before)} already gated again for that, so {then}ing"))
        return outcome

    def failed_on_main(self, applied, found):
        """What becomes of applied when the runs alone on origin/main (trace) say that main itself fails the tests
        found confirms, so that no entry is to blame and none goes back (vocaro/queuekeeper#692): why the queue holds;
        "" to gate what is left again; or None when main settles nothing. A test that main both fails and passes is
        flaky: it gates the batch again once, and holds after that, as a bisect would look for an entry in vain."""
        confirmed = found.confirmed or {}
        if confirmed.get("left"): return ""
        main = confirmed.get("onMain")
        if not main: return None
        base, mac = confirmed["base"][:12], offload_host.mac_name()
        gate = f"after failing the gate{self.ran_where}"
        logs = [log for runs in main["runs"].values() for _, log in runs]
        fix = "Queue a fix with `qk land --front`, which gates first once the queue is resumed"
        named = ", ".join(main["runs"])
        if main["broken"]:
            return (f"{named} {'fails' if len(main['runs']) == 1 else 'fail'} on origin/main at {base} without any "
                    f"entry, {failure_trace.MAIN_RUNS} of {failure_trace.MAIN_RUNS} times alone on {mac}, {gate}. No "
                    f"entry is sent back. {fix}; see {', '.join(logs)}")
        mixed = [{"test": test, "commit": confirmed["head"], "gateLog": confirmed["gateLog"], "onMain": True,
                  "rerunLogs": [log for verdict, log in runs if verdict == failure_trace.PASSED],
                  "failedRerun": next(log for verdict, log in runs if verdict == failure_trace.FAILED), "mac": mac}
                 for test, runs in main["runs"].items()]
        for flake in mixed:
            flake.update(interpreters.differing([flake["gateLog"], flake["failedRerun"]], flake["rerunLogs"]))
        flakes = [*confirmed.get("flakes", []), *mixed]
        outcome = self.gate_flaky_again(applied, flakes, mixed, "on origin/main", "hold")
        if outcome == failure_evidence.REGATE: return ""
        return (f"{named} both failed and passed alone on origin/main at {base} without any entry, on {mac}, {gate}, "
                f"and an entry had already gated again for that. No entry is sent back. {fix}; see {', '.join(logs)}")

    def main_settles(self, applied, held, bisect=None):
        """Queue applied again, as failed_on_main said, and hold the queue when held says why. bisect is the worker
        whose bisect a hold ends, when this is its newer half."""
        self.queue.mark(applied, QUEUED)
        if not held: return
        bisect = bisect or self
        if not bisect.alone: bisect.limit, bisect.suspects = None, 0
        # The other half of a bisect may have held for the same failure in this round.
        if not self.queue.held(): self.queue.hold(worded(SESSION, held), cause="main-broken")

    def rerun_each(self, tests, command_of, applied, head, log, round_name, *, no_verdict_codes=()):
        """What rerunning each of tests alone on head, up to RERUNS times, saw (Alone), stopping at the first run that
        does not pass. A test that fails after it passed alone is flaky and no real failure. For a lone entry, stop as
        soon as a failure is real or a rerun gives no verdict. Each rerun writes its admission wait
        to a record named in the round's failure record (rerun_waits)."""
        if self.head() != head: self.reset(head)
        flakes, real, repeated, mixed = [], {}, False, []
        record = lane_wait.path_of(self.checkout, "rerun")
        mac = offload_host.mac_name()
        for number, test in enumerate(tests, 1):
            logs = []
            for attempt in range(1, RERUNS + 1):
                path = self.queue.logs / f"{round_name}-rerun-{number}-{attempt}.log"
                logs.append(str(path))
                # Persist before starting: the round drops its failure record once reruns end,
                # and only passing reruns become flakes. All attempts must remain readable.
                with contextlib.suppress(OSError), self.queue.locked():
                    for entry in applied:
                        current = self.queue.read(entry["id"])
                        if current is None: continue
                        reference = {"kind": "rerun-log", "lane": self.failed_lane, "path": str(path), "mac": mac}
                        prior = [item for item in current.get("logs", []) if item.get("path") != str(path)]
                        current["logs"] = [*prior, reference]
                        self.queue.save(current)
                lane_wait.remove(record)
                self.failure_note(tests=list(tests), reruns=RERUNS, test=test, number=number, attempt=attempt,
                                  rerunLog=str(path), mac=mac, began=time.time(), waitRecord=str(record))
                try: status_ = processes.run(command_of(test), cwd=self.checkout, log_path=path, timeout=LANE_LIMIT,
                                             env={**self.rerun_environment(), lane_wait.VARIABLE: str(record)})
                except processes.TimedOut as error: status_ = f"unmeasured, {error}"
                except (OSError, pins.Unpinned) as error: status_ = f"not started, {error}"
                if status_:
                    if isinstance(status_, int) and status_ not in no_verdict_codes and attempt > 1:
                        differing = interpreters.differing([log, path], logs[:-1])
                        self.say(f"{test} failed alone on rerun {attempt} (exit {status_}) after passing alone on the "
                                 f"same commit, {'but under another Python' if differing else 'so it is flaky'}; see {path}")
                        mixed.append({"test": test, "commit": head, "gateLog": str(log), "rerunLogs": logs[:-1],
                                      "failedRerun": str(path), "mac": mac, **differing})
                    elif isinstance(status_, int) and status_ not in no_verdict_codes:
                        self.say(f"{test} failed again alone, on rerun {attempt} (exit {status_}), so the failure is "
                                 f"real; see {path}")
                        real[test] = path
                        repeated = True
                    else:
                        detail = f"exit {status_}" if isinstance(status_, int) else status_
                        self.say(f"{test} gave no verdict alone, on rerun {attempt} ({detail}); see {path}")
                        real[test] = None
                    break
            if test in real:
                if len(applied) == 1: return Alone(flakes, real, repeated, stopped=True)
                continue
            if mixed and mixed[-1]["test"] == test: continue
            flakes.append({"test": test, "commit": head, "gateLog": str(log), "rerunLogs": logs,
                           "mac": offload_host.mac_name(), **interpreters.differing([log], logs)})
        return Alone(flakes, real, repeated, mixed=tuple(mixed))

    def keep_flakes(self, flakes, applied, touching, outcome):
        """Record flakes, with outcome, what became of the batch, on the tracker (hardening), in the queue's events and
        in each entry of applied; touching, the tests the batch reaches, is whether the batch did not land."""
        for flake in flakes:
            flake["outcome"] = outcome
            flake["issue"], flake["trackerError"] = hardening(self.checkout, flake)
            if flake["issue"] is None: del flake["issue"]
            else: del flake["trackerError"]
            self.say(f"flaky: {flake_words(flake)}; "
                     + (f"tracker: {flake['issue']}" if "issue" in flake else f"the tracker has no record: {flake['trackerError']}"))
        for flake in flakes:
            self.queue.emit("test.flaky", test=flake.get("test"), commit=flake.get("commit"), issue=flake.get("issue"),
                            trackerError=flake.get("trackerError"), landed=not touching, entries=[entry["id"] for entry in applied])
        for entry in applied:
            current = self.queue.read(entry["id"]) or entry
            self.queue.record(entry, flakes=current.get("flakes", []) + flakes)

    def hold_flakes(self, flakes, applied, touching, outcome):
        """keep_flakes for the flakes a batch lands by, outcome saying it landed; or, while withholding, as a bisect's
        halves are until the round knows whether the search for the entries that fail together runs instead of their
        landing (Worker.round), keep them in withheld for release (vocaro/queuekeeper#302)."""
        if self.withholding: self.withheld.append((flakes, applied, outcome))
        else: self.keep_flakes(flakes, applied, touching, outcome)

    def release(self, searched=None):
        """Stop withholding, and record the flakes withheld (hold_flakes): with the outcome their rerun chose, the batch
        landing, or, when searched says what the search for the entries that fail together did instead
        (Worker.together), with that, as flakes of a batch that did not land."""
        self.withholding, withheld, self.withheld = False, self.withheld, []
        for flakes, applied, outcome in withheld:
            if searched:
                outcome = ("Both halves of the bisect passed, this one only once its failed tests passed alone, so it did "
                           f"not land: the search for the entries that fail together ran instead, and {searched}.")
            self.keep_flakes(flakes, applied, {flake["test"]: "the search ran instead" for flake in flakes}
                             if searched else {}, outcome)

    def rerun_declared(self, config, declared, applied, base, head, log, round_name):
        """rerun's verdict for a lane that is not qk unittest but whose failedTests name, in the JUnit XML it wrote to
        its results folder, the tests that failed, and how to rerun one alone (vocaro/queuekeeper#109). Each is rerun
        as a qk unittest lane's is, and when every rerun passes, each is a flake, recorded as any, and the batch lands
        only when none of its commits changes one of the lane's paths, the files its tests depend on; a lane that lists
        none bisects. A failure that a rerun confirms bisects, as no output names an entry to blame. A lane whose plugin
        names its failed tests (plugins.Reruns), as a qk unity test lane's or a qk apple simulator-tests lane's, has them
        named and rerun by the plugin, and is weighed the same way."""
        lane, settings = declared
        folder = self.failed_results
        # A group's lanes each write under results/LANE/.
        if folder is not None and lane != self.failed_lane: folder = folder / lane
        if folder is None:
            self.say(f"{lane}'s results folder is not known, so no failed test is rerun: bisecting")
            return Evidence()
        reruns = settings.get("plugin")
        tests, why = reruns.failed(folder) if reruns else junit_failures(folder / settings["results"])
        if tests is None:
            self.say(f"{lane} failed with no failed test to rerun alone ({why}): bisecting")
            return Evidence()
        if len(tests) > RERUN_MOST:
            self.say(f"{lane} failed {len(tests)} tests, more than the {RERUN_MOST} a flake would: bisecting")
            return Evidence()
        # A project's own rerun command, or an unadmitted one, starts its tests on this Mac, where no admission places them.
        if (not reruns or "--unadmitted" in reruns.rerun) and (why := self.unjudged_here(config)):
            self.say(f"{lane} failed {', '.join(tests)}, which cannot be rerun on {offload_host.mac_name()} ({why}): bisecting")
            return Evidence()
        self.say(f"{lane} failed {len(tests)} test{'' if len(tests) == 1 else 's'} at {head[:12]}: {', '.join(tests)}; "
                 f"rerunning each alone up to {RERUNS} times on that commit before a bisect")
        self.failure_note(tests=list(tests), reruns=RERUNS)
        stopped = self.settle_rerun()
        if stopped: return stopped
        # A bare qk runs this worker's toolkit, as the gate's qk run ran it (config.launched).
        template = launched(reruns.rerun if reruns else settings["rerun"], self.checkout, self.toolkit_root())
        # A plugin whose rerun exits as qk's runners do has an unmeasured or unstarted rerun give no verdict, as a qk
        # unittest one's does (plugins.Reruns.no_verdict, vocaro/queuekeeper#2).
        ran = self.rerun_each(tests, lambda test: [word.replace("{test}", test) for word in template], applied, head,
                              log, round_name, no_verdict_codes=UNITTEST_RERUN_NO_VERDICT
                              if reruns and getattr(reruns, "no_verdict", False) else ())
        if ran.stopped: return Evidence(repeated=ran.repeated)
        flakes, real = [*ran.flakes, *ran.mixed], ran.real
        seen = {"repeated": ran.repeated, "passed_alone": not real}
        if real:
            if flakes:
                self.say(f"{', '.join(flake['test'] for flake in flakes)} passed alone beside the real failure, so "
                         "no commit is blamed")
            return Evidence(**seen)
        if ran.mixed: return Evidence(self.gate_flaky_again(applied, flakes, ran.mixed), **seen)
        paths = settings.get("paths") or []
        changed = git_paths(self.checkout, "log", "--format=", "--name-only", "--no-renames", f"{base}..{head}")
        reached = sorted({path for path in changed if any(names_path(path, key) for key in paths)})
        why = (None if paths and not reached else
               f"{lane}'s failedTests list no paths its tests depend on, so any change may reach them" if not paths else
               f"the batch changes {', '.join(reached[:5])}, which {lane}'s tests depend on")
        # A group its first failed lane ended under failFast never finished its other lanes (vocaro/queuekeeper#256).
        again = bool(self.group_cut) and not self.gated_before(applied)
        outcome = failure_evidence.after_passing_alone(bool(why), bool(self.group_cut), self.gated_before(applied))
        (self.hold_flakes if outcome == failure_evidence.LAND else self.keep_flakes)(
                         flakes, applied, {flake["test"]: why for flake in flakes} if why else {},
                         f"The batch was bisected, as {why}." if why else
                         f"The gate had stopped at this failure before the rest of {self.unfinished()} ran, so the "
                         "batch gated again." if again else
                         f"The gate had stopped at this failure before the rest of {self.unfinished()} ran, again, so "
                         "the batch was bisected." if self.group_cut else
                         f"No commit of the batch's {len(applied)} changes a path {lane}'s tests depend on, so the batch "
                         "landed.")
        if why:
            self.say(f"every failed test passed alone, but {why}: bisecting")
            return Evidence(**seen)
        if self.group_cut:
            return Evidence(self.cut_short_again(self.failed_lane, applied), **seen)
        self.say(f"every failed test passed alone {RERUNS} times and no commit of the batch changes a path {lane}'s tests "
                 f"depend on: {self.landing_said()}")
        return Evidence(failure_evidence.LAND, flakes=flakes, **seen)

    def owned_tests(self, flakes, applied, top, base):
        """({test: (its module's file, its class and method)} of the tests of flakes, each of which passed alone,
        that origin/main at base lacks, as the batch adds them (added_test, vocaro/queuekeeper#129), {test: the one
        entry of applied that changes its method's own body} of the others (changer, the owner's decision of
        2026-11-19 on #129)). Neither is a flake: each has an entry to answer for it."""
        added, changed = {}, {}
        for flake in flakes:
            found = added_test(self.checkout, top, flake["test"], base)
            if found: added[flake["test"]] = found
            else:
                entry = self.changer(applied, top, flake["test"], base)
                if entry: changed[flake["test"]] = entry
        if added:
            one = len(added) == 1
            self.say(f"{', '.join(added)} passed alone, but origin/main has no such test, as the batch adds "
                     f"{'it' if one else 'them'}, so {'it is' if one else 'they are'} no flake and no issue is filed")
        for test, entry in changed.items():
            self.say(f"{test} passed alone, but of the batch's {len(applied)} only {entry['id']} changes its body, so "
                     "it is no flake and no issue is filed")
        return added, changed

    def changer(self, applied, top, test, base):
        """The one entry of applied whose own commits change the definition of test, a test id that origin/main at base
        defines: its method, compared from before the entry's first commit to its tip as a syntax tree, so that a
        comment is no change (definition). None when no entry or several do, or when any cannot be told, as for a
        module that does not parse; changing only the test's module, elsewhere, is not enough (owner's decision of
        2026-11-19, vocaro/queuekeeper#129)."""
        found = module_of_test(top, test)
        if found is None or not found[1]: return None
        path, names = found
        try: relative = path.resolve().relative_to(Path(self.checkout).resolve()).as_posix()
        except (OSError, ValueError): return None
        # base is the queue's own checkout's, which fetched it; an entry's commits are the project's (blob_at).
        try: shown = git(self.checkout, "show", f"{base}:{relative}")
        except (UnicodeDecodeError, subprocess.SubprocessError): return None
        if shown.returncode or not definition(shown.stdout, names): return None
        changers = []
        for entry in applied:
            if not entry.get("commits") or relative not in self.changed_by(entry): continue
            before = definition(self.blob_at(f"{entry['commits'][0]}^", relative), names)
            after = definition(self.blob_at(entry["tip"], relative), names)
            if before is None or after is None: return None
            if before != after: changers.append(entry)
        return changers[0] if len(changers) == 1 else None

    def owners(self, applied, added, changed):
        """{test: the id of the one entry of applied that answers for it} of the tests added and changed (owned_tests)
        hold, or None to bisect. An entry adds a test when its commits change the test's module; among several that do,
        the one whose own tip defines the test. A lone entry is the one."""
        found = {test: entry["id"] for test, entry in changed.items()}
        for test, (relative, names) in added.items():
            candidates = applied if len(applied) == 1 else [entry for entry in applied
                                                            if relative in self.changed_by(entry)]
            if len(candidates) > 1:
                candidates = [entry for entry in candidates if defines(self.blob_at(entry["tip"], relative), names)]
            if len(candidates) != 1:
                self.say(f"{test}, which the batch adds, is added by "
                         f"{'no entry' if not candidates else f'{len(candidates)} entries'} of the batch's "
                         f"{len(applied)} that the worker can tell, so no commit is blamed: bisecting")
                return None
            found[test] = candidates[0]["id"]
        return found

    def adder(self, applied, added, changed, mixed=()):
        """(the one entry of applied that adds every test of added, {test: (its module's file, its class and method)},
        and changes the body of every test of changed, {test: entry}, why), to send back while the rest gate again at
        once; or None to bisect (vocaro/queuekeeper#129, owners). mixed names those that passed alone and then failed."""
        def alone(tests):
            return "passed alone before failing alone" if set(tests) & set(mixed) else f"passed alone {RERUNS} times"

        found = self.owners(applied, added, changed)
        if found is None: return None
        if len(set(found.values())) != 1:
            self.say(f"the failed tests that passed alone, {', '.join(found)}, which the batch adds or changes, come "
                     "from different entries, so no commit is blamed: bisecting")
            return None
        [identifier] = set(found.values())
        entry = next(entry for entry in applied if entry["id"] == identifier)
        whys, done = [], []
        if added:
            tests, plural = ", ".join(added), len(added) > 1
            whys.append(f"{tests}, {'tests' if plural else 'a test'} this entry adds, failed the gate and then "
                        f"{alone(added)} on that commit. origin/main has no such test, so "
                        f"{'they have' if plural else 'it has'} no history to call {'them' if plural else 'it'} flaky "
                        "by")
            done.append(f"adds {tests}")
        if changed:
            tests, plural = ", ".join(changed), len(changed) > 1
            whys.append(f"{tests}, {'tests' if plural else 'a test'} whose body this entry alone of the batch changes, "
                        f"failed the gate and then {alone(changed)} on that commit, so "
                        f"{'they go' if plural else 'it goes'} back with this entry rather than be called flaky")
            done.append(f"changes {tests}")
        whole = len(added) + len(changed) > 1
        why = (". ".join(whys) + f", and no flaky-test issue is filed: fix {'them' if whole else 'it'} before this "
               "entry lands")
        rest = len(applied) - 1
        self.say(f"blaming {identifier} ({entry.get('subject') or entry['tip'][:12]}), which {' and '.join(done)}; "
                 "sending it back" + (f" and gating the other {rest} at once instead of bisecting" if rest else ""))
        return entry, why

    def blob_at(self, commit, relative):
        """The text of relative, a repository path, at commit, read from the project's checkout as own_paths reads
        an entry's commits; "" when commit has no such file."""
        shown = git(self.queue.main_checkout, "show", f"{commit}:{relative}")
        return "" if shown.returncode else shown.stdout

    def blame(self, applied, found):
        """(blamed, unblamed) by found, what the look at applied's failed gate found: blamed, (the one entry it
        reaches, why, optional settlement fields), to send back while the rest gate again at once, sparing the
        bisect's gates, or None to bisect; unblamed, {"key", "line"} of a refusal that no one entry brings, else
        None. A test reaches an entry whose commits change a path its failing rerun's output names, as a preflight
        lane's `PATH:LINE:` lines do, or a file its module is or imports (imported_files); the blame stands only once
        the tests pass without it (passes_without). Any doubt bisects: no confirmed failure, a module the worker cannot
        find, a test that reaches
        no entry or several, tests that reach different entries, or tests that fail without the entry too. Failed tests
        that passed alone beside them do not stop it (vocaro/queuekeeper#88): a flake is filed once the blame stands
        (keep_flakes), and a test another entry adds or changes (owned_tests) bisects. The rest of the batch gates
        again, including tests whose reruns gave no verdict (vocaro/queuekeeper#294). A gate qk unittest refused before
        running anything is blamed by its refusal instead (blame_refusal)."""
        if found.outcome == failure_evidence.REFUSED:
            blamed, unblamed = self.blame_refusal(applied, *found.refusal)
            return ((*blamed, {}) if blamed else None), unblamed
        if found.outcome == failure_evidence.NAMED: return (*found.named, {}), None
        if found.outcome != failure_evidence.CONFIRMED: return None, None
        if len(applied) < 2:
            # Nothing to search: only whether origin/main fails the test too (failed_on_main).
            self.trace(applied, found.confirmed)
            return None, None
        return self.blame_confirmed(applied, found.confirmed), None

    def blame_confirmed(self, applied, confirmed):
        """blame's answer for the failures that the reruns of applied, several entries, confirmed: the one entry that
        they reach, if the tests pass without it, else the one that running them on parts of the batch finds (trace)."""
        verified = confirmed.get("allConfirmed", False)
        for test, path in confirmed["tests"].items():
            if not verified: break
            try: verified = failed_tests(Path(path).read_text(errors="replace"))[0] == [test]
            except OSError: verified = False
        blamed = self.reached_by(applied, confirmed) or self.trace(applied, confirmed)
        if not blamed: return None
        entry, whys = blamed
        identifier, extra = entry["id"], []
        owned = list(confirmed.get("owners", {}))
        if owned:
            one = len(owned) == 1
            extra.append(f"{', '.join(owned)}, which this entry adds or changes, failed the gate and then passed alone, "
                         f"and {'goes' if one else 'go'} back with it rather than be called flaky")
        flakes = confirmed.get("flakes") or []
        if flakes:
            # The flakes beside the failure are filed as any (vocaro/queuekeeper#88); the batch did not land as it was.
            self.keep_flakes(flakes, applied, {flake["test"]: "beside a real failure" for flake in flakes},
                             f"The batch's real failure was blamed on {identifier}, which was sent back while the "
                             f"other {len(applied) - 1} gated again at once.")
            one = len(flakes) == 1
            extra.append(f"{', '.join(flake['test'] for flake in flakes)} failed the gate too but passed alone, "
                         f"{'a flake' if one else 'flakes'} filed apart from this entry")
        why = "; ".join([*whys, *extra])
        self.say(f"blaming {identifier} ({entry.get('subject') or entry['tip'][:12]}): {why}; sending it back and "
                 f"gating the other {len(applied) - 1} at once instead of bisecting")
        return entry, why, {"failureKind": "test"} if verified else {}

    def reached_by(self, applied, confirmed):
        """(the one entry of applied that every confirmed failure reaches, why, in parts), once the tests passed without
        it (passes_without), else None."""
        changes = {entry["id"]: self.changed_by(entry) for entry in applied}
        prefix = f"{self.checkout.resolve()}/"
        found, whys = set(), []
        for test, path in confirmed["tests"].items():
            try: output = Path(path).read_text(errors="replace").replace(prefix, "").replace(f"{self.checkout}/", "")
            except OSError as error:
                self.say(f"the rerun log of {test} cannot be read, so its imports and output blame no commit: {error}")
                return None
            files = imported_files(self.checkout, confirmed["top"], test)
            if files is None:
                self.say(f"the worker cannot find the module of {test}, so its imports blame no commit")
                return None
            reached = {}
            for identifier, changed in changes.items():
                named = sorted(changed_path for changed_path in changed if named_in(changed_path, output))
                imported = sorted(changed & set(files))
                if named or imported:
                    reached[identifier] = (f"its failure names {', '.join(named[:5])}" if named else
                                           f"it imports {', '.join(imported[:5])}")
            identifier, why, doubt = failure_evidence.reached_entry(test, reached, len(applied))
            if doubt:
                self.say(doubt)
                return None
            found.add(identifier)
            whys.append(f"{test}, which failed alone, as {why}, which only {identifier} changes")
        identifier, doubt = failure_evidence.one_culprit(found, whys, confirmed.get("owners", {}))
        if doubt:
            self.say(doubt)
            return None
        entry = next(entry for entry in applied if entry["id"] == identifier)
        without = self.passes_without(entry, applied, confirmed)
        return None if without is None else (entry, [*whys, without])

    def trace(self, applied, confirmed):
        """(the entry of applied that brings a confirmed failure, why, in parts), found by running only the confirmed
        tests on origin/main and on main with parts of the batch (failure_trace, vocaro/queuekeeper#692), or None to
        bisect. A whole gate for each step of a bisect costs most of an hour on a busy farm for a test of seconds. All
        the runs take one admission, on this Mac, as each would otherwise wait for its own. The entry found fails the
        test on main without the others, which is what a bisect ends with too. Several entries that each bring a
        failure go back one gate at a time. It notes in confirmed whether every confirmed test passed on main
        (passesOnMain), which needs no whole gate to tell again (main_toolkit_failure); the tests that main fails, or
        fails only sometimes, when no entry is found (onMain, failed_on_main); and an entry that left meanwhile (left).
        For a lone entry, main is all it tries, and it returns None."""
        lone, tests = len(applied) == 1, list(confirmed["tests"])
        # origin/main has no test that the entry adds, so it cannot fail there. A first landing has no main.
        if lone and confirmed["base"]: tests = [test for test in tests
                          if not added_test(self.checkout, confirmed["top"], test, confirmed["base"])]
        if not tests or confirmed["base"] is None: return None
        doing = "tried on origin/main" if lone else "traced to an entry"
        named, then = ", ".join(tests), "its own gate decides" if lone else "bisecting"
        base, head = confirmed["base"], confirmed["head"]
        try:
            try: commits = self.trace_commits(applied, base, head)
            finally: self.reset(head)
            if isinstance(commits, str):
                self.say(f"{named} cannot be {doing}, as {commits}: {then}")
                return None
            prefixes, alone = commits
            answers = self.run_trace(applied, confirmed, tests, prefixes, alone)
        except processes.Canceled:
            self.say(f"an entry left the queue while {named} was traced to its entry: gating what is left")
            confirmed["left"] = True
            return None
        except (OSError, ValueError, pins.Unpinned, processes.TimedOut, subprocess.SubprocessError) as error:
            self.say(f"{named} could not be {doing} ({error}): {then}")
            return None
        finally: self.reset(head)
        if answers is None: return None
        confirmed["passesOnMain"] = len(answers) == len(confirmed["tests"]) and all(
            answer["main"] for answer in answers.values())
        culprits, doubts = {}, []
        for test, answer in answers.items():
            outcome = answer["outcome"]
            if outcome == failure_trace.FOUND: culprits.setdefault(answer["entry"], []).append(test)
            elif outcome == failure_trace.ON_MAIN: doubts.append(f"{test} fails on origin/main too, without any entry")
            elif outcome == failure_trace.FLAKY: doubts.append(f"{test} both fails and passes on origin/main")
            elif outcome == failure_trace.TOGETHER:
                doubts.append(f"{test} fails from {applied[answer['entry']]['id']} on, which passes it alone")
            else: doubts.append(f"some run of {test} gave no clear answer")
        owners = set(confirmed.get("owners", {}).values())
        for index in sorted(culprits) if not lone else ():
            entry = applied[index]
            if owners - {entry["id"]}:
                doubts.append(f"{entry['id']} fails {', '.join(culprits[index])}, but a test that passed alone is "
                              f"{', '.join(sorted(owners - {entry['id']}))}'s, which the batch adds or changes")
                continue
            words = ", ".join(culprits[index])
            where = ("on origin/main with this entry alone" if index in alone else
                     "on origin/main with the entries before this one and with it, but not without it")
            others = [f"{', '.join(found)} with {applied[other]['id']}" for other, found in sorted(culprits.items())
                      if other != index]
            return entry, [f"{words}, which failed alone, failed {where}"
                           + ("" if any(answers[test]["main"] is None for test in culprits[index]) else
                              ", and passed on origin/main"),
                           *([f"the batch also fails {'; '.join(others)}, which the next gate meets"] if others else [])]
        # One test that main fails keeps every entry from passing, whatever fails beside it. A flaky one does not.
        broken = [test for test, answer in answers.items() if answer["outcome"] == failure_trace.ON_MAIN]
        flaky = [test for test, answer in answers.items() if answer["outcome"] == failure_trace.FLAKY]
        if broken or (flaky and len(flaky) == len(answers)):
            confirmed["onMain"] = {"broken": bool(broken), "runs": {test: answers[test]["mainRuns"]
                                                                    for test in broken or flaky}}
            then = "no entry is to blame"
        self.say(f"origin/main passes {named}: {then}" if lone and not doubts else
                 f"running only the failed tests found no one entry to blame ({'; '.join(doubts)}): {then}")
        return None

    def trace_commits(self, applied, base, head):
        """([base and the commit of each prefix of applied on it], {index of an entry that applies to base alone: that
        commit}), or why there are none. The last prefix is head, which failed. A tree that loads other sibling
        revisions than head's needs an environment of its own, which one admitted command cannot give each run."""
        self.reset(head)
        environment = self.run_environment()
        prefixes, alone = [base], {}
        self.reset(base)
        if self.run_environment() != environment: return "the batch changes the sibling revisions it loads"
        for index, entry in enumerate(applied[:-1]):
            why = self.lost(entry, applied[:index], {}) or self.pick(entry, applied[:index])
            if why: return f"{entry['id']} no longer applies ({why})"
            if self.run_environment() != environment: return f"{entry['id']} changes the sibling revisions it loads"
            prefixes.append(self.head())
        prefixes.append(head)
        for index, entry in enumerate(applied):
            self.reset(base)
            if self.lost(entry, (), {}) or self.pick(entry): continue
            if self.run_environment() == environment: alone[index] = self.head()
        return prefixes, alone

    def run_trace(self, applied, confirmed, tests, prefixes, alone):
        """{test: failure_trace.trace's answer} by one admitted run of failure_trace on this Mac, or None, having said
        why. The round's account names it meanwhile, as it does the reruns."""
        name, record = confirmed["round"], lane_wait.path_of(self.checkout, "trace")
        log = self.queue.logs / f"{name}-trace.log"
        ids = [entry["id"] for entry in applied]
        lone, them = len(applied) == 1, "it" if len(tests) == 1 else "them"
        self.say(f"checking whether origin/main fails {', '.join(tests)} too, by running only {them} there" if lone else
                 f"finding the entry that breaks {', '.join(tests)}, by running only {them} on origin/main and parts of "
                 f"the batch's {len(applied)}")
        with tempfile.TemporaryDirectory(prefix="qk-trace-") as directory:
            request, result = Path(directory) / "request.json", Path(directory) / "result.json"
            added = [test for test in tests if added_test(self.checkout, confirmed["top"], test, confirmed["base"])]
            request.write_text(json.dumps({
                "checkout": str(self.checkout), "logs": str(self.queue.logs), "round": name, "tests": tests,
                "command": confirmed["command"], "prefixes": prefixes, "alone": alone, "added": added,
                "result": str(result)}))
            command = configuration.queuekeeper_command(
                self.checkout, ["admit", "--here", "--timeout", str(TRACE_LIMIT), "--time-limit", str(TRACE_LIMIT), "--",
                                sys.executable, "-c", TRACE_SCRIPT, str(TOOLKIT_ROOT / "src/python"), str(request)],
                self.toolkit_root())
            lane_wait.remove(record)
            self.queue.note(lambda state: state.update(failure={
                "lane": self.failed_lane, "entries": ids, "log": str(log), "since": time.time(), "tests": list(tests),
                "tracing": True, "began": time.time(), "waitRecord": str(record)}))
            try:
                status_ = processes.run(command, cwd=self.checkout, log_path=log, timeout=2 * TRACE_LIMIT + 300,
                                        env={**self.rerun_environment(), lane_wait.VARIABLE: str(record)},
                                        cancel=Removal(self.queue, ids))
            finally: self.queue.note(lambda state: state.pop("failure", None))
            if status_ or not result.is_file():
                lines = [line for line in log.read_text(errors="replace").splitlines() if line.strip()
                         ] if log.is_file() else []
                last = f", {lines[-1].strip()[:300]}" if lines else ""
                self.say(f"{', '.join(tests)} could not be "
                         f"{'tried on origin/main' if lone else 'traced to an entry'} (exit {status_}{last}): "
                         f"{'its own gate decides' if lone else 'bisecting'}; see {log}")
                return None
            return json.loads(result.read_text())

    def passes_without(self, entry, applied, confirmed):
        """What blame says of the failed tests that confirmed holds, once each passed alone on the batch without entry,
        the one entry they reach: the other entries of applied picked in order on the gate's base, and each test run
        once as rerun ran it; or None to bisect (vocaro/queuekeeper#183). A test can read a file no import or failure
        names, as configuration it loads or sources it scans, so that another entry's change fails it; a blame stands
        only when the failure goes with entry. Any doubt bisects: a test that fails without entry too, a run with no
        verdict, or another entry that does not apply without it. The words name the other entries, which gate again
        at once, so that the session sent back knows what else was in the batch."""
        others = [other for other in applied if other["id"] != entry["id"]]
        named = ", ".join(other["id"] for other in others)
        tests = confirmed["tests"]
        self.reset(confirmed["base"])
        try:
            for index, other in enumerate(others):
                why = self.lost(other, others[:index], {}) or self.pick(other, others[:index])
                if why:
                    self.say(f"{entry['id']} is blamed, but {other['id']} does not apply without it ({why}), so the "
                             "blame cannot be confirmed")
                    return None
            for number, test in enumerate(tests, 1):
                path = self.queue.logs / f"{confirmed['round']}-without-{number}.log"
                try: status_ = processes.run([*confirmed["command"], test], cwd=self.checkout, log_path=path,
                                             timeout=LANE_LIMIT, env=self.rerun_environment())
                except processes.TimedOut as error: status_ = f"unmeasured, {error}"
                except (OSError, pins.Unpinned) as error: status_ = f"not started, {error}"
                if status_:
                    if isinstance(status_, int) and status_ not in UNITTEST_RERUN_NO_VERDICT:
                        reason = f"failed without it too, on the batch's other entries ({named})"
                    else:
                        detail = f"exit {status_}" if isinstance(status_, int) else status_
                        reason = f"gave no verdict without it ({detail})"
                    self.say(f"{entry['id']} is blamed, but {test} {reason}, "
                             f"so the blame is not confirmed; see {path}")
                    return None
        finally:
            self.reset(confirmed["head"])
        one = len(tests) == 1
        return (f"{'it' if one else 'each'} passed alone without this entry, on the batch's other "
                f"{'entry' if len(others) == 1 else 'entries'}, {named}, which gate again at once")

    def own_paths(self, entry):
        """The paths entry's own commits change, as changed_by reads them, from the project's checkout, which every
        checkout of the queue shares its objects with and which is there before any round has made the queue's own.
        An entry that records no commits changes nothing, and so is no docs-only entry (docs_lanes)."""
        if not entry.get("commits"): return set()
        return set(git_paths(self.queue.main_checkout, "log", "--no-walk", "--format=", "--name-only", "--no-renames",
                             *entry["commits"]))

    def changed_by(self, entry):
        """The paths entry's commits change, each by its name before and after a move."""
        return set(git_paths(self.checkout, "log", "--no-walk", "--format=", "--name-only", "--no-renames",
                             *entry["commits"]))

    def weigh_passed(self, applied, lane, said, config):
        """What a failed gate of lane, whose log said says qk unittest's verdict was OK, makes of applied: no failed
        test is there to rerun or bisect for. On 2026-11-19 such a gate failed as it ran 6 fewer tests than main's last
        on that Mac, one entry having deleted a test module without `Tests-Removed: gate`, and the queue bisected:
        each half ran on a Mac with no count to hold it to, passed, and three gates went for nothing
        (vocaro/queuekeeper#290). A gate that ran too few tests is blamed on the one entry whose commits remove more
        test definitions from the suite than they add (NAMED), as no rerun would change the count; with none or
        several, the queue holds at once for a session, naming the count. Any other failure after tests that all
        passed is no verdict on them, as a step after the tests, such as the dispatch's teardown, is no entry's
        (VOIDED), and runs again within queue.noVerdictRuns. So does one whose log only says that a fall in tests is
        explained, which refuses nothing (vocaro/queuekeeper#727). Returns that Evidence."""
        short = short_counts(said)
        error = None if short else self.receipt_error()
        line = short[-1] if short else None
        removing = self.removers(applied, lane, config) if short else {}
        found, identifier, words = failure_evidence.passed_gate(
            lane, line, removing, len(applied), shortened(error) if error else None)
        if identifier is None:
            self.say(words)
            return found
        entry = next(each for each in applied if each["id"] == identifier)
        rest = len(applied) - 1
        self.say(f"{lane} failed with every test passing, as it ran too few: {line}")
        self.say(f"blaming {entry['id']} ({entry.get('subject') or entry['tip'][:12]}): {words}; sending it back"
                 + (f" and gating the other {rest} at once instead of bisecting" if rest else ""))
        return Evidence(failure_evidence.NAMED, named=(entry, words))

    def net_removed(self, *diff):
        """How many more test definitions (ANY_TEST_DEFINITION) the diff of git's arguments removes than it adds."""
        return sum(1 if each.group(1) == "-" else -1
                   for each in ANY_TEST_DEFINITION.finditer(text(self.checkout, *diff, "--no-renames", "-U0")))

    def moved_count(self, applied, lane, log, base):
        """The Evidence that holds, with no entry blamed and so no bisect, a gate of lane that failed only as its count
        fell short of a pass main has since moved on from (COUNT_SHORT_MAIN_MOVED), else None. It is held when no
        entry of applied removes more test definitions than it adds, and the commits main took from that pass to base
        together do, the fall is main's and no entry's (#446). With an entry that removes tests, none that does, or any
        doubt, such as a pass the repository does not hold or a Git error, it is blamed or bisected as any failed
        gate."""
        if len(self.group_failed) > 1: return None  # another lane of the group failed too, for what may be an entry's
        try: found = COUNT_SHORT_MAIN_MOVED.findall(log.read_text(errors="replace"))
        except OSError: return None
        named = COUNT_BASELINE.search(found[-1]) if found else None
        if not named: return None
        try:
            since = text(self.checkout, "rev-parse", "--verify", "--quiet", f"{named.group(1)}^{{commit}}")
            if any(self.net_removed("log", "--no-walk", "-p", "--format=", *entry["commits"]) > 0 for entry in applied):
                return None
            if not since or self.net_removed("diff", since, base) <= 0: return None
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            return None
        line = found[-1].strip()
        cause = (f"{lane} ran too few tests, though every test it ran passed, and the commits main took since the count "
                 f"it is held to remove test definitions while no entry of the batch's {len(applied)} does, so no entry "
                 f"is blamed and no rerun would change the count: {line}")
        self.say(f"{cause}: holding")
        return Evidence(failure_evidence.VOIDED, cause=cause, at_once=True)

    def removers(self, applied, lane, config):
        """{entry ID: what it removes} of the entries of applied whose commits remove more test definitions from
        lane's qk unittest suite than they add, each as how many in which files."""
        suite = unittest_lanes(config).get(lane)
        folder = os.path.normpath(suite[0]) if suite else "."
        found = {}
        for entry in applied:
            diff = text(self.checkout, "log", "--no-walk", "-p", "--format=", "--no-renames", *entry["commits"], "--",
                        *([] if folder == "." else [folder]))
            removed, files, current = 0, collections.Counter(), None
            for line in diff.splitlines():
                if line.startswith("diff --git "):
                    current = line.rsplit(" b/", 1)[-1]
                    continue
                definition = TEST_DEFINITION.match(line)
                if not definition or current is None or not current.endswith(".py"): continue
                step = 1 if definition.group(1) == "-" else -1
                removed += step
                files[current] += step
            if removed > 0:
                named = sorted(path for path, count in files.items() if count > 0)
                more = f" and {len(named) - 5} more" if len(named) > 5 else ""
                found[entry["id"]] = f"{removed} test definition{'' if removed == 1 else 's'}, from {', '.join(named[:5])}{more}"
        return found

    def blame_refusal(self, applied, lane, line, config):
        """((the one entry of applied that brings line, qk unittest's refusal of lane's gate before it ran anything,
        why), None), to send back while the rest gate again at once; or (None, {"key", "line"} of the refusal), to
        bisect (owner's decision of 2026-11-08, historical issue 290). A refusal is no test failure: the same tree
        gives it again, so no rerun confirms it. An entry brings it when its tree alone gives a refusal naming one of
        its modules (refused_alone), or its commits change one of them in the suite's directory (#280). Any doubt
        bisects: a refusal that names no module, no entry or several that bring it, or a tree qk unittest's checks
        cannot read."""
        modules = refused_modules(line)
        suite = unittest_lanes(config).get(lane)
        folder = os.path.normpath(suite[0]) if suite else None
        reached, doubt = {}, None
        for entry in applied if modules else []:
            try: own = refused_alone(self.queue.main_checkout, entry["tip"], config)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                doubt = f"qk unittest's checks cannot read {entry['id']}'s tree: {error}"
                break
            alone = any(refused_modules(said) & modules for said in own)
            named = sorted(path for path in self.changed_by(entry)
                           if Path(path).name in modules and os.path.normpath(os.path.dirname(path)) == folder)
            reasons = (["its tree alone is refused so"] if alone else []) + ([f"it changes {', '.join(named)}"]
                                                                              if named else [])
            if reasons: reached[entry["id"]] = " and ".join(reasons)
        identifier, reason, because = failure_evidence.refusal_culprit(modules, reached, doubt, len(applied))
        if because:
            self.say(f"qk unittest refused {lane} before running anything, and {because}, so no commit is blamed")
            return None, {"key": refusal_key(line), "line": line}
        entry = next(entry for entry in applied if entry["id"] == identifier)
        why = (f"qk unittest refused {lane} before running anything, which no rerun would change, and only "
               f"{identifier} brings the refusal, as {reason}: {line}")
        rest = len(applied) - 1
        self.say(f"blaming {identifier} ({entry.get('subject') or entry['tip'][:12]}): {why}; sending it back"
                 + (f" and gating the other {rest} at once instead of bisecting" if rest else ""))
        return (entry, why), None

    def touched_words(self, entry, log, config, given=""):
        """Name changed modules and imports of failed tests, and changed paths their failure output names.
        Say when the worker cannot tell whether the tests read other changed files. For a log without a qk unittest
        summary, read the lane's summary instead (summary_words). Where no failed test is named and the log says that
        a lane ran too few, say that instead (vocaro/queuekeeper#718), without its line when given, the reason the
        rejection already gives, holds it."""
        said = Path(log).read_text(errors="replace")
        failures, why = unittest_failures(said)
        tests = list(failures) if failures is not None else None
        unknown = "so whether this entry changes their files is unknown"
        lanes = config.get("lanes", {})
        settings = lanes.get(self.failed_lane)
        group = isinstance(settings, dict) and "parallel" in settings
        member = unittest_member(lanes, self.failed_lane)
        ended = lane_report.summary(said, self.failed_lane)
        # A group's log holds its qk unittest lane's own output, which says nothing of its other lanes: unless that
        # lane alone failed and named its tests, the group's summary names the failed tests of each of its lanes
        # (vocaro/queuekeeper#193).
        alone = member is not None and tests is not None and set(self.group_failed) <= {member}
        if ended is not None and (UNITTEST_SUMMARY.search(said) is None or (group and not alone)):
            words = self.summary_words(entry, ended, short_counts(said))
            if not group or not self.group_failed: return words
            failed = self.group_failed
            return f"{self.failed_lane}'s lane{'' if len(failed) == 1 else 's'} {', '.join(failed)} did not pass. {words}"
        if tests is None:
            short = short_counts(said) if unittest_passed(said) or not UNITTEST_SUMMARY.search(said) else []
            if short and all(line in given for line in short): return "No failed test is named"
            if short: return f"No failed test is named ({why}), but the lane ran too few tests: {'; '.join(short)}"
            return f"Which tests failed could not be determined ({why}), {unknown}"
        more = len(tests) - REJECTION_SHOWN
        named = ", ".join(tests[:REJECTION_SHOWN]) + (f" and {more} more" if more > 0 else "")
        command = rerun_command(lanes.get(member or self.failed_lane, {}).get("command"))
        if command is None: return f"{named} failed, but {self.failed_lane} is no qk unittest suite to find them in, {unknown}"
        if not entry.get("commits"): return f"{named} failed, but this entry records no commits, {unknown}"
        changed, top = self.changed_by(entry), self.suite_top(command)
        modules, reached, lost = {}, set(), []
        for test in tests:
            # A module is parsed once, however many of its tests failed.
            place = test.rsplit(".", 1)[0]
            if place not in modules: modules[place] = imported_files(self.checkout, top, test)
            if modules[place] is None: lost.append(test)
            else: reached |= changed & set(modules[place])
        words = []
        if reached:
            paths = ", ".join(sorted(reached)[:REJECTION_SHOWN])
            words.append(f"This entry changes {paths}, a file of the failed tests {named}")
        output = "\n".join(block for blocks in failures.values() for block in blocks)
        reported = sorted(path for path in changed - reached if named_in(path, output))
        if reported:
            paths = ", ".join(reported[:REJECTION_SHOWN])
            words.append(f"The failure output for {named} names {paths}, which this entry changes")
        if lost:
            if not words: words.append(f"{named} failed")
            words.append(f"The module of {', '.join(lost[:REJECTION_SHOWN])} cannot be found, {unknown}")
        if words: return ". ".join(words)
        return (f"This entry changes none of the modules or direct imports of the failed tests {named}. "
                "Their failure output names no changed path. Whether the tests read other changed files is unknown")

    def summary_words(self, entry, ended, short=()):
        """touched_words for a failed lane whose log has no qk unittest summary but ends with qk run's
        (lane_report.summary, ended), as a Swift gate's does (vocaro/queuekeeper#83): each failed test as the summary
        names it, with the file and line it failed at, and whether entry's commits change that file. Swift and Python
        files are placed in the repository by placed_file. A test named with no such file, one not placed, and a
        failure the summary counts but does not name leave it unknown, as they say. short, the lines that say a lane
        ran too few tests (short_counts), stand in for the failed tests when the summary neither names nor counts one,
        and follow them otherwise."""
        unknown = "so whether this entry changes their files is unknown"
        lane = self.failed_lane
        if short:
            lines = "; ".join(short)
            if ended["names"] or ended["more"] or ended["failed"]:
                return f"{self.summary_words(entry, ended)}. The lane also ran too few tests: {lines}"
            counted = f" (its tests: {ended['tests']})" if ended["tests"] else ""
            return f"{lane}'s summary names no failed test{counted}, but the lane ran too few tests: {lines}"
        names = ended["names"]
        unnamed = max(ended["more"], (ended["failed"] or 0) - len(names))
        if not names:
            counted = f"; its tests: {ended['tests']}" if ended["tests"] else ""
            return f"Which tests failed could not be determined ({lane}'s summary names no failed test{counted}), {unknown}"
        shown = [f"{name} at {place}" if place else name for name, place in names]
        more = len(shown) - REJECTION_SHOWN + unnamed
        named = ", ".join(shown[:REJECTION_SHOWN]) + (f" and {more} more" if more > 0 else "")
        if not entry.get("commits"): return f"{named} failed, but this entry records no commits, {unknown}"
        changed = self.changed_by(entry)
        tracked = set(text(self.checkout, "ls-files", "-z").split("\0")) - {""}
        reached, lost, other = set(), [], []
        for (name, place), words in zip(names, shown):
            # A pytest node ID names the test's module. Its traceback can point to a helper instead.
            node_path, separator, _ = name.partition("::")
            if separator and node_path.endswith(".py"): path = node_path
            else: path = place.rsplit(":", 1)[0] if place else None
            if not (path and path.endswith((".swift", ".py"))):
                other.append(words)
                continue
            found = placed_file(path, tracked | changed)
            if found is None: lost.append(words)
            elif found in changed: reached.add(found)
        words = (f"This entry changes {', '.join(sorted(reached)[:REJECTION_SHOWN])}, a file of the failed tests {named}"
                 if reached else None)
        missing = []
        if lost: missing.append(f"The file of {', '.join(lost[:REJECTION_SHOWN])} cannot be placed in the repository")
        if other: missing.append(f"No Swift or Python file is named for {', '.join(other[:REJECTION_SHOWN])}")
        if unnamed: missing.append(f"{lane}'s summary does not name {unnamed} more failed "
                                   + ("test" if unnamed == 1 else "tests"))
        if missing:
            missing = f"{'; '.join(missing)}, {unknown}"
            return f"{words}. {missing}" if words else f"{named} failed. {missing}"
        return words or (f"This entry changes no file of the failed tests {named}: only the files they failed in are "
                         "compared, not the code they test")

    def held_words(self, entry, log, config):
        """Which docs lanes the failed tests are of, when the gate ran those lanes' tests for entry (gate_held), as a
        docs-only entry's rejection names its lane; "" for none."""
        tests, _ = failed_tests(Path(log).read_text(errors="replace"))
        held = gate_held(config, self.changed_by(entry), [self.failed_lane]) if tests and entry.get("commits") else {}
        lanes = [lane for lane, (_, names) in held.items()
                 if any(test == name or test.startswith(f"{name}.") for test in tests for name in names)]
        return (f". The gate runs {spoken(lanes)} for the documents this entry changes, and "
                f"{'its' if len(lanes) == 1 else 'their'} tests are among those that failed") if lanes else ""

    def rejection_facts(self, entry, log, config, base=None, given=""):
        """The sentences a rejection of entry adds after its reason, so that its author can tell a change that broke
        the lane from a load-sensitive test: the load during the failed lane, whether
        entry changes a file of the failed tests, and, for a check that takes seconds, whether origin/main, base,
        fails it too (main_fails). Only information: what it cannot read it says so, and nothing it raises reaches the
        rejection. A lane that passed but changed the tree it tested (unaltered) is said instead. given is the reason
        the rejection already gives, which these do not repeat."""
        if self.altered_files: return f" {self.altered_files}."
        stopped = f" {self.stopped_note}." if self.stopped_note else ""
        load = self.failed_load or "The load during the failed lane could not be determined"
        try: touched = self.touched_words(entry, log, config, given)
        except Exception as error:  # noqa: BLE001
            touched = f"Whether this entry changes a file of the failed tests could not be determined: {error}"
        with contextlib.suppress(Exception): touched += self.held_words(entry, log, config)
        try: main = self.main_fails(base, log, config)
        except Exception as error:  # noqa: BLE001
            main = f" Whether origin/main fails {self.failed_lane} too could not be determined: {error}."
        # A change to what the lanes load from the main checkout, which main's copy judged (vocaro/queuekeeper#186).
        try: copies = main_copies(config, self.changed_by(entry)) if entry.get("commits") else ""
        except Exception:  # noqa: BLE001
            copies = ""
        toolkit = self.toolkit_comparison(base)
        return (f" {load}. {touched}" + (f".{main}" if main else "") + (f" {copies}." if copies else "") + toolkit
                + stopped)

    def landed_gate_toolkit(self, base):
        """The one recorded revision of a whole gate that tested and landed exactly base, if known."""
        revisions = set()
        for entry in self.queue.all():
            if entry.get("state") != LANDED or entry.get("landedTip") != base: continue
            executions = entry.get("gateExecution")
            execution = executions.get(self.failed_lane) if isinstance(executions, dict) else None
            if not isinstance(execution, dict) or execution.get("testedRevision") != base: continue
            revision = execution.get("toolkitRevision")
            if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
                revisions.add(revision)
        return next(iter(revisions)) if len(revisions) == 1 else None

    def main_failed_tests(self, log, lane):
        """The failed (test, repository file) pairs, if the lane's summary names every one unambiguously."""
        ended = lane_report.summary(Path(log).read_text(errors="replace"), lane)
        if not ended or not ended["names"] or ended["more"] or ended["failed"] != len(ended["names"]):
            return None
        tracked = set(text(self.checkout, "ls-files", "-z").split("\0")) - {""}
        found = set()
        for name, place in ended["names"]:
            node_path, separator, _ = name.partition("::")
            path = node_path if separator and node_path.endswith(".py") else place.rsplit(":", 1)[0] if place else None
            file = placed_file(path, tracked) if path and path.endswith((".swift", ".py")) else None
            if file is None: return None
            found.add((name, file))
        return found

    def main_toolkit_failure(self, applied, base, log, round_name):
        """Before bisecting, check whether the failed tests already fail on main at the new toolkit revision (#555).
        Only a recorded pass of this exact main and lane at another toolkit revision is evidence to spend a gate.
        Every failure must name a test file none of the entries changes. A hold requires the same failures with the
        same new toolkit on main; otherwise ordinary failure handling still has the batch's original gate evidence."""
        lane, revision, head = self.failed_lane, self.failed_toolkit, self.head()
        if len(applied) < 2 or not lane or not revision or head == base: return None
        before = self.landed_gate_toolkit(base)
        if not before or before == revision or text(self.checkout, "rev-parse", MAIN) != base: return None
        try:
            failures = self.main_failed_tests(log, lane)
            changed = set().union(*(self.changed_by(entry) for entry in applied))
            if not failures or changed & {file for _, file in failures}: return None
            self.say(f"{lane} failed tests in files no entry changes, after Queuekeeper changed from {before[:12]} "
                     f"to {revision[:12]}: running it on origin/main at {base[:12]}, without the batch")
            probe = Beside(self, checkout=self.checkout, label="origin/main check", settles=False)
            probe.gating = self.gating
            try:
                probe.reset(base)
                status_, main_log = probe.gate([lane], f"{round_name}-toolkit-main", quick=[])
                same = (status_ and status_ not in NO_VERDICT and status_ != WITHDRAWN
                        and probe.failed_toolkit == revision and not probe.altered_files
                        and probe.main_failed_tests(main_log, lane) == failures)
            finally:
                self.reset(head)
        except (OSError, subprocess.SubprocessError, processes.TimedOut) as error:
            self.say(f"whether {lane} fails on origin/main with the new toolkit could not be determined: {error}")
            return None
        if not same or text(self.checkout, "rev-parse", MAIN) != base:
            self.say(f"{lane}'s failure on the batch was not confirmed on origin/main with the new toolkit "
                     f"(exit {status_}); see {main_log}")
            return None
        return (f"{lane} fails the same tests on origin/main at {base[:12]} without any entry, after Queuekeeper "
                f"changed from {before} to {revision}. No entry is sent back: fix main or the toolkit, then resume "
                f"the queue; see {main_log} and the failed batch's {log}")

    def toolkit_comparison(self, base):
        """Compare the failed lane with its passing queue gate at base, or a kept whole pass as a weaker lead."""
        if not base or not self.failed_lane or not self.failed_toolkit: return ""
        with contextlib.suppress(KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
            before = self.landed_gate_toolkit(base)
            source = "The passing queue gate"
            if before is None:
                receipt = count_history.lane_receipt(remote.passed(self.checkout, self.failed_lane, base))
                if receipt.get("outcome") == "passed": before = clean_gate_toolkit(receipt, base)
                source = f"A kept passing run of {self.failed_lane}"
            if before and before != self.failed_toolkit and text(self.checkout, "rev-parse", MAIN) == base:
                return (f" Queuekeeper revision for the failed lane: {self.failed_toolkit}. "
                        f"{source} on origin/main at {base[:12]} used {before}.")
        return ""

    def settle_failure(self, entry, log, why, runner=None, **fields):
        """Keep only the dispatch of the gate that actually rejected this entry, with fields such as conflictWith."""
        dispatch = (self if runner is None else runner).failed_dispatch
        details = {"failedDispatch": dispatch[1]} if dispatch is not None and dispatch[0] == log else {}
        self.queue.settle(entry, FAILED, why=why, log=str(log), **details, **fields)

    def send_back(self, applied, log, entry, why, fields, facts="", *, runner=None):
        """Settle entry, the one of applied that blame found, as failed, and queue the rest to gate again at once."""
        self.settle_failure(entry, log, f"the queue's lanes fail on this commit on top of origin/main: {why}. Fix "
                                       f"it and add it again.{facts}", runner, **fields)
        self.queue.mark([other for other in applied if other["id"] != entry["id"]], QUEUED)

    def suite_top(self, command):
        """The top-level directory of the suite command runs, as qk unittest takes it: -t, else -s, else the checkout."""
        found = {}
        for index, word in enumerate(command):
            name, equals, value = word.partition("=")
            if name in ("-s", "--start-directory", "-t", "--top-level-directory"):
                found[name.lstrip("-")[0]] = value if equals else (command[index + 1] if index + 1 < len(command) else ".")
        return self.checkout / found.get("t", found.get("s", "."))

    def mark_flaky(self, flakes, base):
        """Add a FLAKY trailer for each flake to HEAD, the tip of a batch that lands with them, and return the new
        HEAD, as mark_ungated does; a HEAD at base stays."""
        if self.head() == base: return base
        trailers = [word for flake in flakes for word in ("--trailer", f"{FLAKY}: {flake_words(flake)}"
                                                          + (f"; {flake['issue']}" if flake.get("issue") else ""))]
        git(self.checkout, "commit", "--amend", "--no-verify", "--no-edit", "--allow-empty", *trailers, hooks=False,
            check=True)
        return self.head()

    def failed(self, applied, log, facts="", *, runner=None):
        """Bisect: the oldest half next. A lone entry that fails is the one to send back, saying facts
        (rejection_facts)."""
        if len(applied) == 1:
            why = f"the queue's lanes fail on this commit on top of origin/main: fix it and add it again.{facts}"
            self.say(f"{applied[0]['id']}: {why}")
            self.settle_failure(applied[0], log, why, runner)
            # An entry on its own was no suspect of a bisect, which goes on where it was.
            if not self.alone: self.limit, self.suspects = None, 0
            return
        self.queue.mark(applied, QUEUED)
        self.remember_failures(log)
        self.suspects = len(applied)
        self.limit = max(1, len(applied) // 2)
        self.say(f"{len(applied)} commits fail together: next the oldest {self.limit}")

    def remember_failures(self, log):
        """Add the tests that log's measured gate failed by to the bisect's (slept_split). A bisect that is not under
        way starts from none."""
        if not self.suspects: self.bisect_failures = set()
        self.bisect_failures |= summary_failures(log) or set()

    def slept_split(self, entries, result, log, say=None):
        """Whether a gate of entries that gave no verdict only because this Mac slept still splits them as a failure
        would (vocaro/queuekeeper#531). That requires a bisect under way, more than one entry, and a run that failed
        only by tests a measured gate of this bisect failed by (slept_repeat). It sends no entry back: a lone entry
        gives no verdict as before, since only a lane's verdict blames a commit."""
        if result != lane_results.UNMEASURED or self.alone or not self.suspects or len(entries) < 2: return False
        names = slept_repeat(log, self.bisect_failures)
        if not names: return False
        (say or self.say)(f"no verdict only because this Mac slept, and the run failed only by "
                          f"{', '.join(sorted(names))}, as a measured gate of this bisect did: the {len(entries)} "
                          "are split as a failure splits them, and none is sent back for it")
        return True

    def passed(self, count):
        if self.alone: return
        self.suspects = max(0, self.suspects - count)
        self.limit = self.suspects or None

    def choose(self, waiting):
        """This round's batch of waiting, oldest first. A batch that passed comes first, to push. Then the oldest
        entry put first (queue_order.put_first), as by qk land --front, alone; then the oldest entries, as many as a
        bisect allows, up to the first one qk land --alone or --no-gate puts on its own, or that entry alone when it is the oldest. alone says whether the
        batch is one entry an option put on its own, whose outcome leaves a bisect where it was."""
        batch = waiting[:self.limit] if self.limit else waiting
        self.alone = False
        if any(entry["state"] == PASSED for entry in batch): return batch
        first = put_first(waiting)
        if first is None and batch and (batch[0].get("noGate") or batch[0].get("alone")): first = batch[0]
        if first is not None:
            self.alone = True
            return [first]
        if self.retrying and tuple(entry["id"] for entry in batch[:len(self.retrying)]) == self.retrying:
            # Entries that arrived after the gate belong to a later batch, with their own retry budget.
            batch = batch[:len(self.retrying)]
        return batch[:next((index for index, entry in enumerate(batch) if entry.get("noGate") or entry.get("alone")),
                           len(batch))]

    def load_project(self):
        if self.start_project:
            self.start_project()
            self.start_project = None
            self.environment = environment()

    def entry_isolation(self, batch, check_base=True):
        """Resolve declared and current isolation for the actual entries a round is testing."""
        required = {}
        for entry in batch:
            for name, word in entry.get('isolationRequirements', {}).items():
                required[name] = isolation.resolve(name, required.get(name), isolation.addition(word))
        if check_base:
            for entry in batch:
                selected = check_landing(self.queue.main_checkout, self.protected,
                                         isolation_data(self.queue.main_checkout, entry["tip"]),
                                         lambda: self.own_paths(entry))
                for name, request in selected.items():
                    required[name] = isolation.resolve(name, required.get(name), request)
        return required

    def hosted_round(self, selected, base, config):
        """A round of hosted or combined validation: hosted_batches keeps its journal and speaks to GitHub, and its
        outcome is acted on here, where alone the bisect is counted and the entries are moved and settled
        (vocaro/queuekeeper#626). False when it found nothing to do."""
        from . import hosted_batches
        queue = self.queue
        inputs = hosted_batches.Round(selected, base, config, queue.root, queue.main_checkout, self.checkout,
                                      queue.directory, queue.logs)
        operations = HostedOperations(self, config, base)
        outcome = hosted_batches.run_round(inputs, operations)
        if isinstance(outcome, hosted_batches.Idle): return False
        if isinstance(outcome, hosted_batches.Requeue):
            queue.mark(outcome.entries, QUEUED)
        elif isinstance(outcome, hosted_batches.Rejected):
            self.alone = outcome.alone
            if outcome.why and len(outcome.entries) == 1:
                queue.settle(outcome.entries[0], FAILED, why=outcome.why, log=str(outcome.log))
                if not self.alone: self.limit, self.suspects = None, 0
            else:
                self.failed(outcome.entries, outcome.log)
            hosted_batches.discard(inputs)
        elif isinstance(outcome, hosted_batches.Merged):
            if outcome.remaining:
                self.reset(outcome.head)
                for entry in outcome.remaining:
                    queue.record(entry, candidateChecks=outcome.checks, batchPullRequest=outcome.number)
                self.settle_pushed(outcome.remaining, outcome.base, outcome.merge, outcome.base, None, {}, None,
                                   outcome.gate, executions=outcome.executions)
                self.passed(len(outcome.remaining))
            hosted_batches.retire(inputs, operations, outcome)
        return True

    def round(self):
        from . import hosted_batches
        queue = self.queue
        # What a push whose answer never came left, before anything is pushed or gated again.
        if not self.stacked and self.reconcile(): return True
        waiting = queue.waiting()
        if self.stacked:
            why = self.stacked.stale(waiting)
            if why: self.drop_stacked(why)
        batch = self.stacked.entries if self.stacked else self.choose(waiting)
        if not batch and not hosted_batches.active(queue): return False
        if not self.limit: self.bisect_landed = None
        self.early = None
        self.gate_executions = {}
        self.reused_gates = {}
        self.round_account, self.round_passes, self.round_ran = None, {}, {}
        self.narrowed = {}
        self.ran_whole = {}
        passed = [entry for entry in batch if entry["state"] == PASSED] if not self.stacked else []
        present = fetch_main(queue.main_checkout, self.say)
        self.protected = isolation_data(queue.main_checkout, MAIN) if present else {}
        hosted = configuration.validation_mode(self.protected) != "local" or hosted_batches.active(queue)
        if hosted:
            if not present: raise Hold(OWNER, "hosted validation requires an existing integration branch on GitHub")
            if self.stacked:
                self.drop_stacked("main now uses hosted batch validation")
                batch = self.choose(queue.waiting())
            base = text(queue.main_checkout, "rev-parse", MAIN)
            config = config_at(queue.main_checkout, base)
            return self.hosted_round(batch, base, config)
        if not self.stacked and self.original_checks_failed(batch, self.protected):
            queue.mark(batch, QUEUED)
            return True
        self.required_isolation = self.entry_isolation(batch, check_base=not self.stacked)
        if self.stacked and present:
            # A stack started during a bisect must still be on its exact base. Discard a stale one
            # before judging its already integrated tree by a main it will never run against.
            base = text(queue.main_checkout, "rev-parse", MAIN)
            if self.stacked.isolating and base != self.stacked.base:
                self.drop_stacked(f"origin/main is {base[:12]}, not the tip {self.stacked.base[:12]} it was gated on")
                return True
            self.required_isolation.update(check_landing(queue.main_checkout, self.protected,
                                                         isolation_data(queue.main_checkout, self.stacked.tip),
                                                         lambda: self.stacked.paths))
        if self.required_isolation:
            if any(entry.get('noGate') for entry in batch):
                raise isolation.Invalid('--no-gate cannot skip a required isolated lane; resubmit with the gate')
            self.start_project = None
        self.load_project()
        if not present: return self.first_landing(batch[0])
        # An environment's fault is no entry's: nothing is run, nor is an entry sent back, until it is mended.
        _, why = lane_python(self.environment.get("PATH") or os.defpath)
        if why: raise Hold(SESSION, why)
        self.prepare()
        self.toolkit()
        self.pin()
        earlier = queue.take_round_passes()
        if self.stacked: return self.adopted()
        if passed: return self.push_passed(passed)
        base = text(queue.main_checkout, "rev-parse", MAIN)
        self.jumped = {}
        parallel = ()
        if self.alone and batch[0].get("screenAhead"):
            # It went ahead of a batch that waited for an unlocked screen; as a docs entry does, it waits for them
            # if it fails, since it may need one (back_in_line).
            self.jumped[batch[0]["id"]] = list(batch[0]["screenAhead"])
            queue.record(batch[0], screenAhead=None)  # its turn is this round's, whatever comes of it
        if not self.alone:
            try: main_settings = config_at(queue.main_checkout, base)
            except ValueError: main_settings = None
            if main_settings is not None:
                batch = self.docs_ahead(waiting, batch, main_settings)
                if not self.alone and not self.limit and batch == waiting:
                    batch, parallel = self.disjoint_batch(batch, main_settings)
        applied = self.integrate(batch, base)
        if not applied:
            if not self.alone: self.limit, self.suspects = None, 0
            return True
        head = self.head()
        config = self.settings(base, head)
        queue.mark(applied, TESTING)
        self.say(f"testing {len(applied)} entr{'y' if len(applied) == 1 else 'ies'} at {head[:12]} on {base[:12]}"
                 + (" at the front of the queue, as qk land --front asked" if applied[0].get("front") else
                    " ahead of the batch that waits for an unlocked screen, as its lanes need none"
                    if applied[0].get("screenAhead") else
                    " as a batch of its own, as qk land --alone asked" if applied[0].get("alone") else ""))
        ungated = self.ungated(applied, config)
        self.ungating = bool(ungated)
        # Without renames, so that a file moved into a docs path also names the path it left.
        changed = self.changed(base, head)
        docs = None if ungated else docs_lanes(config, changed)
        named = unread_named(config, changed) if docs else {}
        if docs: self.say(f"no code lane reads any path the batch changes, by main's queue.unread"
                          + (" and its gate lanes' inputs, none of which names "
                             f"{next(path for path in changed if skips_by_inputs(config, path))}"
                             if any(skips_by_inputs(config, path) for path in changed) else "") + ": running only "
                          f"{', '.join(docs)}, "
                          "which is no gate of the pushed commit"
                          + (f"; queue.unread.paths names {named_said(named)}" if named else ""))
        round_name = f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}"
        beside = self.beside(waiting, batch, base, config, docs, ungated, changed)
        # A batch that changes documents and code runs main's docs lanes too, both halves of a bisect alike (#122).
        lanes = beside.lanes if beside else None if docs or ungated else lanes_of(config, changed)
        also = [lane for lane in lanes if lane != PROVISION and lane not in lanes_of(config)] if lanes else []
        if also:
            self.say(f"the batch changes documents beside code: running {', '.join(also)} as well as the gate, for "
                     "what only the docs lanes check")
        held = gate_held(config, changed, affected_lanes(config, changed)) if lanes else {}
        if held:
            self.say(f"the batch changes documents beside code: the gate runs the tests of {', '.join(held)}, which "
                     "wait for no admission of their own")
        selected = affected_lanes(config, changed) if lanes and not beside else None
        if selected and selected != gate_lanes(config):
            left = [lane for lane in gate_lanes(config) if lane not in selected]
            self.say(f"by main's {selects_by(config)}, the batch's paths select {', '.join(selected)} of the gate lanes, "
                     f"not {', '.join(left)}")
        # Of a gate lane group, only the lanes the batch's paths select (group_members); a bisect's halves run them all.
        chosen = group_members(config, lanes, changed) if lanes and not beside else {}
        only = {"members": chosen} if chosen else {}
        narrowed = self.narrow(base, head, lanes, changed) if lanes and not beside and not self.limit else {}
        if narrowed: only["narrowed"] = narrowed
        # Each entry's record keeps why its gate ran whole, and loses what an earlier round said.
        for entry in applied:
            if not self.ran_whole and not entry.get("wholeGate"): continue
            entry["wholeGate"] = dict(self.ran_whole) or None
            queue.record(entry, wholeGate=entry["wholeGate"])
        self.role = "older half" if beside else "batch"
        # The preflight lanes and the docs check run unadmitted first, whatever the batch changes (#169).
        self.checks = quick_lanes(config, code=not docs)
        if beside: beside.checks = self.checks
        # Only an ordinary round is timed for landing estimates: no bisect's half, split batch or rerun (keep).
        ran = ungated["lanes"] if ungated else docs or lanes
        load = landing_estimate.workload(config, ran, {} if ungated or docs else chosen) \
            if not beside and not self.limit and not parallel and ran is not None else None
        self.round_timing = {"entries": [entry["id"] for entry in applied], "started": time.time(),
                             "asleep": remote.asleep(), "workload": load} if load else None
        self.begun(round_name, head, base, applied, beside, workload=load)
        # Docs entries can land beside these gates (docs_beside, #394). A bisect can test later entries against
        # main in a separate checkout if the Macs running its checks leave another eligible.
        isolating = False
        if beside:
            self.lane_now = beside.lane_now = None
            result, log = self.watched(self, config, lanes, base, head, [*applied, *beside.newer],
                                       lambda: beside.both(self, lanes, round_name), isolating=True, companion=beside)
        elif (self.limit or self.alone) and not (docs or ungated):
            # A bisect's lone entry gates on the main before the bisect's landings too, beside its own gate, for
            # whether it fails only with them (vocaro/queuekeeper#263).
            self.early = self.beforehand(config, applied, base, lanes)
            isolating = bool(self.limit and not self.alone and not self.early)
            self.lane_now = None
            try: result, log = self.watched(self, config, lanes, base, head, applied,
                                            lambda: self.gate(lanes, round_name, **only), stacks=isolating,
                                            isolating=isolating, docs=not applied[0].get("alone"))
            except BaseException:
                if self.early: self.early.finish(False)
                raise
            if self.early: self.early.finish(bool(result) and result not in NO_VERDICT and result != WITHDRAWN)
        elif self.alone or docs or ungated:
            result, log = self.gate(ungated["lanes"] if ungated else docs or lanes, round_name,
                                    **({} if ungated or docs else only))
        else:
            self.lane_now = None
            split = {"parallel": parallel} if parallel else {}
            reuse = {"reuse": (config, applied)} if self.offer_passes(config, applied, base, head, round_name, earlier) \
                or any(entry.get("gateCandidates") for entry in applied) else {}
            self.overtake_config = config if not self.limit and not parallel else None
            try:
                result, log = self.watched(self, config, lanes, base, head, applied,
                                           lambda: self.gate(lanes, round_name, **reuse, **only), **split)
            finally: self.overtake_config = None
        self.prune()
        if not beside:
            if self.back_in_line(applied, result):
                self.drop_stacked("an older entry goes first")
                return True
            outcome = self.older(config, applied, base, head, docs, ungated, result, log, round_name)
            if self.pending is not None and self.pending.isolating:
                if result == WITHDRAWN: self.drop_stacked("the gate during isolation was withdrawn")
                else: self.after_isolation_stack()
            else: self.after_stack(outcome, self, config)
            return True
        found, searched = None, False
        # The flakes either half's rerun finds before the round knows whether the search runs say what became of the
        # bisect, not that it landed (release, vocaro/queuekeeper#302).
        self.withholding = beside.withholding = True
        try:
            if result and result not in NO_VERDICT and result != WITHDRAWN:
                result, log, found = self.weigh_gate(config, applied, base, head, result, log, round_name)
            flakes = found.flakes if found else None
            older_passes = not result or bool(flakes)
            # The newer half's failed tests are rerun before either half lands, so that a half that passed only by its
            # flakes counts as passed here too, and both passing starts the search for the entries that fail together
            # (vocaro/queuekeeper#261). Until then a flake in either half landed the older and blamed a newer alone.
            searched = older_passes and (beside.result[0] == 0 or beside.counted(config, base)) \
                and self.together(config, base, applied, beside, lanes, round_name, flakes or [])
        finally:
            # together released them already, with what it did, if it ran: these are the flakes of halves that land.
            for half in (self, beside): half.release()
        if searched:
            self.after_isolation_stack()
            return True
        # What passed beside lands at once while the older half bisects on; after the older half's push when both
        # passed, since the older go first when both can (Beside.weigh).
        if not older_passes: beside.weigh(config, base, older_landed=False, older=found)
        # A failed older half that was not rerun, having no verdict, found nothing.
        outcome = self.older(config, applied, base, head, docs, ungated, result, log, round_name, found or Evidence())
        if older_passes: beside.weigh(config, base, older_landed=outcome == LANDED, older=found)
        self.after_beside(beside, applied, outcome)
        self.after_isolation_stack()
        return True

    def offer_passes(self, config, applied, base, head, round_name, earlier):
        """Whether this ordinary round's gate may use, or leave for the next, a pass of a lane main's queue.reuseGate
        names (vocaro/queuekeeper#671). earlier is what the round just before left (Queue.take_round_passes), offered
        to the gate only when it tested the same commits on the same base for the same entries under the same
        conditions (gate_reuse.carried); each lane is verified again before it is used."""
        if self.limit or not config.get("queue", {}).get("reuseGate"): return False
        try: self.round_account = gate_reuse.account(self.checkout, round_name, base, head, applied, self.run_environment())
        except pins.Unpinned: return False  # the gate says so itself
        self.round_passes, why = gate_reuse.carried(earlier, self.round_account)
        if why: self.say(f"every lane runs: nothing round {earlier.get('round')} passed is reused, as {why}")
        return self.round_account is not None

    def leave_passes(self, runner, result):
        """Leave the lanes that passed in this round for the next, after a round with no failure: one whose last lane was
        unmeasured or that no Mac admitted. Not one whose Mac failed the lane by a fault of its own, whose tests passed in
        a gate that failed (voided_gate), or that ran in another checkout (a Stack). A lane this round reused keeps the
        source it had, so that its age counts from the run and no reuse is reused."""
        if (runner is not self or not self.round_account or result not in (lane_results.UNMEASURED, resources.BUSY)
                or self.void_cause or self.gate_host_fault or self.gate_remote_host_fault or self.gate_system_crash):
            return
        lanes = {**{lane: source for lane, source in self.reused_gates.items() if source.get("round")}, **self.round_ran}
        if not lanes: return
        try: now = gate_reuse.conditions(self.run_environment())
        except pins.Unpinned: return
        if now is None or now != self.round_account["conditions"]: return
        self.queue.keep_round_passes({**self.round_account, "lanes": lanes})
        self.say(f"the next round may reuse {', '.join(lanes)}, which passed, if it tests the same commits on the same "
                 "main and nothing they ran on has changed")

    def first_landing(self, entry):
        """Gate entry alone and create main from its tip, as origin has no main yet (#10): the owner's choice for a
        repository created empty. Its own queuekeeper.json gates it, less what only main may say (as_batch), with its
        lanes for every path it holds and never the docs lanes alone. On a pass, after the pre-push hook, its tip is
        pushed only while main is still absent (--force-with-lease), so that nothing ungated lands and nothing on main
        is rewritten; a main created meanwhile queues it again, for the next round to land it on top of that main or
        find main already holds it. A failure sends it back, and no verdict counts as any round's does."""
        queue, tip = self.queue, entry["tip"]
        self.prepare(start=tip)
        self.toolkit()
        self.pin()
        self.jumped, self.alone, self.ungating = {}, True, False
        self.reset(tip)
        self.gating = (entry["id"],)
        config = as_batch(self.judged(f"the entry at {tip[:12]}"))
        changed = git_paths(self.checkout, "ls-tree", "-r", "--name-only", tip)
        try: lanes = lanes_of(config, changed)
        except ValueError as error:
            queue.settle(entry, FAILED, why=f"origin has no main yet, and this entry's queuekeeper.json, which would "
                                            f"gate the landing that creates it, cannot: {error}")
            return True
        queue.mark([entry], TESTING)
        self.say(f"testing {entry['id']} at {tip[:12]} alone: origin has no main yet, so this landing creates it, "
                 f"gated by the entry's own queuekeeper.json, all but its queue.{' and queue.'.join(MAIN_ONLY)}")
        round_name = f"{time.strftime('%Y%m%d-%H%M%S')}-{tip[:8]}"
        self.role = "batch"
        self.checks = quick_lanes(config, code=True)
        self.begun(round_name, tip, None, [entry])
        result, log = self.gate(lanes, round_name)
        self.prune()
        if result in NO_VERDICT or result == WITHDRAWN:
            self.older(config, [entry], None, tip, None, None, result, log, round_name)
            return True
        unstarted = self.unstarted(result)
        if unstarted:
            queue.mark([entry], QUEUED)
            queue.hold(worded(SESSION, f"{self.failed_lane} could not start{self.ran_where}: {unstarted}. Its command "
                                       "never ran, so this says nothing of the commits that create main and none is "
                                       f"sent back: {self.start_fix()}; see {log}"))
            return True
        self.reset_no_verdict()
        if result:
            why = "the queue's lanes fail on this commit, gated alone to create main: fix it and add it again."
            self.say(f"{entry['id']}: {why}")
            self.settle_failure(entry, log, why)
            return True
        current = queue.read(entry["id"])
        if current is None or current["state"] not in WAITING:
            self.say(f"{entry['id']} was removed during the run: nothing creates main")
            return True
        return self.create_main(config, entry, tip)

    def create_main(self, config, entry, tip):
        """Push tip, which passed its gate alone, as origin's new main (first_landing), after the pre-push hook, which
        runs as for any landing, since only main may say that lanes cover it. The lease says main must still be absent:
        one created meanwhile queues entry again, and the next round lands it on top of that main, or finds main
        already holds it. A refusal specific to the entry sends it back."""
        required = self.isolation_for(isolation_data(self.checkout, tip), lanes_of(config))
        if any(not self.isolated_pass(name, request, tip) for name, request in required.items()):
            self.queue.mark([entry], QUEUED)
            return True
        result, log = self.pre_push(tip, bool(required))
        if result in NO_VERDICT:
            busy = self.settle("the pre-push hook runs")
            if busy:
                self.send_back_publication([entry], log, f"the pre-push hook gave no verdict, exit {result}, on "
                                           f"{tip[:12]}, which would create main, and {busy}")
                return True
            result, log = self.pre_push(tip, bool(required))
        if result in NO_VERDICT:
            self.send_back_publication([entry], log, f"the pre-push hook gave no verdict, exit {result}, twice on "
                                       f"{tip[:12]}, which would create main")
            return True
        if result:
            self.send_back_publication([entry], log, f"the pre-push hook refused {tip[:12]}, exit {result}"
                                       + hooks_elsewhere(self.checkout))
            return True
        marker = {"batch": [entry["id"]], "attempts": [{"head": tip, "base": None, "at": time.time()}]}
        if self.measured: marker["gate"] = self.measured
        if self.gate_executions: marker["gateExecution"] = self.gate_executions
        started, retrying = self.publication_callbacks([entry], marker)
        try:
            pushed = reach(self.checkout, "push", "--no-verify", "--force-with-lease=refs/heads/main:", "origin",
                           f"{tip}:refs/heads/main", say=self.say, started=started, retrying=retrying)
        except subprocess.TimeoutExpired as error:
            self.unanswered([entry])
            raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: the push of {tip[:12]}, which would create main, gave no "
                               f"answer in {error.timeout:g}s; the next round's fetch says whether it did") from error
        said = pushed.stderr.strip()
        if pushed.returncode == 0:
            git(self.checkout, *FETCH)
            self.say(f"pushed {tip[:12]}, creating main")
            self.settle_pushed([entry], None, tip, None, None, {}, None, self.measured,
                               executions=self.gate_executions)
            return True
        if STALE_LEASE.search(said) and fetch_main(self.queue.main_checkout, self.say):
            self.say(f"main was created while {entry['id']} gated, so its push, which creates main only while there is "
                     "none, was refused: queued again, to land on top of that main")
            self.drop_answered_publication([entry])
            self.queue.mark([entry], QUEUED)
            return True
        if unreached(said):
            self.unanswered([entry])
            raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: the push of {tip[:12]}, which would create main, did not "
                               f"reach the remote in {len(BACKOFF) + 1} tries: {said}")
        if REJECTED_MAIN.search(said) and self.same_push_remote():
            if fetch_main(self.queue.main_checkout, self.say):
                # Let the next round reconcile an earlier uncertain attempt or gate atop the new main.
                self.drop_answered_publication([entry])
                self.queue.mark([entry], QUEUED)
            else:
                self.rejected_push([entry], tip, pushed)
            return True
        if REFUSED.search(said) or REJECTED_MAIN.search(said):
            reason = f"the push of {tip[:12]}, which would create main, was refused: {said or 'no output'}"
            self.check_unanswered([entry], reason)
            self.queue.drop_field([entry], "publishing")
            raise Hold(OWNER, reason)
        self.unanswered([entry])
        raise Hold(CLEARS, f"{PUBLICATION_UNVERIFIED}: the push of {tip[:12]}, which would create main, "
                           f"ended without a definitive answer: {said or 'no output'}")

    def docs_ahead(self, waiting, batch, config):
        """This round's batch, once docs-only entries are kept out of code batches: the
        docs-only entries that can go ahead (docs_first), in a round of their own on the docs lanes, when batch holds
        any other entry; else batch less the docs-only entries, which wait for a round of their own (without_docs),
        unless a bisect is going on; else batch. A round of docs entries is alone, so that its outcome leaves a bisect
        where it was, and jumped holds, by entry, the older entries each goes ahead of (back_in_line)."""
        if self.local_retry_lane is not None and self.retrying == tuple(entry["id"] for entry in batch):
            return batch
        docs = docs_first(waiting, config, self.own_paths)
        ids = {entry["id"] for entry in docs}
        if docs and any(entry["id"] not in ids for entry in batch):
            self.alone = True
            for entry in docs:
                older = waiting[:waiting.index(entry)]
                self.jumped[entry["id"]] = [other["id"] for other in older if other["id"] not in ids]
            rest = len(waiting) - len(docs)
            self.say(f"{len(docs)} docs-only entr{'y' if len(docs) == 1 else 'ies'} land{'s' if len(docs) == 1 else ''} "
                     f"first, on the docs lanes alone, never in a code batch; the other {rest} wait for the next round")
            return docs
        if self.limit: return batch
        code = without_docs(batch, config, self.own_paths)
        if code and len(code) < len(batch):
            self.say(f"the {len(batch) - len(code)} docs-only entr{'y' if len(batch) - len(code) == 1 else 'ies'} "
                     "of the batch wait for a round of their own on the docs lanes, behind an older entry that changes "
                     "the same paths")
            return code
        return batch

    def disjoint_batch(self, batch, config):
        """Leave a disjoint suffix to run as a stack on the prefix, if both can go to different Macs.

        Keep queue order, and split only when the prefix and suffix share neither a changed path nor an actual
        gate lane. A gate still tests the exact tree that it would push if its prefix lands. The ordinary stack
        handles an unavailable Mac, a failed prefix, or a changed base without a second publication path.
        """
        if len(batch) < 2 or self.no_verdicts or self.locked_screens or getattr(self, "host_faults", 0) \
                or getattr(self, "retrying", ()): return batch, ()
        if any(entry.get("waitsFor") or entry["state"] != QUEUED
                                 or entry["id"] in self.parallel_prefix for entry in batch):
            return batch, ()
        if not lane_inputs_all(config) or configured(config, PROVISION): return batch, ()
        hosts = farm.destinations()
        if not hosts: return batch, ()
        paths = [self.own_paths(entry) for entry in batch]
        if any(not files or docs_lanes(config, files) for files in paths): return batch, ()
        footprints = [gate_footprint(config, files) for files in paths]
        settings = config.get("lanes", {})
        last_path = {path: i for i, files in enumerate(paths) for path in files}
        last_lane = {lane: i for i, lanes in enumerate(footprints) for lane in lanes}
        older_paths, last_overlap = set(), 0
        for split, (files, footprint) in enumerate(zip(paths[:-1], footprints), start=1):
            older_paths.update(files)
            last_overlap = max(last_overlap, *(last_path[path] for path in files),
                               *(last_lane[lane] for lane in footprint))
            if last_overlap >= split: continue
            newer_paths = set().union(*paths[split:])
            older, newer = lanes_of(config, older_paths), lanes_of(config, newer_paths)
            if offerable(config, older) or offerable(config, newer): continue
            if any(settings.get(lane, {}).get("foreground") for lane in [*older, *newer]):
                continue
            final = {older[-1], newer[-1]}
            # The first gate will choose its own Mac. Check both orders before deferring part of its batch.
            vm_placement = isolation.effective_vm_policy(config, getattr(self, "protected", {}))["placement"]
            if any(self.stack_room((), None, (), settings, lane, vm_placement=vm_placement)
                   or self.stack_room(hosts, None, ("--offload-only",), settings, lane, vm_placement=vm_placement)
                   for lane in final):
                continue
            prefix, suffix = batch[:split], batch[split:]
            self.parallel_prefix = {entry["id"] for entry in prefix}
            self.say(f"gating the oldest {len(prefix)} first, with the other {len(suffix)} eligible to stack: "
                     "their paths and gate lanes are disjoint")
            return prefix, tuple(entry["id"] for entry in suffix)
        return batch, ()

    def back_in_line(self, applied, result):
        """Whether a round of docs entries, or of an entry that went ahead of a gate waiting for an unlocked screen
        (first_ungated), that went ahead of older entries (jumped), and failed its lanes, was
        queued again behind them: each such entry waits for those entries (waitsFor), since it may need one of them,
        as a link needs the file an older entry adds. One that failed with no older entry behind it fails as any does."""
        if not result or result in NO_VERDICT or result == WITHDRAWN: return False
        behind = {entry["id"]: self.jumped.get(entry["id"]) for entry in applied if self.jumped.get(entry["id"])}
        if not behind: return False
        for entry in applied:
            if entry["id"] in behind: self.queue.record(entry, waitsFor=behind[entry["id"]])
        self.queue.mark(applied, QUEUED)
        self.say(f"the lanes failed ahead of older entries: {', '.join(behind)} queued again behind them, on "
                 "top of which they fail or land")
        return True

    def docs_beside(self, config, applied):
        """Land the docs-only entries waiting behind applied, the batch gating now, beside its gate, on the docs lanes
        in a checkout of their own (DOCS_SUFFIX). docs_first selects entries whose changed paths let the code result
        carry over, including the requirement that the paths name no extra checks. None goes while an entry put first
        by qk land, or a batch that passed, waits to go first. One whose docs lanes fail waits in line for applied and the older entries (waitsFor). None goes
        beside a project's first landing, since the docs lanes are main's and main has no configuration yet."""
        if not has_config(self.queue.main_checkout, MAIN): return
        waiting = self.queue.waiting()
        ids = {entry["id"] for entry in applied}
        if not ids <= {entry["id"] for entry in waiting}: return
        rest = [entry for entry in waiting if entry["id"] not in ids]
        if any(entry.get("front") or entry.get("noGate") or entry.get("screenAhead") or entry["state"] == PASSED
               for entry in rest): return
        gating = set().union(*(self.own_paths(entry) for entry in applied))
        docs = docs_first(rest, config, self.own_paths, blocked=gating, gating=ids)
        if not docs: return
        runner = Beside(self, self.queue.home / f"{self.queue.main_checkout.name}{DOCS_SUFFIX}",
                        "docs beside the gate")
        runner.prepare()
        reach(runner.checkout, *FETCH, say=runner.say, check=True)
        base = text(runner.checkout, "rev-parse", MAIN)
        landing_ = runner.integrate(docs, base)
        if not landing_: return
        head = runner.head()
        main = config_at(self.queue.main_checkout, base)
        lanes = docs_lanes(main, runner.changed(base, head))
        if not lanes: return
        self.queue.mark(landing_, TESTING)
        runner.say(f"{len(landing_)} docs-only entr{'y' if len(landing_) == 1 else 'ies'} at {head[:12]} on "
                   f"{base[:12]}: running only {', '.join(lanes)}, beside the gate of {len(applied)}, no code lane")
        result, log = runner.gate(lanes, f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}", quick=quick_lanes(main))
        if not result:
            current = [self.queue.read(entry["id"]) for entry in landing_]
            if any(entry is None or entry["state"] not in WAITING for entry in current):
                runner.say("an entry was removed during the run: queued again")
            else:
                runner.keep(landing_, base, head, lanes)
                if runner.push(main, landing_, base, lanes) != QUEUED: return
            self.queue.mark(landing_, QUEUED)
            return
        if result in NO_VERDICT or result == WITHDRAWN:
            runner.say(f"no verdict (exit {result}): queued again")
            self.queue.mark(landing_, QUEUED)
            return
        for entry in landing_:
            older = [other["id"] for other in waiting[:waiting.index(entry)]
                     if other["id"] not in {each["id"] for each in landing_}]
            self.queue.record(entry, waitsFor=older)
        self.queue.mark(landing_, QUEUED)
        runner.say(f"the docs lanes failed beside the gate, exit {result}: queued again behind the batch gating and "
                   f"the older entries, on top of which they fail or land; see {log}")

    def docs_between(self, config, entries, old, new):
        """Whether new, a commit of main, differs from old only by documents the passed result of entries, gated on
        old, carries over (carried_over), as docs entries landed beside its gate make it differ."""
        files = set().union(*(self.own_paths(entry) for entry in entries))
        return all(carried_over(path, config, files) for path in self.changed(old, new))

    def begun(self, round_name, head, base, applied, beside=None, adopted=False, workload=None):
        """Start the round's account (ROUND_FILE): its batch, and, while bisecting, how many entries the bisect
        suspects and the size of each half, the newer 0 while it waits for the older. The gates still running, a
        stacked one among them, keep their records."""
        ids = ", ".join(str(entry["id"]) for entry in applied)
        self.round_label = f"round {round_name} (entr{'y' if len(applied) == 1 else 'ies'} {ids})"[:resources.ORIGIN_LIMIT]
        bisect = None
        if self.limit:
            bisect = {"suspects": self.suspects, "older": len(applied), "newer": len(beside.newer) if beside else 0}
        def change(state):
            state.update(round=round_name, started=time.time(), asleep=remote.asleep(), head=head, base=base, pid=os.getpid(),
                         entries=[entry["id"] for entry in applied], bisect=bisect, adopted=adopted, waiting=None,
                         waitingSince=None, workload=workload)
            state.pop("failure", None)
            state.pop("together", None)
            state.pop("reused", None)
            state.setdefault("gates", {})
        self.queue.note(change)
        self.queue.emit("round.began", round=round_name, head=head, base=base, adopted=adopted or None,
                        entries=[entry["id"] for entry in applied], bisect=bisect)

    def reset_no_verdict(self):
        self.no_verdicts = self.locked_screens = self.host_faults = 0
        self.only_host_faults = True
        self.retrying = ()
        self.local_retry_lane = None

    def send_back_no_verdict(self, applied, log, reason, runner, **fields):
        """Finish the affected entries without attributing a test failure, and preserve a read-only diagnosis."""
        self.reset_no_verdict()
        if not self.alone: self.limit, self.suspects = None, 0
        return self.send_back_with_diagnosis(applied, log, reason, runner, noVerdict=True, **fields)

    def send_back_publication(self, batch, log, reason):
        """Finish a batch whose gate passed but whose publication was refused (#24)."""
        self.check_unanswered(batch, reason)
        return self.send_back_with_diagnosis(batch, log, reason, self, publicationRefused=True)

    def send_back_with_diagnosis(self, entries, log, reason, runner, **fields):
        doctor_log = log.with_name(f"queue-doctor-{log.name}")
        setup_log = log.with_name(f"setup-doctor-{log.name}")
        self.say(f"sending back {', '.join(entry['id'] for entry in entries)}: {reason}; "
                 f"see {log}. Recording setup and queue doctor reports")
        if getattr(runner, 'last_isolated_attempt', None):
            words = recovery.isolated_doctor(runner.last_isolated_attempt)
            if words:
                runner.record_diagnosis(words[1:], setup_log, trusted=True)
            else: setup_log.write_text(reason + '\n')
            doctor_log.write_text(reason + '\n')
        else:
            runner.record_diagnosis(["doctor", "--check-only"], setup_log)
            runner.record_diagnosis(["queue", "doctor"], doctor_log)
        why = f"{reason}; see {log}. Address the cause before landing again."
        for entry in entries:
            self.settle_failure(entry, log, why, runner, doctorLog=str(doctor_log), setupDoctorLog=str(setup_log),
                                **fields)
        return FAILED

    def record_diagnosis(self, words, log, *, trusted=False):
        """Keep diagnostics best-effort and bounded, even when hosts are unhealthy."""
        command = (configuration.queuekeeper_command(self.checkout, words, TOOLKIT_ROOT) if trusted else
                   toolkit_command(self.checkout, words, self.toolkit_root()))
        try:
            processes.run(command, cwd=self.checkout, log_path=log, timeout=DOCS_CHECK_LIMIT, env=self.run_environment())
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            message = f"could not finish qk {' '.join(words)}: {error}"
            self.say(message)
            with contextlib.suppress(OSError), log.open("a") as report:
                report.write(message + "\n")

    def no_verdict(self, config, applied, result, log, runner):
        """Retry a batch whose lanes gave no verdict until its limit, then send it back (older), or hold the queue
        when the last run could not run a tool its Mac has to have installed (plugins.HOST_MISSING_TOOL)."""
        queue = self.queue
        queue.mark(applied, QUEUED)
        attempted = tuple(entry["id"] for entry in applied)
        if attempted != self.retrying:
            self.reset_no_verdict()
            self.retrying = attempted
        # This worker exits, as before a round, so the run counts toward no bound. The
        # worker's own answer decides, so that a lane that merely exits with this status cannot end worker after
        # worker.
        if result == remote.LOST_ACCESS: self.connected()
        full = runner.out_of_space(result, log)
        if full:
            # A run again would fill the same disk, so the queue holds at once for a session to free space, and
            # the batch's commits are not blamed: on 2026-11-14 a gate that ran out of space hung for about 90
            # minutes, and on 2026-11-15 one whose log could not be written was sent back (vocaro/queuekeeper#162).
            self.reset_no_verdict()
            queue.hold(worded(SESSION, f"a lane ran out of disk space{runner.ran_where}: {full}. That is the "
                                       "host's, not the batch's, and no entry is sent back: free space with "
                                       f"`{qk_said('disk --delete', queue.root)}`, or by removing what "
                                       f"`{qk_said('disk', queue.root)}` lists, then resume the queue; see {log}"))
            return NO_VERDICT_OUTCOME
        self.only_host_faults &= getattr(runner, "gate_host_fault", None) == log and log is not None
        crash = getattr(runner, "gate_system_crash", None)
        if crash is not None and crash[0] == log and log is not None:
            return self.system_crash(config, applied, log, runner, *crash[1:])
        locked = runner.screen_locked(result, log)
        if locked:
            self.only_host_faults = False
            # A run a locked screen voided has its own limit, and the lane runs next only on an unlocked Mac
            # (historical issue 293).
            lane, reading = locked
            self.unlocked.add(lane)
            # What `qk queue doctor` reads (screen_hints) to suggest that a lane declare what it needs.
            queue.emit("gate.screen-locked", lane=lane, reading=reading,
                       declared="unlockedScreen" in (config.get("lanes", {}).get(lane) or {}))
            self.say(f"no verdict (exit {result}){runner.ran_where}: {lane} ran behind a locked screen, the last "
                     f"reading {reading}, which queue.noVerdictRuns does not count; its next run goes only to a "
                     "Mac whose screen reads unlocked" + self.count_locked(runner, config, lane, log))
            if self.locked_screens >= LOCKED_SCREEN_RUNS:
                return self.send_back_no_verdict(applied, log, f"{lane} ended behind a screen that locked during "
                                                 f"the run in {self.locked_screens} runs in a row, the last reading "
                                                 f"{reading}, the most LOCKED_SCREEN_RUNS allows "
                                                 f"({LOCKED_SCREEN_RUNS})", runner)
            self.leave_passes(runner, result)
            busy = self.settle("the lanes run", macs=lambda: self.retry_macs(config, runner))
            if busy:
                return self.send_back_no_verdict(applied, log, f"{lane} ran behind a locked screen, and {busy}", runner)
            return NO_VERDICT_OUTCOME
        # A run that waited for an unlocked Mac and exited 75 ran nothing, so it says nothing of the row of locks;
        # any other cause ends the row.
        if not (result == resources.BUSY and runner.lane_now and runner.needs_unlocked(runner.lane_now[0], config)):
            self.locked_screens = 0
        runs = no_verdict_runs(config)
        if log is not None and getattr(runner, "gate_remote_host_fault", None) == log:
            return self.host_fault(config, applied, result, log, runner, runs)
        self.no_verdicts += 1
        cause = runner.no_verdict_cause(result, log)
        gave = (f"the lanes gave no verdict in {self.no_verdicts} run{'' if self.no_verdicts == 1 else 's'} in a "
                f"row, the last with exit {result}{runner.ran_where}, {cause}")
        missing = getattr(runner, "gate_missing_tool", None)
        if self.no_verdicts >= runs and missing is not None and missing[0] == log:
            # Every later entry would end the same way, and nothing in the batch can fix it (vocaro/queuekeeper#682).
            self.reset_no_verdict()
            queue.hold(worded(SESSION, f"{runner.failed_lane} could not run a tool{runner.ran_where}, in the last of {runs} "
                                       f"run{'' if runs == 1 else 's'} without a verdict: {missing[1]}. That is not "
                                       "the batch's, and no entry is sent back. Get the owner's approval before "
                                       f"installing anything; see {log}"))
            return NO_VERDICT_OUTCOME
        if self.no_verdicts >= runs:
            reason = f"{gave}, the most queue.noVerdictRuns allows ({runs})" + runner.shared_timing(result, config)
            fields = {"failureKind": "host"} if self.only_host_faults else {}
            return self.send_back_no_verdict(applied, log, reason, runner, **fields)
        self.say(f"no verdict (exit {result})" + (f" from {runner.ran_on}" if runner.ran_on else "")
                 + f", run {self.no_verdicts} of at most {runs}"
                 # Name the reason an attempt could not start or measure the lane while retries remain.
                 + (f": {cause}" if result in (resources.BUSY, lane_results.UNMEASURED) else ""))
        self.leave_passes(runner, result)
        # Every retry waits, so that none starts into the load that voided the run before it, or another Mac's.
        busy = self.settle("the lanes run", macs=lambda: self.retry_macs(config, runner))
        if busy: return self.send_back_no_verdict(applied, log, f"{gave}, and {busy}", runner)
        return NO_VERDICT_OUTCOME

    def host_fault(self, config, applied, result, log, runner, runs):
        """Retry applied after a run another Mac voided by a verified fault of its own (gate_host_fault with its
        receiver), which queue.noVerdictRuns does not count, as the owner decided on 2026-11-27
        (vocaro/queuekeeper#68), as for a locked screen. HOST_FAULT_RUNS such runs in one
        retry series send the batch back. The next attempt goes only to this Mac when the lane may run here."""
        self.host_faults += 1
        lane = runner.failed_lane
        fault = f"{lane} gave no verdict (exit {result}){runner.ran_where} for a verified host build-cache fault of that Mac"
        if self.host_faults >= HOST_FAULT_RUNS:
            fields = {"failureKind": "host"} if self.only_host_faults else {}
            return self.send_back_no_verdict(applied, log, f"{fault}, in {self.host_faults} runs of this batch, "
                                             f"the most HOST_FAULT_RUNS allows ({HOST_FAULT_RUNS})", runner, **fields)
        lanes = config.get("lanes", {})
        settings, placed = lanes.get(lane), "; its next attempt is placed as usual"
        if settings is not None and not settings.get("foreground"):
            try:
                declined = remote.here_unfit(bool(settings.get("wholeHost")), admission(settings) == "exclusive",
                                            **remote.lane_needs(lanes, lane))
            except ValueError as error:
                declined = str(error)
            if declined is None:
                here = remote.settings_here()
                declined = here if isinstance(here, str) else \
                    remote.Eligibility(self.queue.root, config, lane=lane).refusal(None, here)
            if declined is None:
                self.local_retry_lane = lane
                placed = "; its next attempt goes only to this Mac"
        self.say(f"no verdict: {fault}, which queue.noVerdictRuns does not count (still {self.no_verdicts} of at "
                 f"most {runs}); {self.host_faults} such run{'' if self.host_faults == 1 else 's'} of this batch, and "
                 f"{HOST_FAULT_RUNS} send it back{placed}")
        busy = self.settle("the lanes run", macs=lambda: self.retry_macs(config, runner))
        if busy: return self.send_back_no_verdict(applied, log, f"{fault}, and {busy}", runner)
        return NO_VERDICT_OUTCOME

    def system_crash(self, config, applied, log, runner, lane, commit, crash):
        """What becomes of applied after lane, gating commit, failed only because a device's system process crashed,
        which a crash report corroborates (cli.system_crashed): the occurrence is kept in each entry's systemCrashes
        and the journal; the first for this lane and commit gates again once the Mac settles, outside
        queue.noVerdictRuns, and a second holds the queue for a session (the owner's decision, vocaro/queuekeeper#12).
        A commit is told apart by its tree: each round picks the batch onto main again, which makes the same changes
        on the same main a commit of another name."""
        queue = self.queue
        where = runner.ran_on or f"this Mac ({offload_host.mac_name()})"
        try:
            tree = git(runner.checkout, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}").stdout.strip()
        except (OSError, subprocess.SubprocessError):
            tree = ""
        occurrence = {"lane": lane, "commit": commit, "tree": tree or commit, "process": crash["process"],
                      **{key: crash[key] for key in ("device", "deviceKind", "simulator") if key in crash},
                      "report": crash.get("report"), "captured": crash.get("captured"), "tests": crash.get("tests"),
                      "mac": where, "log": str(log), "at": time.time()}
        earlier = []
        for entry in applied:
            current = queue.read(entry["id"]) or {}
            for seen in current.get("systemCrashes", []):
                if seen.get("lane") == lane and seen.get("tree", seen.get("commit")) == occurrence["tree"] \
                        and seen not in earlier:
                    earlier.append(seen)
            queue.record(entry, systemCrashes=current.get("systemCrashes", []) + [occurrence])
        queue.emit("gate.system-crash", lane=lane, commit=commit, process=crash["process"],
                   device=crash["device"], deviceKind=crash["deviceKind"], simulator=crash.get("simulator"),
                   report=crash.get("report"), mac=where,
                   entries=[entry["id"] for entry in applied], again=bool(earlier) or None)
        kind = crash["deviceKind"]
        a_device = f"{'an' if kind[:1] in 'aeiou' else 'a'} {kind}"
        def said(seen):
            seen = plugins.with_device(seen) or seen
            return (f"{seen['process']} on the {seen.get('deviceKind')} {seen.get('device')} on {seen.get('mac')} at "
                    f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(seen.get('at') or 0))}, crash report "
                    f"{seen.get('report')}, log {seen.get('log')}")
        if earlier:
            self.reset_no_verdict()
            queue.hold(worded(SESSION, f"{lane} failed at {commit[:12]} only because {a_device}'s system process "
                                       "crashed, a second time for that lane and commit, the same changes on the same "
                                       f"main: first {said(earlier[-1])}; "
                                       f"then {said(occurrence)}. A commit gates again only once after such a crash, "
                                       f"and no entry is sent back: read the crash reports for why the {kind}'s "
                                       "process crashes, such as the Mac's load or a change that crashes it, fix or "
                                       f"rule that out, then resume the queue; see {log}"))
            return NO_VERDICT_OUTCOME
        self.say(f"no verdict: {lane} failed{runner.ran_where} only because the {kind} {crash['device']}'s "
                 f"{crash['process']} crashed, which its crash report {crash.get('report')} corroborates; it gates "
                 f"again once the Mac settles, and a second such crash at {commit[:12]} holds the queue")
        busy = self.settle("the lanes run", macs=lambda: self.retry_macs(config, runner))
        if busy:
            return self.send_back_no_verdict(applied, log, f"{lane} failed only because {a_device}'s "
                                             f"{crash['process']} crashed, and {busy}", runner, failureKind="host")
        return NO_VERDICT_OUTCOME

    def voided_gate(self, config, applied, log, runner, cause, at_once):
        """What becomes of applied after a gate that failed though qk unittest's verdict was OK (Worker.weigh_passed),
        which sends back no entry: a hold at once, when running again would give the same, else no verdict, within
        queue.noVerdictRuns (vocaro/queuekeeper#290)."""
        if at_once:
            self.queue.mark(applied, QUEUED)
            self.reset_no_verdict()
            self.queue.hold(worded(SESSION, f"{cause}{runner.ran_where}. No entry is sent back: if tests were removed "
                                            "on purpose, add the trailer the line names to that entry's commit and "
                                            "land it again; otherwise find what stopped running, then resume the "
                                            f"queue; see {log}"))
            return NO_VERDICT_OUTCOME
        runner.void_cause = cause
        try: return self.no_verdict(config, applied, lane_results.UNMEASURED, log, runner)
        finally: runner.void_cause = None

    def older(self, config, applied, base, head, docs, ungated, result, log, round_name, found=None, runner=None):
        """What becomes of applied, the round's batch, or a bisect's older half, after its lanes exited result:
        NO_VERDICT_OUTCOME after no verdict, FAILED once bisected or sent back, QUEUED when it gates again, and
        LANDED once pushed. found is the Evidence of the look already taken at this failed gate, else rerun takes
        it. runner is the checkout's worker that gated it, this one's own unless it was a stacked gate (Stack)."""
        queue = self.queue
        runner = runner or self
        self.blamed = False
        # Only a refusal that blames no entry is remembered, for the next gate; any other outcome ends the row.
        before, self.refusals = self.refusals, {}
        if result == WITHDRAWN:
            if runner.ahead:
                self.say(f"{runner.stopped_for()}, which stopped the gate before it started: the batch gates again on "
                         "top of it")
            else: self.say(f"{', '.join(runner.withdrawn)} left the queue, which stopped the gate: gating what is left")
            queue.mark(applied, QUEUED)
            return QUEUED
        if self.slept_split(applied, result, log):
            self.reset_no_verdict()
            self.failed(applied, log)
            return FAILED
        if result in NO_VERDICT: return self.no_verdict(config, applied, result, log, runner)
        unstarted = runner.unstarted(result)
        if unstarted and runner.tooling and runner.batch_stops_start(base, head, log):
            # Queuekeeper starts without the batch and not with it: the batch's own commits stop it, which is a
            # failure of theirs and no fault of this Mac's, so they are bisected and sent back (#158).
            self.say(f"{runner.failed_lane} could not start{runner.ran_where}: {unstarted}; Queuekeeper starts on "
                     f"this Mac at {base[:12]}, without the batch, so the batch's commits stop it: a failure of theirs")
            unstarted = None
        if unstarted:
            # Its command never ran, so it says nothing of the commits, and running it again would not start it
            # either: no entry is sent back or bisected, and a session makes the lane start (vocaro/queuekeeper#108).
            queue.mark(applied, QUEUED)
            lane = runner.failed_lane
            self.say(f"{lane} could not start{runner.ran_where}: {unstarted}; no commit is blamed")
            queue.hold(worded(SESSION, f"{lane} could not start{runner.ran_where}: {unstarted}. Its command never ran, "
                                       "so this says nothing of the batch's commits and none is sent back: "
                                       f"{runner.start_fix()}; see {log}"))
            return NO_VERDICT_OUTCOME
        if result:
            held = runner.main_alters(base, round_name, config) if runner.altered_files else None
            if held:
                # main's own lane changes main's tree, which no entry brings, so none is sent back (#264).
                queue.mark(applied, QUEUED)
                if not self.alone: self.limit, self.suspects = None, 0
                queue.hold(worded(SESSION, held))
                return QUEUED
            # A failure that a rerun alone does not repeat lands, when the batch cannot reach the test (#231).
            if found is None:
                now, said, found = runner.weigh_gate(config, applied, base, head, result, log, round_name)
                if (now, said) != (result, log):
                    # Its failed tests passed alone, but a lane it had not reached did not pass: that lane is judged.
                    self.refusals = before
                    return self.older(config, applied, base, head, docs, ungated, now, said, round_name, found, runner)
            if found.outcome == failure_evidence.WITHDRAWN:
                queue.mark(applied, QUEUED)
                return QUEUED
            # A gate whose tests all passed gives no verdict, counted with the runs before it (#290).
            if found.outcome == failure_evidence.VOIDED:
                return self.voided_gate(config, applied, log, runner, found.cause, found.at_once)
        flakes = found.flakes if found else None
        self.reset_no_verdict()
        if result:
            if not flakes and found.outcome == failure_evidence.REGATE:
                queue.mark(applied, QUEUED)
                return QUEUED
            answer = None
            if not flakes and found.outcome == failure_evidence.CONFIRMED:
                # Its few runs of the failed tests alone may spare main's whole gate, and tell whether main passes them.
                answer = runner.blame(applied, found)
                held = None if answer[0] else runner.failed_on_main(applied, found)
                if held is not None:
                    self.main_settles(applied, held)
                    return QUEUED
            if not flakes and not self.limit and not (answer and (answer[0] or found.confirmed["passesOnMain"])):
                held = runner.main_toolkit_failure(applied, base, log, round_name)
                if held:
                    queue.mark(applied, QUEUED)
                    queue.hold(worded(SESSION, held))
                    return QUEUED
            if not flakes and len(applied) == 1 and self.partners_landed(config, applied[0], base, log, runner,
                                                                          self.early):
                return FAILED
            if not flakes:
                blamed, unblamed = answer or runner.blame(applied, found)
                if blamed:
                    self.send_back(applied, log, *blamed,
                                   runner.rejection_facts(blamed[0], log, config, base, blamed[1]), runner=runner)
                    if not self.alone: self.limit, self.suspects = None, 0
                    self.blamed = True
                    return FAILED
                if unblamed and unblamed["key"] in before:
                    return self.refused_again(applied, unblamed["line"], before[unblamed["key"]], log)
                if unblamed: self.refusals[unblamed["key"]] = "the gate before it"
                self.failed(applied, log, runner.rejection_facts(applied[0], log, config, base) if len(applied) == 1 else "",
                            runner=runner)
                return FAILED
        # An entry removed during the gate was part of what passed, so what is left has not been tested.
        current = [queue.read(entry["id"]) for entry in applied]
        if any(entry is None or entry["state"] not in WAITING for entry in current):
            self.say("an entry was removed during the run: gating what is left")
            queue.mark(applied, QUEUED)
            return QUEUED
        # A pull request whose label came off, or whose head moved, while it was gated is no longer approved as tested.
        lapsed = self.pull_requests_lapsed(queue, applied)
        if lapsed:
            queue.mark([entry for entry in applied if entry["id"] not in lapsed], QUEUED)
            return QUEUED
        if flakes and (runner.reused_gates or any(record.get("isolation") for record in runner.gate_executions.values())):
            # A recorded flake can change commit metadata. Rerun the whole gate before using this recovery path.
            for entry in applied: queue.record(entry, gateCandidates={})
            queue.mark(applied, QUEUED)
            return QUEUED
        if ungated: head = runner.mark_ungated(ungated, base)
        if flakes: head = runner.mark_flaky(flakes, base)
        runner.keep(applied, base, head, docs, ungated, flakes)
        outcome = runner.push(config, applied, base, docs, ungated, flakes)
        if outcome == LANDED:
            self.bisected(applied, base)
            self.passed(len(applied))
        elif outcome == QUEUED:
            queue.mark(applied, QUEUED)
        elif not self.alone:
            self.limit, self.suspects = None, 0
        return outcome

    def original_checks_failed(self, batch, config):
        """Require original PR check runs before gating and again at publication; record the exact evidence."""
        from . import hosted_validation
        required = configuration.original_checks(config)
        if not required: return False
        failed = False
        waiting = []
        for entry in batch:
            if not entry.get("pullRequest"):
                raise Hold(OWNER, "pullRequests.originalChecks requires every queued entry to be a pull request")
            # In particular, an ineligible PR must not hold the queue waiting for checks it can no longer pass.
            if self.pull_requests_lapsed(self.queue, [entry]):
                failed = True
                continue
            result = hosted_validation.validate(self.queue.root, entry["tip"], required)
            evidence = result.record()
            self.queue.record(entry, originalChecks=evidence)
            details = ", ".join(f"{check.required.name} (app {check.required.app_id}): {check.reason}"
                                for check in result.checks if check.verdict != "passed")
            if result.verdict == "failed":
                self.queue.settle(entry, FAILED, why=f"original pull request checks failed: {details}",
                                  originalChecks=evidence)
                failed = True
            elif result.verdict == "waiting":
                waiting.append(f"{entry['id']} at {entry['tip'][:12]}: {details}")
        if failed: return True
        if waiting:
            raise Hold(CLEARS, "waiting for required original pull request checks: " + "; ".join(waiting))
        return False

    def pull_requests_lapsed(self, queue, batch):
        """The IDs of batch's pull request entries that may not be pushed, each taken out (REMOVED) with why: closed,
        pushed again or unlabeled since it was queued (pull_requests.recheck, vocaro/queuekeeper#376). The rest are
        gated again without them. Holds, pushing nothing, while gh cannot say: what lands must still be approved."""
        lapsed = set()
        for entry in batch:
            if not entry.get("pullRequest"): continue
            from .pull_requests import recheck
            approved, why = recheck(queue.root, entry["pullRequest"], entry["tip"])
            if approved is None:
                raise Hold(CLEARS, f"{why}; nothing is pushed until it can, since only a labeled pull request lands")
            if approved: continue
            self.say(f"{entry['id']}: {why}: taken out, and the rest gated again without it")
            queue.settle(entry, REMOVED, removedWhy=why)
            lapsed.add(entry["id"])
        return lapsed

    def count_locked(self, runner, config, lane, log):
        """Count toward LOCKED_SCREEN_RUNS the run of lane that log holds, which ended behind a locked screen, when
        the screen read unlocked at its start, as the owner decided on 2026-11-09: one that
        began behind the lock says nothing of a screen that locks during runs. Returns what the worker's log says."""
        if not runner.began_unlocked(lane, log, config):
            return "; it did not read unlocked at its start, so LOCKED_SCREEN_RUNS does not count it either"
        self.locked_screens += 1
        return (f"; {self.locked_screens} such run{'' if self.locked_screens == 1 else 's'} in a row, and "
                f"{LOCKED_SCREEN_RUNS} send the batch back")

    def refused_again(self, applied, line, other, log):
        """Hold the queue for a session, applied queued again, when qk unittest refused this gate before running
        anything as it refused other, the gate before it or a bisect's half beside it, and no one entry brings the
        refusal: a bisect would only send back, one by one, entries the refusal does not name, while the cause, on
        origin/main or in how entries combine, stays (owner's decision of 2026-11-08, historical issue 290). The
        hold's reason, which `qk queue status` and the worker log show, carries `qk queue doctor`'s diagnosis."""
        self.queue.mark(applied, QUEUED)
        if not self.alone: self.limit, self.suspects = None, 0
        try:
            findings = diagnose(self.queue.main_checkout)[0]
            diagnosis = "; ".join(f"{finding['signal']}: {finding['diagnosis']}; next: {finding['remedy']}"
                                  for finding in findings) or "healthy"
        except Exception as error:  # the diagnosis explains the hold, and never stops it
            diagnosis = f"it could not run: {error}"
        self.queue.hold(worded(SESSION, f"qk unittest refused this gate and {other} before running anything, the "
                                        f"same way, and no one entry of the batch brings the refusal, so a bisect "
                                        f"would only send back entries it does not name: {line}; see {log}; qk queue "
                                        f"doctor: {diagnosis}"))
        return QUEUED

    def adopted(self):
        """This round's batch is the Stack gated on the tip of the batch that landed before it: it gates on, with
        the entries that arrived meanwhile stacked on its tip in turn, and its result settles it as any round's
        does. One whose base is no longer origin/main, or whose lanes main's configuration no longer names, is
        thrown away, its entries queued again."""
        stacked, self.stacked = self.stacked, None
        base = text(self.queue.main_checkout, "rev-parse", MAIN)
        try:
            config = config_at(self.queue.main_checkout, base)
            lanes = lanes_of(config, stacked.paths)
        except ValueError as error:
            stacked.drop(f"main's configuration at {base[:12]} cannot be read: {error}")
            return True
        if base != stacked.base:
            # An ordinary stack can carry docs entries over. One started during isolation needs the same base.
            if stacked.isolating or not self.docs_between(config, stacked.entries, stacked.base, base):
                stacked.drop(f"origin/main is {base[:12]}, not the tip {stacked.base[:12]} it was gated on")
                return True
        if lanes != stacked.lanes:
            stacked.drop(f"main at {base[:12]} names the lanes {', '.join(lanes)}, not those it ran")
            return True
        if stacked.members is not None and group_members(config, lanes, stacked.paths) != stacked.members:
            stacked.drop(f"main at {base[:12]} selects different members of a gate lane group")
            return True
        # What the gate ran on, which the push carries over the documents main has gained since (Worker.carry).
        base = stacked.base
        applied = [self.queue.read(entry["id"]) or entry for entry in stacked.entries]
        self.alone = self.ungating = False
        started = ("while the prior batch was being isolated" if stacked.isolating else
                   "on top of the batch that just landed")
        self.say(f"testing {len(applied)} entr{'y' if len(applied) == 1 else 'ies'} at {stacked.tip[:12]} on "
                 f"{base[:12]}, whose gate began {started}")
        self.begun(stacked.name, stacked.tip, base, applied, adopted=True)
        # A worker that put off its move (lagging) stacks nothing, so that the next round moves with nothing to drop.
        result, log = self.watched(stacked.runner, config, lanes, base, stacked.tip, applied, stacked.wait,
                                   stacks=self.lagging is None)
        self.prune()
        if stacked.not_admitted():
            # The speculative offer never started. Gate the entries normally without charging a no-verdict run.
            stacked.drop(stacked.void())
            self.after_stack(QUEUED, stacked.runner)
            return True
        outcome = self.older(config, applied, base, stacked.tip, None, None, result, log, stacked.name,
                             runner=stacked.runner)
        self.after_stack(outcome, stacked.runner, config)
        return True

    def watched(self, runner, config, lanes, base, head, applied, gate, stacks=True, isolating=False,
                docs=True, parallel=(), companion=None):
        """gate(), the lanes of applied at head in runner's checkout, while a thread looks every STACK_POLL for
        entries that arrive behind them: docs-only entries it lands beside the gate (docs_beside), and, unless stacks
        is false, the others it gates stacked on head in the other checkout, on another Mac (stack). During a
        bisect or joint-failure probe the stack runs on base and is stopped before it can compete with a rerun or
        the next probe. A finished isolation stack stays pending across probes. When there is a companion, a
        stack starts only while both active gates have confirmed their placements."""
        if not isolating:
            self.pending = None
            self.stack_retry_after = 0
        stop, said = threading.Event(), set()
        def stacker():
            nonlocal docs, stacks
            while (docs or stacks) and not stop.wait(min(STACK_POLL, REMOVAL_POLL) if parallel else STACK_POLL):
                # Docs entries first, as they land on main and a stacked gate keeps its result over them (after_stack).
                if docs:
                    try: self.docs_beside(config, applied)
                    except Exception as error:  # a landing beside the gate is a saving, never the round's verdict
                        self.say(f"no docs entry lands beside the gate of {head[:12]}: {error}")
                        docs = False
                if stacks:
                    try: self.stack(runner, config, lanes, base if isolating else head, applied, stop, said,
                                    isolating=isolating, parallel=parallel, companion=companion)
                    except Exception as error:  # a stacked gate is a saving, never the round's verdict
                        self.say(f"no gate stacked on {head[:12]}: {error}")
                        stacks = False
        thread = threading.Thread(target=stacker, name="stacker", daemon=True)
        thread.start()
        try: return gate()
        finally:
            stop.set()
            thread.join()
            if isolating and self.pending is not None and not self.pending.done():
                self.drop_stacked("the bisect's gate ended and its next checks take precedence")

    def stack(self, runner, config, lanes, head, applied, stop, said, *, isolating=False, parallel=(),
              companion=None):
        """Start self.pending, the waiting entries not in applied, the batch at head, gated stacked on head, when
        there are any and none is pending: away from the Macs running the active gates' final lanes (admitted_mac,
        apart, apart_from_pair), in a separate checkout. One that gave no verdict or stopped when an entry left the
        queue is thrown away. An admission decline delays the next attempt. An entry qk land put first or lands
        without the gate goes first on main. A batch with a withdrawn entry does not start a stack, as its own gate
        stops (Worker.gate, #247)."""
        if self.pending is not None:
            if not self.pending.done(): return
            why = self.pending.void()
            if why is None: return
            if self.pending.not_admitted(): self.stack_retry_after = time.monotonic() + STACK_ADMISSION_BACKOFF
            self.pending.drop(why)
            self.pending = None
        if time.monotonic() < self.stack_retry_after: return
        ids = {entry["id"] for entry in applied}
        waiting = self.queue.waiting()
        if not ids <= {entry["id"] for entry in waiting}: return
        if isolating: ids.update(entry["id"] for entry in waiting[:self.suspects])
        fresh = [entry for entry in waiting if entry["id"] not in ids]
        if not fresh or any(any(entry.get(option) for option in OPTIONS) or entry.get("screenAhead")
                            or entry["state"] != QUEUED for entry in fresh):
            return
        if parallel:
            fresh = fresh[:len(parallel)]
            if tuple(entry["id"] for entry in fresh) != parallel: return
        # A docs-only entry lands beside the gate or in a round of its own, never on a stacked code gate (#394).
        fresh = without_docs(fresh, config, self.own_paths)
        if not fresh: return
        if companion is None:
            mac = self.admitted_mac(runner, lanes[-1])
            if mac is None: return
            other_mac = None
        else:
            first = self.admitted_record(runner, lanes[-1])
            second = self.admitted_record(companion, lanes[-1])
            if not first or not first.get("mac") or not second or not second.get("mac"): return
            mac, other_mac = first["mac"], second["mac"]
        here_occupied = HERE_MAC in (mac, other_mac)
        # The stacked entries' own lanes: main's docs lanes too when they change documents and code (#122).
        paths = set().union(*(self.own_paths(entry) for entry in fresh))
        lanes = lanes_of(config, paths)
        hosts = farm.destinations()
        # A foreground lane goes to a Mac marked for it, outside this placement, once the farm has Macs to choose among.
        settings = config.get("lanes", {})
        if (isolating or len(hosts) > 1) and any(settings.get(lane, {}).get("foreground") for lane in lanes): return
        checks = quick_lanes(config, code=True)
        # Quick checks run here.
        if isolating and here_occupied and checks.intersection(lanes): return
        # Isolation and a disjoint split only use capacity free now.
        if companion is None:
            placed = apart(mac, hosts, waits=not (isolating or parallel))
        elif here_occupied:
            placed = apart_from_pair(first, second, hosts)
        else:
            occupied = (first.get("destination"), second.get("destination"))
            if occupied[0] == occupied[1] or any(host not in hosts for host in occupied): return
            hosts = tuple(host for host in hosts if host not in occupied)
            placed = (("--if-free", remote.GATE_OFFER_HOSTS, json.dumps(hosts)), None,
                      "on a Mac that can start them now, away from both halves")
        if placed is None: return
        where, excluded, said_where = placed
        # A lane that runs only on this Mac cannot leave it, and the batch gates here.
        why = offerable(config, lanes) if here_occupied else None
        if why:
            if why not in said: self.say(f"the entries behind the batch wait for it, since {why}")
            said.add(why)
            return
        # No Mac that could take it has room: an attempt would only wait to be declined (STACK_ROOMLESS).
        busy = self.stack_room(hosts, excluded, where, config.get("lanes", {}), lanes[-1], config=config,
                               vm_placement=isolation.effective_vm_policy(config, getattr(self, "protected", {}))["placement"])
        if busy:
            if STACK_ROOMLESS not in said: self.say(f"the entries behind the batch wait, since {busy}")
            said.add(STACK_ROOMLESS)
            self.stack_retry_after = time.monotonic() + STACK_ADMISSION_BACKOFF
            return
        said.discard(STACK_ROOMLESS)
        checkout = self.queue.checkout if runner.checkout != self.queue.checkout else None
        if isolating: checkout = self.queue.home / f"{self.queue.main_checkout.name}{ISOLATION_STACK_SUFFIX}"
        other = Beside(self, checkout, "stacked", settles=False)
        if excluded is not None: other.environment = {**other.environment, remote.QUEUE_GATE_EXCLUDE: excluded}
        other.checks = checks
        stacked = Stack(self, other, fresh, head, lanes, where, below=() if isolating else applied, paths=paths,
                        said_where=said_where, isolating=isolating, parallel_config=config if parallel else None,
                        config=config)
        if not stop.is_set():
            if stacked.begin(): self.pending = stacked
            # Entries that apply but select other lanes there do so at every look.
            elif parallel or stacked.tip: self.stack_retry_after = time.monotonic() + STACK_ADMISSION_BACKOFF

    def stack_room(self, hosts, excluded, where, lanes, lane, *, vm_placement="either", config=None):
        """None when a Mac a stacked gate may go to (apart: hosts but excluded, and this Mac unless where keeps it
        off) has spare capacity for lane, the stack's final lane among lanes, a configuration's lanes, by the test
        placement reads before it offers a lane (remote.spare, as remote.retry_macs reads it): a slot free, its CPU
        under its heavy busy limit while admitted work runs there, settled since its last admission, and normal memory
        pressure; else why none has. A Mac that cannot be read has none. A single reading of the CPU alone let stacks
        through to a Mac already running other work, which admission then declined (exit 75). With config, a Mac whose
        last toolchain check or exclusions keep the lane off it has none either."""
        if lane not in lanes: return None
        required = getattr(self, "required_isolation", {}).get(lane)
        if isinstance(required, isolation.Requirement):
            lanes = {**lanes, lane: {**lanes[lane], 'isolation': required._asdict()}}
        settings = lanes[lane]
        if "isolation" in settings:
            placement = remote.isolated_placement(
                lanes, lane, hosts=[] if "--here" in where else [host for host in hosts if host != excluded],
                here="--offload-only" not in where and "--offload-wait" not in where, vm_placement=vm_placement)
            return None if placement.ready else placement.words()
        needs = bool(settings.get("wholeHost")), settings.get("resource") == "exclusive", unlocked_screen(lanes, lane)
        fits = remote.lane_needs(lanes, lane)
        said = []
        eligible = remote.Eligibility(self.queue.root, config, lane=lane) if config else None
        off = "--offload-only" in where or "--offload-wait" in where
        for host in [host for host in hosts if host != excluded] + ([] if off else [None]):
            if host is None:
                reading = offload_host.capacity()
                reason = (f"this Mac's capacity cannot be read: {reading['error']}" if reading.get("error")
                          else remote.spare(reading, HERE_MAC, *needs, **fits))
            else:
                try:
                    reading = remote.capacity_there(host)
                    reason = remote.spare(reading, remote.called(host), *needs, **fits)
                except remote.Unavailable as error: reason = f"{remote.called(host)}'s capacity cannot be read: {error}"
            if reason is None and eligible is not None: reason = eligible.known(host, reading)
            if reason is None: return None
            said.append(str(reason))
        return f"no Mac that may take them has spare capacity now ({'; '.join(said) or NO_ROOM})"

    def admitted_mac(self, runner, final_lane):
        """The Mac that admitted the primary's final lane. Earlier lanes can use a different Mac."""
        record = self.admitted_record(runner, final_lane)
        return record.get("mac") if record else None

    def admitted_record(self, runner, final_lane):
        """The live, confirmed admission of the current final lane, for speculative gate placement."""
        current = runner.lane_now
        if current is None or current[0] != final_lane: return None
        lane, began, _ = current
        record = lane_wait.current(lane_wait.path_of(runner.checkout, lane), began)
        if not record or record.get("admitted") is not True or not lane_wait.alive(record.get("pid")): return None
        return record

    def after_stack(self, outcome, runner, config=None):
        """Keep the pending Stack for the next round when the batch below it landed at exactly the tip it was
        stacked on, or at one that differs from it only by documents the stack's result carries over (docs_between),
        which docs entries landed beside the gate added (docs_beside), and the queue goes on; else throw it away."""
        pending, self.pending = self.pending, None
        if pending is None: return
        if pending.done() and pending.void():
            pending.drop(pending.void())
        elif outcome == LANDED and runner.head() == pending.base and not self.queue.held():
            self.say(f"the gate stacked on {pending.base[:12]} goes on as the next round, as that is origin/main now")
            self.stacked = pending
        elif outcome == LANDED and config is not None and not self.queue.held() \
                and self.docs_between(config, pending.entries, pending.base, runner.head()):
            self.say(f"the gate stacked on {pending.base[:12]} goes on as the next round, as origin/main is that tip "
                     "with documents its result carries over")
            self.stacked = pending
        else:
            pending.drop("the batch below it did not land at the tip it was stacked on")

    def after_isolation_stack(self):
        """Keep a finished stack only on unchanged main once every older suspect has settled."""
        pending, self.pending = self.pending, None
        if pending is None: return
        waiting = self.queue.waiting()
        ids = [entry["id"] for entry in pending.entries]
        first = [entry["id"] for entry in waiting[:len(ids)]]
        if why := pending.void() or pending.stale(waiting):
            pending.drop(why)
        elif self.limit or self.queue.held() or first != ids:
            pending.drop("older entries still have to settle")
        elif text(self.queue.main_checkout, "rev-parse", MAIN) != pending.base:
            pending.drop("origin/main moved during the bisect")
        else:
            self.say(f"the gate stacked on {pending.base[:12]} goes on as the next round, as the bisect left main there")
            self.stacked = pending

    def drop_stacked(self, why):
        """Throw away every stacked gate, its entries queued again: before the worker moves or stops."""
        for name in ("pending", "stacked"):
            stacked = getattr(self, name, None)
            setattr(self, name, None)
            if stacked is not None: stacked.drop(why)

    def beside(self, waiting, batch, base, config, docs, ungated, changed=()):
        """The Beside that gates a bisect's newer half while batch, its older half, gates on another Mac than it
        (Beside.both), or None to gate batch alone, as before: no bisect is going on, batch is an entry an option put on its own, a docs-only or ungated
        round, a newer entry an option of qk land marked, a lane that runs only here (offerable), or a newer entry
        that does not apply to origin/main without the older half, which waits for it. Its
        lanes, which both halves run, are lanes_of the paths of both, changed the older half's, so that a docs path in
        either runs the docs lanes in each (docs_also, vocaro/queuekeeper#122)."""
        if self.alone or docs or ungated or not self.limit or self.suspects <= len(batch): return None
        rest = waiting[len(batch):self.suspects]
        if not rest or any(any(entry.get(option) for option in OPTIONS) or entry["state"] == PASSED for entry in rest):
            return None
        lanes = lanes_of(config, set(changed).union(*(self.own_paths(entry) for entry in rest)))
        why = offerable(config, lanes)
        if why:
            self.say(f"the newer {len(rest)} of the bisect wait for the older half, since {why}")
            return None
        other = Beside(self)
        other.prepare()
        newer = other.integrate(rest, base)
        if other.unreachable:
            self.say(f"the newer {len(rest)} of the bisect wait for the older half, since "
                     f"{', '.join(entry['id'] for entry in other.unreachable)} does not apply to origin/main without it")
            return None
        if not newer: return None
        # What the newer half changes on main may be more than its commits name, as a merge commit's own edits are.
        lanes = lanes_of(config, set(changed).union(other.changed(base, other.head()),
                                                    *(self.own_paths(entry) for entry in rest)))
        why = offerable(config, lanes)
        if why:
            other.forget(newer)
            self.say(f"the newer {len(rest)} of the bisect wait for the older half, since {why}")
            return None
        other.newer, other.tip, other.lanes = newer, other.head(), lanes
        self.queue.mark(newer, TESTING)
        self.say(f"testing the newer {len(newer)} entr{'y' if len(newer) == 1 else 'ies'} of the bisect at "
                 f"{other.tip[:12]} on {base[:12]} beside them, waiting for a Mac other than theirs")
        return other

    def after_beside(self, beside, applied, outcome):
        """The bisect's next step once both halves are weighed, outcome the older half's (Worker.older) and
        beside.outcome the newer's (Beside.weigh): the newer half alone, halved, when only it fails; the older half,
        halved, when the newer landed beside it and the older gave no verdict; no bisect once the half that failed
        has been sent back, alone or by blame, or both passed (when both passed outright, Worker.together settled
        the bisect instead). Otherwise, as the older half's outcome left it."""
        older, newer = len(applied), len(beside.newer)
        if beside.outcome == FAILED and outcome != FAILED:
            # The one newer entry was sent back, which explains the failure: the older half goes on unsuspected.
            self.limit, self.suspects = None, 0
        elif beside.outcome == BISECT and (outcome == LANDED or (outcome == FAILED and (older == 1 or self.blamed))):
            self.suspects, self.limit = newer, max(1, newer // 2)
        elif beside.outcome == LANDED and outcome in (NO_VERDICT_OUTCOME, QUEUED):
            self.suspects, self.limit = older, max(1, older // 2)
        elif beside.outcome == PASSED and outcome == LANDED:
            self.limit, self.suspects = None, 0

    def together(self, config, base, older, beside, lanes, round_name, flakes=()):
        """Whether the search for the fewest entries that fail together settled the bisect whose two halves, older
        here and beside.newer, both passed, outright or by flakes (older's flakes, beside.flakes), though all of them
        failed together (TOGETHER): False, to go on as before, when an entry left the queue meanwhile. The search gates
        the whole again, since main may have moved since its failure; when it passes now, every entry gates again.
        Otherwise it drops entries greedily while the rest still fail (fewest), and gates each one left alone, two at
        a time on two Macs where it can (Joint, vocaro/queuekeeper#262): one that fails alone comes back alone, as a
        bisect sends one back; else each comes back naming the others, by ID and commit, and the rest gate again. A
        failed probe counts only once a rerun of its failed tests repeats the failure (Probe.confirm,
        vocaro/queuekeeper#260). A probe with no verdict, or stopped, ends the search as such a gate ends any round
        (Worker.older), and the bisect starts again from its halves."""
        entries = [*older, *beside.newer]
        current = [self.queue.read(entry["id"]) for entry in entries]
        if any(entry is None or entry["state"] not in WAITING for entry in current): return False
        search = Joint(self, config, base, lanes, entries, stack_on=base)
        search.known[search.key(older)] = (False, None, {}, None)
        search.known[search.key(beside.newer)] = (False, beside.result[1], {}, None)
        newer = beside.found.flakes if beside.found else None
        known_flakes = sorted({flake["test"] for flake in [*flakes, *(newer or [])]})
        flaky = (f" The bisect's halves passed only once {', '.join(known_flakes)} passed alone on rerun, flakes this "
                 "failure is not." if known_flakes else "")
        self.say(f"each half passed, though the {len(entries)} failed together"
                 + (f" (once {', '.join(known_flakes)} passed alone on rerun)" if known_flakes else "")
                 + ": gating subsets of them for the fewest that fail together")
        try:
            if not search.fails(entries):
                self.say(f"the {len(entries)} pass together on {base[:12]}, or fail only by tests that pass alone: "
                         "gating them again")
                self.release_both(beside, f"found that the {len(entries)} pass together now, so each gated again")
                self.queue.mark(entries, QUEUED)
                self.limit, self.suspects = None, 0
                search.account()
                return True
            fewest_ = fewest(entries, search.fails)
            # Each one left alone, two at a time where two Macs can take them (vocaro/queuekeeper#262).
            if len(fewest_) > 1: search.learn([[entry] for entry in fewest_])
            alone = [entry for entry in fewest_ if len(fewest_) == 1 or search.fails([entry])]
        except Unsettled as unsettled:
            search.account()
            self.release_both(beside, "it ended without a verdict, so the bisect started again from its halves")
            self.queue.mark(entries, QUEUED)
            self.say(f"the search for the entries that fail together ended without a verdict on "
                     f"{', '.join(entry['id'] for entry in unsettled.entries)}: the bisect starts again from its halves")
            self.older(config, unsettled.entries, base, unsettled.head, None, None, unsettled.result, unsettled.log,
                       round_name, Evidence(), runner=unsettled.runner)
            self.suspects, self.limit = len(entries), len(older)
            return True
        sent = alone or fewest_
        rest = [entry for entry in entries if entry not in sent]
        self.release_both(beside, f"sent back {', '.join(entry['id'] for entry in sent)}"
                          + (f", and the other {len(rest)} gated again" if rest else ""))
        for entry in alone:
            log, runner = search.failure([entry])
            why = (f"the queue's lanes fail on this commit on top of origin/main: fix it and add it again."
                   + runner.rejection_facts(entry, log, config, base))
            self.say(f"{entry['id']}: {why}")
            self.settle_failure(entry, log, why, runner)
        if not alone:
            log, runner = search.failure(fewest_)
            for entry in fewest_:
                partners = [other for other in fewest_ if other["id"] != entry["id"]]
                why = together_words(partners) + flaky + runner.rejection_facts(entry, log, config, base)
                self.say(f"{entry['id']}: {why}")
                self.settle_failure(entry, log, why, runner, conflictWith=[
                    {"id": other["id"], "sha": other["tip"], "state": FAILED} for other in partners])
        self.queue.mark(rest, QUEUED)
        self.say(f"{len(sent)} of the {len(entries)} sent back after {search.said()}"
                 + (f"; the other {len(rest)} gate again" if rest else ""))
        search.account()
        self.limit, self.suspects = None, 0
        return True

    def release_both(self, beside, words):
        """Record the flakes both halves withheld (release) with words, what the search did instead of landing them,
        while their entries still wait, before the search settles any (vocaro/queuekeeper#302)."""
        for half in (self, beside): half.release(words)

    def bisected(self, entries, base):
        """Remember entries, which landed on base while a bisect goes on, and base, the main before the first of them,
        for a lone entry that fails later in the bisect (partners_landed, vocaro/queuekeeper#263)."""
        if not self.limit or self.alone: return
        if self.bisect_landed is None: self.bisect_landed = {"base": base, "entries": []}
        self.bisect_landed["entries"] += [dict(entry) for entry in entries]

    def landed_under(self, config, entry, base):
        """(the entries this bisect landed that base, the main entry gates on, holds; the main before the first of
        them; a Joint to search them with entry on that main), or None when there are none, or no lanes can be chosen
        for them (partners_landed). A newer half that landed beside entry's gate is not under it."""
        landed = self.bisect_landed
        if not landed or self.alone or not landed["entries"] or base is None: return None
        partners = [other for other in landed["entries"] if other["id"] != entry["id"] and landing_proofs.contained(
            lambda *words: git(self.checkout, *words), base, other["tip"])]
        if not partners: return None
        members = sorted([*partners, entry], key=lambda other: (other.get("submitted") or 0, other["id"]))
        try: lanes = lanes_of(config, set().union(*(self.own_paths(other) for other in members)))
        except ValueError as error:
            self.say(f"the lanes for {entry['id']} and the entries landed before it cannot be chosen: {error}")
            return None
        return partners, landed["base"], Joint(self, config, landed["base"], lanes, members, watched=[entry["id"]],
                                               stack_on=base)

    def beforehand(self, config, applied, base, lanes):
        """A Beforehand gating applied, a bisect's lone entry, on the main before the bisect's landings, beside the
        entry's own gate on another Mac (vocaro/queuekeeper#263), or None: not a lone entry of a bisect that landed
        something under it, or a lane that runs only on this Mac, where the probe gates after, if the entry fails."""
        if len(applied) != 1 or not self.limit or self.alone or offerable(config, lanes): return None
        found = self.landed_under(config, applied[0], base)
        if found is None: return None
        ahead = Beforehand(self, applied[0], *found)
        return ahead if ahead.start(lanes[-1]) else None

    def partners_landed(self, config, entry, base, log, runner, ahead=None):
        """Whether entry, which a bisect gated alone, and which fails on top of origin/main, came back naming the
        entries this bisect landed before it that it fails with, as it passes on the main before they landed
        (vocaro/queuekeeper#263). When a bisect gates one half at a time, a passing older half lands at once, and a
        newer entry that breaks only with it then fails alone on a main that holds it. The worker gates entry on the
        main before the bisect's first landing, beside its own gate on another Mac where ahead did (beforehand), else
        now; when it passes there, it searches the landed entries for the fewest it fails with (fewest), and entry
        comes back naming them, each by ID and commit, landed (conflictWith). False to send it back alone, as before:
        nothing landed under it in this bisect, it fails there too, or a probe gave no verdict. Costs a gate, beside
        the entry's own where another Mac can take it, and one or more for each landed entry beyond the first."""
        found = ahead.found if ahead else self.landed_under(config, entry, base)
        if found is None: return False
        partners, before, search = found
        search.began = time.monotonic()
        ids = ", ".join(other["id"] for other in partners)
        beside = bool(ahead and ahead.raw)
        self.say(f"{entry['id']} fails alone on origin/main, which holds {ids}, landed by this bisect: "
                 + (f"it gated on {before[:12]}, the main before them, beside its own gate" if beside else
                    f"gating it on {before[:12]}, the main before them")
                 + ", for whether it fails with them")
        try:
            if beside:
                search.probes += 1
                search.paired += 1
                search.judge(ahead.runner, [entry], ahead.head, *ahead.raw, ahead.name)
            search.learn([[entry]])
            if search.known[search.key([entry])][0] is not False:
                self.say(f"{entry['id']} fails on {before[:12]} too, or gives no proof there: it comes back alone")
                search.account()
                return False
            search.known[search.key([*partners, entry])] = (True, log, {}, runner)
            fewest_ = fewest(partners, lambda subset: search.fails([*subset, entry]))
        except Unsettled as unsettled:
            self.say(f"the search for the landed entries {entry['id']} fails with ended without a verdict on "
                     f"{', '.join(other['id'] for other in unsettled.entries)} (exit {unsettled.result}): it comes back "
                     "alone")
            search.account()
            return False
        why = landed_words(fewest_, before) + runner.rejection_facts(entry, log, config)
        self.say(f"{entry['id']}: {why}")
        self.settle_failure(entry, log, why, runner, conflictWith=[
            {"id": other["id"], "sha": other["tip"], "state": LANDED} for other in fewest_])
        self.say(f"{entry['id']} sent back naming {len(fewest_)} landed entr{'y' if len(fewest_) == 1 else 'ies'} "
                 f"after {search.said()}")
        search.account()
        self.limit, self.suspects = None, 0
        return True

    def first_ungated(self):
        """The entry qk land --front --no-gate put first that goes ahead of this gate now, or None: one while the
        gate's lane waits to start, by its wait record (lane_wait), for admission, a screen or a Mac, so that a landing
        that needs only the preflight lanes and a push does not wait behind a gate that has not begun
        (vocaro/queuekeeper#26). The entry may be one this gate tests, given both options again since its round began
        (promote): the gate stops all the same, and the entry lands alone on the round after. An entry another gate
        tests is that gate's to stop. A lane that runs, or whose record says nothing yet, runs on, and the entry lands
        after it. An ungated round goes on as it is."""
        if not self.lane_now or self.ungating: return None
        gating = set(self.gating)
        first = next((entry for entry in self.queue.waiting() if entry.get("front") and entry.get("noGate")
                      and (entry["id"] in gating or entry["state"] == QUEUED)), None)
        if first is None and self.overtake_config is None: return None
        lane, began = self.lane_now[0], self.lane_now[1]
        record = lane_wait.current(lane_wait.path_of(self.checkout, lane), began)
        if not record or not record.get("kind"): return None
        if first is None:
            if record.get("kind") != lane_wait.SCREEN: return None
            first = self.screenless_ahead(gating)
            if first is None: return None
        self.ahead_wait = (lane, lane_wait.words(record))
        return first["id"]

    def screenless_ahead(self, gating):
        """The entry behind this gate, whose lane waits for an unlocked screen, that goes ahead of it now (screenless_first,
        vocaro/queuekeeper#383), already marked to go first, or None. A batch whose lane waits for a screen no Mac
        reads unlocked holds back nothing that needs no screen: the gate stops, queues its entries again, and the
        round after takes that entry alone, the batch gating again once it has landed."""
        waiting = self.queue.waiting()
        if not gating <= {entry["id"] for entry in waiting}: return None
        try:
            held = set().union(*(self.own_paths(entry) for entry in waiting if entry["id"] in gating))
            entry = screenless_first([entry for entry in waiting if entry["id"] not in gating],
                                     self.overtake_config, self.own_paths, blocked=held, gating=gating)
        except Exception: return None  # noqa: BLE001  # a saving, never the round's verdict
        if entry is not None: self.queue.record(entry, screenAhead=sorted(gating))
        return entry

    def stopped_for(self):
        """Why first_ungated stopped this gate, in words."""
        lane, waited = getattr(self, "ahead_wait", None) or ("its lane", None)
        entry = self.queue.read(self.ahead) or {}
        if entry.get("screenAhead"):
            return (f"{self.ahead} goes first, as its lanes need no unlocked screen, while {lane} waited for "
                    f"{waited or 'its start'}")
        return (f"{self.ahead} lands first without the gate, as qk land --front --no-gate asked, while {lane} waited "
                f"for {waited or 'its start'}")

    def ungated(self, applied, config):
        """What an ungated landing of applied records, the reason --why gave and the lanes it runs, when it is one
        entry qk land --no-gate put on its own; else None."""
        if not (self.alone and applied[0].get("noGate")): return None
        ungated = {"why": applied[0].get("aheadWhy") or "no reason was recorded", "lanes": ungated_lanes(config)}
        self.say(f"{applied[0]['id']} lands without the gate, as qk land --no-gate asked, because {ungated['why']}: "
                 f"running only {', '.join(ungated['lanes']) or 'no lane'}; the next gate on main covers it")
        return ungated

    def mark_ungated(self, ungated, base):
        """Add the UNGATED trailer to HEAD, an ungated landing's tip, and return the new HEAD; a HEAD at base, whose
        commits main already has, stays. The commit keeps its author, message and patch, by which Closeout finds its
        branch landed."""
        if self.head() == base: return base
        words = (f"qk land --no-gate ran {', '.join(ungated['lanes']) or 'no lane'} and the pre-push checks, not the "
                 f"gate, because {ungated['why']}; the next gate on main covers it")
        git(self.checkout, "commit", "--amend", "--no-verify", "--no-edit", "--allow-empty", "--trailer",
            f"{UNGATED}: {words}", hooks=False, check=True)
        return self.head()

    def no_verdict_cause(self, result, log):
        """Why the gate that exited result gave no verdict, for a hold's reason: the lane's limit it reached, the
        tests its log reports unmeasured, else the error its receipt records (#288), else the last line in which its log
        gives the project's own reason (lane_results.unmeasured_reasons, vocaro/queuekeeper#30), the reason a lane that
        was not run gave, such as a locked screen, else no admission, or a shared host's configuration."""
        if getattr(self, "void_cause", None): return self.void_cause
        if self.timed_out: return f"unmeasured: {self.timed_out}"
        if result == lane_results.UNMEASURED:
            dispatch = getattr(self, "failed_dispatch", None)
            if dispatch and dispatch[0] == log and (stop := dispatch[1].get("interruption")):
                return f"unmeasured: {lane_report.interruption_reason(stop)}"
            try: said = log.read_text(errors="replace") if log else ""
            except OSError: said = ""
            found = lane_results.unmeasured_tests(said)
            if not found:
                error = self.receipt_error()
                if error: return f"unmeasured: {shortened(error)}"
                reasons = lane_results.unmeasured_reasons(said)
                if not reasons: return "unmeasured, with no test its log names"
                more = f" ({len(reasons)} such lines, the last)" if len(reasons) > 1 else ""
                return f"unmeasured, and its log says{more}: {shortened(reasons[-1])}"
            first = shortened(found[0])
            # The run's last reading of its screen, which queuekeeper writes for a lane whose result depends on it.
            screens = SCREEN_LINE.findall(said)
            return (f"unmeasured: {len(found)} test{'' if len(found) == 1 else 's'}, the first {first}"
                    + (f"; the last reading {screens[-1].strip()}" if screens else ""))
        if result == resources.BUSY:
            # The lane's own reason, such as a locked screen, when it gave one: a group gives none of its own when a
            # member was not run (vocaro/queuekeeper#200).
            try: said = log.read_text(errors="replace") if log else ""
            except OSError: said = ""
            refused = NOT_RUN_LINE.findall(said)
            return f"not run: {shortened(refused[-1].strip())}" if refused else "no admission: the host stayed at capacity"
        # A Mac whose provision lane failed before the lane says which Mac and where that lane's log is, this Mac
        # as much as the second (vocaro/queuekeeper#19).
        try: said = log.read_text(errors="replace") if log else ""
        except OSError: said = ""
        unprovisioned = [line for line in said.splitlines() if remote.UNPROVISIONED in line]
        if unprovisioned and result == remote.MISCONFIGURED:
            return unprovisioned[-1].partition(" not run: ")[2] or unprovisioned[-1]
        return "a shared host's configuration stopped it"

    def shared_timing(self, result, config):
        """What a send-back after runs that gave no verdict adds when the last ended unmeasured (exit 3) in a lane that
        takes one slot of heavy-work admission and does not hold its Mac: admission looks only at the moment a run
        starts, so heavy work admitted or started beside it afterwards can void a timing in it, as example-project's gate's was
        on 2026-11-12 (vocaro/queuekeeper#28). The way to keep it off a timed part is exclusive admission of that
        part alone. Empty for any other run, or a lane that reached its
        limit."""
        if result != lane_results.UNMEASURED or self.timed_out or not self.lane_now: return ""
        lane = self.lane_now[0]
        settings = config.get("lanes", {}).get(lane)
        try:
            if not isinstance(settings, dict) or admission(settings) != "heavy" or settings.get("wholeHost"): return ""
        except ValueError:
            return ""
        return (f". {lane} takes one shared slot of heavy-work admission, which other heavy work can join after it "
                "starts: if a timing in it needs a quiet Mac, run that part alone under `qk admit --here --exclusive` "
                "from a `self` lane")

    def out_of_space(self, result, log):
        """Why the lane at which the last gate stopped with result, which gave no verdict, ran out of disk space, from
        the last line of its log that says so (lane_results.OUT_OF_SPACE), or None when it did not: an unmeasured run
        whose command the full disk stopped or failed, or whose log could not be written (vocaro/queuekeeper#162)."""
        if result != lane_results.UNMEASURED: return None
        try: said = log.read_text(errors="replace") if log else ""
        except OSError: return None
        found = [line.partition(lane_results.OUT_OF_SPACE)[2] for line in said.splitlines()
                 if lane_results.OUT_OF_SPACE in line]
        return shortened(found[-1]) if found else None

    def receipt_error(self):
        """The error this run's receipt records for the lane the last gate stopped at, on one line, or None when no
        receipt written since the lane began can be read or says one: the dispatch's, for a run on another Mac,
        else the one here. A dispatch's holds the lane's own receipt from that Mac, and that Mac's error, under
        result (remote.execute)."""
        if not self.lane_now: return None
        lane, began = self.lane_now[0], self.lane_now[1]
        ran = remote.dispatch(self.checkout, lane, began)[0]
        paths = ([ran / "source.json"] if ran is not None else []) \
            + [self.checkout / ".build/queuekeeper" / lane / "source.json"]
        for path in paths:
            try:
                if path.stat().st_mtime < began: continue
                receipt = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            there = receipt.get("result") if isinstance(receipt, dict) else None
            for said in (there.get("receipt") if isinstance(there, dict) else None, there, receipt):
                error = said.get("error") if isinstance(said, dict) else None
                if isinstance(error, str) and error.strip(): return " ".join(error.split())
        return None

    def screen_locked(self, result, log):
        """(the lane, the screen reading) when the lane at which the last gate stopped with result, which gave no
        verdict, ran behind a locked screen; otherwise None. The last reading decides: the receipt's screenAfter,
        which queuekeeper writes when a lane that depends on the screen ends unmeasured, else the log's last `screen:`
        line. A dispatch's receipt holds the lane's own, and so that reading, under result. No admission and a
        host's configuration ran nothing, and count as before (#185, #293)."""
        if result in UNRUN or not self.lane_now: return None
        lane, began = self.lane_now[0], self.lane_now[1]
        if lane in getattr(self, "required_isolation", {}): return None
        ran = remote.dispatch(self.checkout, lane, began)[0]
        receipts = ([(ran / "source.json", None, ("result", "receipt"))] if ran is not None else []) \
            + [(self.checkout / ".build/queuekeeper" / lane / "source.json", HERE_MAC, ())]
        for receipt, mac, within in receipts:
            try:
                if receipt.stat().st_mtime < began: continue
                after = json.loads(receipt.read_text())
                for key in (*within, "screenAfter"): after = after.get(key)
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(after, dict) and after.get("state"):
                if after["state"] != "locked": return None
                # This Mac with its name, and another by the name its receipt gives.
                return lane, offload_host.screen_line(after, f"{mac} ({after.get('mac') or 'unnamed'})" if mac
                                                      else after.get("mac") or "another Mac")
        try: said = log.read_text(errors="replace") if log else ""
        except OSError: said = ""
        screens = SCREEN_LINE.findall(said)
        return (lane, screens[-1].strip()) if screens and screens[-1].startswith("screen: locked") else None

    def needs_unlocked(self, lane, config):
        """Whether the gate's last run of lane went only to a Mac whose screen reads unlocked: as the worker asked, or
        as main's configuration declares it."""
        return self.sent_unlocked or unlocked_screen(config.get("lanes", {}), lane)

    def began_unlocked(self, lane, log, config):
        """Whether the gate's last run of lane read an unlocked screen at its start: by its placement, or by the first
        `screen:` line in its log, for a lane queuekeeper reads the screen for without placing it there (a display lane)."""
        if self.needs_unlocked(lane, config): return True
        try: said = log.read_text(errors="replace") if log else ""
        except OSError: said = ""
        screens = SCREEN_LINE.findall(said)
        return bool(screens) and screens[0].startswith("screen: unlocked")

    def settings(self, base, head):
        """The project's lanes and settings as they stand on main at base, so that no branch chooses its own gate,
        with the checkout left at head. Until main has a queuekeeper.json that names lanes, the batch's, less what
        only main may say (as_batch), for this round alone: the commit that adds a project's configuration, or first
        names its lanes, has to land (#10). Main then had no gate for the batch to loosen. The same while main's
        queuekeeper.json cannot be read, when the batch's can: the batch fixes it, and a refusal of main's file must not
        leave only a push by hand to land the fix (vocaro/queuekeeper#295). A batch whose file cannot be read either,
        as one that leaves main's as it is, holds the queue for main's."""
        self.protected = isolation_data(self.checkout, base)
        check_landing(self.queue.main_checkout, self.protected, isolation_data(self.checkout, head),
                      lambda: self.changed(base, head))
        self.reset(base)
        unreadable = None
        try: config = self.judged(f"main at {base[:12]}") if has_config(self.checkout, base) else None
        except Hold as error: config, unreadable = None, error
        self.reset(head)
        if unreadable is not None:
            try: own = self.judged(f"the batch at {head[:12]}")
            except Hold: raise unreadable from None
            self.say(f"main's queuekeeper.json at {base[:12]} cannot be read ({unreadable}); the batch's at "
                     f"{head[:12]} can, so this round reads it, all but its queue.{' and queue.'.join(MAIN_ONLY)}, "
                     "and main's from the next landing on")
            return as_batch(own)
        if config is not None:
            try: lanes_of(config)
            except ValueError: why = "names no lanes"
            else: return config
        else: why = "has no queuekeeper.json"
        self.say(f"main at {base[:12]} {why} yet: this round reads the batch's at {head[:12]}, all but its "
                 f"queue.{' and queue.'.join(MAIN_ONLY)}, and main's from the next landing on")
        return as_batch(self.judged(f"the batch at {head[:12]}"))

    def judged(self, what):
        """The checkout's configuration as this worker's code judges it: the toolkit at origin/main where a copy
        exists (toolkit, move_to), which the hold names. What it refuses, a session fixes, on main or in the
        toolkit, and nobody has to ask the owner."""
        try: return load(self.checkout)
        except (OSError, ValueError) as error:
            raise Hold(SESSION, f"{error}, judging {what} with the toolkit at "
                                f"{self.code[:12] if self.code else 'no commit'}") from error

    def keep(self, batch, base, head, docs, ungated=None, flakes=None):
        """Record a batch's pass before its push. A hold the push meets, a refusal or a remote out of reach, then
        leaves the batch passed rather than queued, and `qk queue resume` pushes head instead of gating the same
        tree again: ExampleLibrary's queue spent an hour of another Mac doing that."""
        verdict = {"head": head, "base": base, "batch": [entry["id"] for entry in batch], "at": time.time()}
        if docs: verdict["docsOnly"] = docs
        if ungated: verdict["ungated"] = ungated
        if flakes: verdict["flakes"] = flakes
        if self.alone: verdict["alone"] = True
        if self.measured: verdict["gate"] = self.measured
        if self.gate_executions and not ungated: verdict["gateExecution"] = self.gate_executions
        if self.reused_gates: verdict["reusedGates"] = self.reused_gates
        for entry in batch: self.queue.record(entry, state=PASSED, passed=verdict)
        self.queue.emit("batch.passed", head=head, base=base, entries=verdict["batch"], **self.round_timed(batch, flakes))

    def round_timed(self, batch, flakes):
        """What batch.passed records of an ordinary round that passed as it was, for landing estimates
        (landing_estimate): its time from its start, its workload, and the Mac that ran its last lane. A round that
        reran failed tests or reused a lane's earlier pass, or whose Mac is unknown, is not timed."""
        timing, self.round_timing = getattr(self, "round_timing", None), None
        mac = landing_estimate.destination(getattr(self, "ran_where", ""))
        if not timing or timing["entries"] != [entry["id"] for entry in batch] or flakes or self.reused_gates or not mac:
            return {}
        from . import run_progress
        sleep = run_progress.slept_since(timing.get("asleep"))
        return {"roundSeconds": round(time.time() - timing["started"], 1), "workload": timing["workload"], "mac": mac,
                **({"sleptSeconds": round(sleep)} if sleep else {})}

    def push_passed(self, passed):
        """Push the batch whose pass keep recorded, when it is still the batch that passed: the same entries, none
        removed or added again since, and its commit still in the repository. Main having moved since is push's to
        decide, by carry, as for any batch that passed. Otherwise its entries queue again and are gated as any
        others."""
        verdict = passed[0]["passed"]
        whole = sorted(entry["id"] for entry in passed) == sorted(verdict["batch"]) \
            and all(entry.get("passed") == verdict for entry in passed) \
            and not git(self.checkout, "cat-file", "-e", f"{verdict['head']}^{{commit}}").returncode
        if not whole:
            self.say(f"what passed at {verdict['head'][:12]} is no longer the batch waiting: gating its entries again")
            self.queue.mark(passed, QUEUED)
            return True
        batch = sorted(passed, key=lambda entry: verdict["batch"].index(entry["id"]))
        base, head, docs, ungated = verdict["base"], verdict["head"], verdict.get("docsOnly"), verdict.get("ungated")
        flakes = verdict.get("flakes")
        config = self.settings(base, head)
        self.measured = verdict.get("gate")
        self.gate_executions = verdict.get("gateExecution", {})
        required = self.isolation_for(isolation_data(self.checkout, head), docs or lanes_of(config, self.changed(base, head)))
        if any(not self.isolated_pass(name, request, head) for name, request in required.items()):
            self.say('the saved pass lacks the required isolated receipt; gating again')
            self.queue.mark(batch, QUEUED)
            return True
        self.reused_gates = verdict.get("reusedGates", {})
        self.alone = bool(verdict.get("alone"))
        self.say(f"{len(batch)} entr{'y' if len(batch) == 1 else 'ies'} passed at {head[:12]} on {base[:12]}: "
                 "pushing without gating again")
        # What passed, not whatever the checkout holds: a worker that died mid-carry left part of a batch there.
        if self.head() != head: self.reset(head)
        outcome = self.push(config, batch, base, docs, ungated, flakes)
        if outcome == LANDED: self.passed(len(batch))
        elif outcome == QUEUED: self.queue.mark(batch, QUEUED)
        elif not self.alone: self.limit, self.suspects = None, 0
        return True

    def prune(self):
        logs = sorted(self.queue.logs.iterdir(), key=lambda path: path.stat().st_mtime)
        # The log of a pass that this round used or a later one may use is evidence until then (gate_reuse.from_round).
        offered = [(self.queue.round_passes() or {}).get("lanes") or {}, self.round_passes, self.round_ran, self.reused_gates]
        kept = {source.get("log") for sources in offered for source in sources.values() if isinstance(source, dict)}
        for path in logs[:-KEPT_LOGS]:
            if str(path) in kept: continue
            with contextlib.suppress(OSError): path.unlink()

    def drain(self):
        try:
            while not self.queue.held():
                if offload_host.farm_pause_reason() and self.queue.waiting():
                    processes.stoppable_sleep(2, "while the farm is paused")
                    continue
                self.connected()
                more = self.round()
                self.arrived()
                if not more: return
                self.rounds += 1
        finally:
            self.drop_stacked("the worker stops")
            with contextlib.suppress(OSError): self.queue.round_file.unlink()

    def full_run(self):
        """Gate origin/main whole, every gate lane and every lane of a group, once the queue has drained, when
        landings whose gates their paths narrowed are owed it (owed_full_run) and main's queue.fullRun says it is
        time (config.full_run): as many as its landings, or the oldest as old as its minutes. A pass records on each
        the main it passed on, fullRun. A failure runs the failed lane at each owed landing in turn, oldest first,
        for the first at which it fails, and holds the queue, naming it: its paths skipped that lane, so its inputs,
        or another lane's, leave out a path the lane reads. A run without a verdict leaves them owed. A main that
        failed is not run again until it moves (fullRunFailed)."""
        queue = self.queue
        if queue.held() or queue.waiting(): return
        owed = owed_full_run(queue.root, queue.all())
        if not owed or not fetch_main(queue.main_checkout, self.say): return
        base = text(queue.main_checkout, "rev-parse", MAIN)
        raw = isolation_data(queue.main_checkout, base)
        if configuration.validation_mode(raw) == "hosted": return
        wanted = full_run(raw)
        owed = [entry for entry in owed if entry.get("fullRunFailed") != base
                and git(queue.root, "merge-base", "--is-ancestor", entry["landedAs"], base).returncode == 0]
        if wanted is None or not owed: return
        waited = time.time() - owed[0].get("settled", time.time())
        if len(owed) < wanted["landings"] and waited < wanted["minutes"] * 60: return
        self.required_isolation = check_landing(queue.main_checkout, raw, raw, lambda: [])
        if self.required_isolation: self.start_project = None
        self.load_project()
        self.protected = config = config_at(queue.main_checkout, base)
        named = ", ".join(entry["id"] for entry in owed[:5]) + (f" and {len(owed) - 5} more" if len(owed) > 5 else "")
        self.say(f"full run on main at {base[:12]}: {len(owed)} landing{'s' if len(owed) != 1 else ''} whose gate "
                 f"{'their' if len(owed) != 1 else 'its'} paths narrowed {'have' if len(owed) != 1 else 'has'} had no "
                 f"whole gate since ({named}), so every gate lane runs on main")
        self.prepare()
        self.toolkit()
        self.pin()
        self.reset(base)
        self.gating = ()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        status_, log = self.gate(lanes_of(config), f"{stamp}-{base[:8]}-main", quick=quick_lanes(config, code=True))
        if not status_:
            queue.note_landed(owed, fullRun=base)
            self.say(f"full run on main at {base[:12]} passed: it covers {named}")
            return
        if status_ in NO_VERDICT or status_ == WITHDRAWN:
            self.say(f"full run on main at {base[:12]} gave no verdict (exit {status_}): the landings stay owed one; "
                     f"see {log}")
            return
        lane = self.failed_lane
        check = ((self.failed_dispatch or (None, {}))[1].get("excerpt") or [""])[0]
        queue.note_landed(owed, fullRunFailed=base)
        if lane and self.rerun_failed_lane(config, base, lane, check, log, stamp, owed, named): return
        lane = self.failed_lane or lane
        first, before, every_pass = None, None, False
        if lane:
            # Whether it failed already before the oldest of them, and then at each in turn.
            start = git(queue.root, "rev-parse", "--verify", "-q",
                        f"{owed[0]['landedAs']}~{owed[0].get('landedCommits', 1)}")
            places = [(None, start.stdout.strip())] if start.returncode == 0 and start.stdout.strip() else []
            places += [(entry, entry.get("landedTip") or entry["landedAs"]) for entry in owed]
            for entry, commit in places:
                self.say(f"full run: {lane} on main as of {commit[:12]}"
                         + (f", where {entry['id']} landed" if entry else ", before the oldest of them"))
                self.reset(commit)
                found, _ = self.gate([lane], f"{stamp}-{commit[:8]}-main-search", quick=[])
                if found in NO_VERDICT or found == WITHDRAWN: break
                if found:
                    first, before = entry, entry is None
                    break
            else: every_pass = True
            self.reset(base)
        blamed = (f"{lane} already failed before the oldest of them, so none of them broke it" if before else
                  f"it first fails where {first['id']} landed ({first['landedAs'][:12]}, {first.get('subject', '')!r}), "
                  f"whose gate left out {partial_said(first['partialGate']).split(':')[0]}: a lane's inputs leave "
                  "out a path it reads" if first else
                  f"the failed lane passed at the commit before the oldest of them and at each of them alone, so "
                  f"the failure looks intermittent: {lane}{f', {check}' if check else ''}" if every_pass else
                  "the failed lane did not fail at any of those landings alone, or gave no verdict there")
        raise Hold(SESSION, f"the full run on main at {base[:12]} failed {lane or 'a lane'} with no entry on it, after "
                            f"landings whose gates their paths narrowed ({named}); {blamed}. Land a fix, or a "
                            f"correction to the lanes' inputs in queuekeeper.json, and resume the queue; see {log}")

    def rerun_failed_lane(self, config, base, lane, check, log, stamp, owed, named):
        """Run the lane a full run on main failed once more on the same commit, before the search of the owed
        landings (vocaro/queuekeeper#462), with the lanes after it that the failed gate never reached. True when
        all pass: the failure was intermittent, which the landings' records, the events and the log say, naming the
        lane, its failing check and both logs, and the search and the hold are skipped. Otherwise False, with
        failed_lane the lane that failed this time, and the search runs as it does for a failure that repeats."""
        names = list(lanes_of(config))
        again = names[names.index(lane):] if lane in names else [lane]
        self.say(f"full run on main at {base[:12]}: {lane} failed; running {', '.join(again)} again on the same "
                 "commit before searching the landings")
        self.reset(base)
        status_, second = self.gate(again, f"{stamp}-{base[:8]}-main-rerun", quick=[])
        if status_ in NO_VERDICT and lane in self.required_isolation:
            self.queue.note_landed(owed, fullRunFailed=None)
            self.say(f"full run on main at {base[:12]}: the isolated rerun gave no verdict; see {second}")
            return True
        if status_:
            self.say(f"full run on main at {base[:12]}: the rerun did not pass either (exit {status_}); see {second}")
            return False
        said = {"lane": lane, "check": check or None, "logs": [str(log), str(second)], "at": time.time()}
        self.queue.note_landed(owed, fullRun=base, fullRunIntermittent=said)
        self.queue.emit("fullrun.intermittent", main=base, lane=lane, check=check or None, logs=said["logs"],
                        entries=[entry["id"] for entry in owed])
        self.say(f"full run on main at {base[:12]}: {lane} failed{f' ({check})' if check else ''} and passed on a "
                 f"rerun of the same commit, so the failure is recorded as intermittent and the owed landings are "
                 f"not searched: it covers {named}; first log {log}, rerun log {second}")
        return True

    def connected(self):
        """Raise NoLocalNetwork, before a round, when macOS denies this process the local network, as it does once
        the Claude session that started the worker ends, and another Mac may be on it: every gate would then go to
        this Mac, another Mac seeming away to this process alone, as from 13:48 to 16:28 on 2026-11-07
        (historical issue 282). A worker started by the next live session reaches it. A farm whose every Mac is
        reached through a VPN or a router (remote.off_local_network) loses nothing by that denial (#660)."""
        hosts = farm.destinations()
        if not hosts: return
        lost = remote.local_network_lost()
        if lost and not all(remote.off_local_network(host) for host in hosts): raise NoLocalNetwork(lost)


# What Beside.weigh records of a newer half that failed with several entries, which bisect once the older half has.
BISECT = "bisect"


class Unsettled(Exception):
    """A probe of Worker.together whose gate gave no verdict, was stopped or could not start: entries at head, and
    the gate's (result, log), which runner, the Probe that gated it, holds the account of."""
    def __init__(self, entries, result, log, head, runner):
        super().__init__(f"exit {result}")
        self.entries, self.result, self.log, self.head, self.runner = entries, result, log, head, runner


class Joint:
    """The probes of a search for the fewest entries that fail together (Worker.together, Worker.partners_landed):
    each subset of entries, oldest first by entries' order, put on base and gated on lanes, its verdict kept (known).
    A subset that fails counts only once a rerun of its failed tests alone repeats the failure, or none can be rerun;
    one whose failed tests all pass alone is no proof (None), as is one whose entries do not apply to base by
    themselves, and either keeps its entries (Probe.confirm, vocaro/queuekeeper#260). learn gates two subsets at once,
    one in the newer half's checkout and one in the worker's own, the second on another Mac than the first as a
    bisect's halves are (apart, vocaro/queuekeeper#262); once no other Mac can start the second, the rest go one at a
    time. A probe with no verdict, or stopped, raises Unsettled. account records the search's gates and wall time in
    the round's account, and its events."""
    def __init__(self, worker, config, base, lanes, entries, *, stack_on, watched=None):
        self.worker, self.config, self.base, self.lanes = worker, config, base, lanes
        self.stack_on = stack_on
        self.order = {entry["id"]: index for index, entry in enumerate(entries)}
        # The entries whose removal from the queue stops a probe (Removal): all of them, but those already landed.
        self.watched = set(self.order) if watched is None else set(watched)
        self.suspects = [entry for entry in entries if entry["id"] in self.watched]
        # Each subset's verdict, by its entries' IDs: (True when it failed, False when it passed, None when it is no
        # proof; its log; what rejection_facts reads of its gate; the Probe that gated it).
        self.known = {}
        self.runners = [Probe(worker)]
        self.runners[0].prepare()
        self.probes = self.paired = 0
        self.at_once = True  # whether the second probe of a pair may still go to another Mac
        self.began = time.monotonic()

    def key(self, subset):
        return frozenset(entry["id"] for entry in subset)

    def fails(self, subset):
        """Whether subset fails together, once its probe confirms it."""
        self.learn([subset])
        return self.known[self.key(subset)][0] is True

    def learn(self, subsets):
        """Gate each of subsets whose verdict is not known yet, two at a time where it can."""
        pending, seen = [], set()
        for subset in subsets:
            key = self.key(subset)
            if key in self.known or key in seen: continue
            seen.add(key)
            pending.append(sorted(subset, key=lambda entry: self.order[entry["id"]]))
        while pending:
            take = 2 if self.at_once and len(pending) > 1 else 1
            pair, pending = pending[:take], pending[take:]
            placed = []
            for index, members in enumerate(pair):
                runner = self.runner(index)
                runner.unreachable = []
                applied = runner.integrate(members, self.base)
                ids = ", ".join(entry["id"] for entry in members)
                if runner.unreachable or len(applied) != len(members):
                    runner.say(f"{ids} do not apply to {self.base[:12]} by themselves, so none of them is dropped")
                    self.known[self.key(members)] = (None, None, {}, None)
                    continue
                runner.gating = tuple(entry["id"] for entry in applied if entry["id"] in self.watched)
                placed.append((runner, members, runner.head()))
            if not placed: continue
            names = [f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}" for _, _, head in placed]
            for (runner, members, head), number in zip(placed, range(self.probes + 1, self.probes + len(placed) + 1)):
                runner.say(f"probe {number}: gating {', '.join(entry['id'] for entry in members)} at {head[:12]} on "
                           f"{self.base[:12]}" + (", two at once" if len(placed) == 2 else ""))
            if len(placed) == 2:
                (first, _, head), (second, _, _) = placed
                first.lane_now = second.lane_now = None
                results = self.worker.watched(first, self.config, self.lanes, self.stack_on, head, self.suspects,
                                              lambda: self.both(placed, names), isolating=True, docs=False,
                                              companion=second)
                if results[1] is None:
                    # No other Mac could start the second now: it gates on its own, and the rest one at a time.
                    self.at_once = False
                    pending.insert(0, placed[1][1])
                    placed, results = placed[:1], results[:1]
                else: self.paired += 1
            else:
                runner, _, head = placed[0]
                runner.lane_now = None
                results = [self.worker.watched(runner, self.config, self.lanes, self.stack_on, head, self.suspects,
                                               lambda: runner.gate(self.lanes, names[0]), isolating=True, docs=False)]
            for (runner, members, head), (result, log), name in zip(placed, results, names):
                self.probes += 1
                self.judge(runner, members, head, result, log, name)

    def runner(self, index):
        """The Probe in the newer half's checkout (0) or the worker's own (1), made when first needed."""
        if index >= len(self.runners):
            self.runners.append(Probe(self.worker, self.worker.checkout))
            self.runners[-1].prepare()
        return self.runners[index]

    def both(self, placed, names):
        """The (result, log) of each of two probes gated at once, the first offered as any gate is and the second on
        a Mac other than the one that admitted the first's final lane, as Beside.both gates a bisect's halves: None for
        the second when no such Mac could start it now, which then gates after."""
        (first, _, _), (second, _, _) = placed
        box, ended = {}, threading.Event()
        first.lane_now = None
        kept = second.environment
        def gate():
            try:
                where = second.apart_from(first, self.lanes[-1], ended)
                if where is None: return
                options, excluded, said_where = where
                if excluded is not None: second.environment = {**kept, remote.QUEUE_GATE_EXCLUDE: excluded}
                second.say(f"its lanes go {said_where.replace(' them ', ' it ')}")
                result = second.gate(self.lanes, names[1], where=options)
                # A Mac that declined ran nothing: the probe gates after, not as one with no verdict.
                if not (result[0] in UNRUN and not second.ran_where): box["result"] = result
            except BaseException as error: box["error"] = error
        thread = threading.Thread(target=gate, name="probe beside", daemon=True)
        thread.start()
        try: one = first.gate(self.lanes, names[0])
        finally:
            ended.set()
            thread.join()
            second.environment = kept
        error = box.get("error")
        if isinstance(error, processes.Interrupted): raise error
        if error is not None: second.say(f"its lanes could not run: {error}")
        return [one, box.get("result")]

    def judge(self, runner, members, head, result, log, name):
        """Keep the verdict of members' probe, which runner gated at head, its lanes exiting result."""
        ids = ", ".join(entry["id"] for entry in members)
        if result and (result in NO_VERDICT or result == WITHDRAWN or (
                runner.unstarted(result) and not (runner.tooling and runner.batch_stops_start(self.base, head, log)))):
            raise Unsettled(members, result, log, head, runner)
        failed = False
        if result: failed, log = runner.confirm(self.config, members, self.base, head, log, name, result)
        # Read after confirm, whose verdict may be a later lane's than the one the gate stopped at.
        account = {"failed_load": runner.failed_load, "failed_lane": runner.failed_lane,
                   "failed_dispatch": runner.failed_dispatch, "failed_toolkit": runner.failed_toolkit,
                   "altered_files": runner.altered_files, "stopped_note": runner.stopped_note}
        self.known[self.key(members)] = (failed, log, account, runner)
        runner.say(f"probe {self.probes}: {ids} "
                   + ("fail" if failed else "pass" if failed is False else "fail only by tests that pass alone, which is "
                      "no proof, so none of them is dropped"))

    def failure(self, subset):
        """(the log of subset's probe, which failed, and the Probe that gated it, its account of that gate put
        back), for the reason sent back. A subset known without a probe of this search counts as gated here."""
        _, log, account, runner = self.known[self.key(subset)]
        runner = runner or self.runners[0]
        for name, value in account.items(): setattr(runner, name, value)
        return log, runner

    def said(self):
        """The search's cost, as the worker's log says it."""
        seconds = time.monotonic() - self.began
        return (f"{self.probes} probe{'' if self.probes == 1 else 's'}"
                + (f", {self.paired} pair{'' if self.paired == 1 else 's'} of them at once" if self.paired else "")
                + f", in {seconds:.0f}s")

    def account(self):
        """Record the search's gates and wall time in the round's account (ROUND_FILE) and the queue's events, so that
        searches with and without two Macs can be compared (vocaro/queuekeeper#262)."""
        record = {"probes": self.probes, "atOnce": self.paired, "seconds": round(time.monotonic() - self.began, 1)}
        self.worker.queue.note(lambda state: state.update(together=record))
        self.worker.queue.emit("round.together", **record)



def fewest(entries, fails):
    """The fewest of entries, oldest first, that still fail together, by fails, which says whether a subset does
    (Worker.together): greedy, dropping each run of entries the rest still fail without, the longest runs first and
    then shorter ones, down to single entries, so that every entry left is needed. One run of halves is each half of a
    bisect, whose verdicts are known, so a pair costs no probe here. Follows mergetrain's minimize_joint_failure
    (THIRD_PARTY_NOTICES.md), which drops one entry at a time."""
    kept = list(entries)
    size = len(kept) // 2
    while size:
        index = 0
        while index < len(kept) and len(kept) > 1:
            rest = kept[:index] + kept[index + size:]
            if rest and fails(rest): kept = rest
            else: index += size
        size //= 2
    return kept


def together_words(partners):
    """Why an entry that fails only with partners comes back (Worker.together), naming each by ID and commit."""
    named = ", ".join(f"{partner['id']} at {partner['tip']}" for partner in partners)
    one = len(partners) == 1
    return (f"the queue's lanes fail on this commit together with {named}, though each passes alone on top of "
            f"origin/main: the changes break each other, and {'that entry' if one else 'those entries'} came back too. "
            f"Rebase onto {'its commit' if one else 'their commits'} (refs/queuekeeper/queue/ID keeps each until its "
            f"entry is removed), fix how the changes combine, and add the result again; or wait for "
            f"{'it' if one else 'them'} to land and rebase onto origin/main.")


def landed_words(partners, before):
    """Why an entry that fails on a main holding partners, which landed in the same bisect, though it passes on before,
    the main without them, comes back (Worker.partners_landed), naming each by ID and commit."""
    named = ", ".join(f"{partner['id']} at {partner['tip']}" for partner in partners)
    one = len(partners) == 1
    return (f"the queue's lanes fail on this commit on top of origin/main, which now holds {named}, landed in the "
            f"same bisect, though this commit passes on {before}, the main before {'it' if one else 'them'}: the "
            f"changes break each other. Rebase onto origin/main, fix how the changes combine, and add the result "
            f"again.")


class Beside(Worker):
    """A bisect's newer half, gated in a checkout beside the worker's, waiting for admission on a Mac other than
    the older half's (owner's decision of 2026-11-20, vocaro/queuekeeper#293). Both halves run on the same
    origin/main. What passes beside lands while the older half bisects on; when both pass outright, the
    worker searches for the entries that fail together (Worker.together), and otherwise, as when one passed only by
    its flakes, the older lands first and the newer gates again on the main that made, unless its result carries
    over (Worker.carry)."""
    def __init__(self, worker, checkout=None, label="newer half", settles=True):
        super().__init__(worker.queue)
        self.worker, self.label, self.settles = worker, label, settles
        self.role = label
        self.checkout = checkout or worker.queue.home / f"{worker.queue.main_checkout.name}{BESIDE_SUFFIX}"
        self.code, self.environment = worker.code, worker.environment
        self.pin_names = worker.pin_names
        self.protected = worker.protected
        self.required_isolation = dict(worker.required_isolation)
        self.unlocked = worker.unlocked  # the worker's own, which a lock either half meets adds to (screen_locked)
        self.regated = worker.regated  # the worker's own, so that each batch gates again at most once (gated_before)
        self.unreachable = []  # the newer entries that apply to origin/main only after the older half (left_out)
        self.kept_for = []  # the entries whose resolutions it recorded (noted)
        self.newer, self.tip = [], None  # the newer half on top of origin/main, and its commit (Worker.beside)
        self.lanes = None  # the lanes both halves run (Worker.beside)
        self.result = None  # (status, log) of its lanes (both)
        self.ran_where, self.round_name = "", None  # where its lanes ran (gate), and its round's name (both)
        self.outcome = None  # LANDED, FAILED, BISECT, PASSED (passed, gating again) or QUEUED (weigh)
        self.found = None  # the Evidence of the one look at its failed gate, once taken (counted)
        self.prior = dict(worker.refusals)  # the refusals the gate before this round gave and blamed no entry for

    def say(self, words):
        self.worker.say(f"{self.label}: {words}")

    def prepare(self):
        if self.checkout == self.queue.checkout: return self.worker.prepare()
        self.place(self.queue.main_checkout, self.checkout, self.checkout, BESIDE_REASON)

    def left_out(self, entry, state, **fields):
        """A newer entry that conflicts may need an older one of the bisect: it waits rather than come back. A
        stacked gate settles nothing (settles), since the batch below it may not land."""
        if state == CONFLICT or not self.settles: self.unreachable.append(entry)
        else: super().left_out(entry, state, **fields)

    def noted(self, entry, **fields):
        """Record the conflicts it settled, as the round's integrate does, and which entries it did so
        for, which a stacked gate thrown away clears again (Stack.drop)."""
        self.kept_for.append(entry["id"])
        super().noted(entry, **fields)

    def forget(self, entries):
        """Clear what noted recorded of entries, whose resolutions on this base are thrown away."""
        for entry in entries:
            if entry["id"] in self.kept_for: self.queue.record(entry, kept=[])

    def both(self, worker, lanes, round_name):
        """Gate both halves on different Macs. A waiting newer lane may also use its companion's Mac once the
        older gate has ended with a verdict. The newer lane owns placement throughout, and can offer elsewhere
        only after a pre-start refusal, never by stopping a dispatch based on its reported wait (#293)."""
        box, ended = {}, threading.Event()
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.tip[:8]}"
        self.round_name = name
        # What an earlier round's gate ran is not this one's (apart_from).
        worker.lane_now = None
        with tempfile.TemporaryDirectory(prefix="queuekeeper-bisect-") as directory:
            release = Path(directory) / "older-finished"
            def gate():
                previous = self.environment
                try:
                    placed = self.apart_from(worker, lanes[-1], ended, waits=True)
                    if placed is None: return
                    where, excluded, _ = placed
                    companion = remote.HERE if where == ("--offload-wait",) else excluded
                    if companion is not None:
                        self.environment = {**previous, remote.QUEUE_GATE_EXCLUDE: companion,
                                            remote.QUEUE_GATE_RELEASE: str(release)}
                    self.say("its lanes wait for admission on a Mac other than the older half's until that half ends")
                    box["result"] = self.gate(lanes, name, where=where)
                except BaseException as error: box["error"] = error
                finally: self.environment = previous
            thread = threading.Thread(target=gate, name="newer half", daemon=True)
            thread.start()
            try:
                older = worker.gate(lanes, round_name)
                # In particular a lost remote dispatch may still be running on its Mac.
                if older[0] not in NO_VERDICT and older[0] != WITHDRAWN:
                    release.touch()
            finally:
                try:
                    if not release.is_file(): release.with_suffix(".aborted").touch()
                finally:
                    ended.set()
                    thread.join()
        error = box.get("error")
        if isinstance(error, processes.Interrupted):
            self.queue.mark(self.newer, QUEUED)
            raise error
        if error is not None: self.say(f"its lanes could not run: {error}")
        self.result = box.get("result") or (resources.BUSY, None)
        return older

    def apart_from(self, worker, final_lane, ended, *, waits=False):
        """apart's answer for the Mac that admitted final_lane of worker's gate, the older half's, once one has, by
        that lane's wait record (admitted_mac), looked at every BESIDE_POLL seconds. Once ended is set, the older
        half's gate having ended, the Mac is the one that lane ran on, by the gate's own account (ran_on, ran_where),
        so that a lane shorter than a look still says its Mac. None when the lane ran nowhere, as when an earlier
        lane failed or no Mac admitted it, or ran on a Mac the farm no longer lists."""
        while True:
            mac = worker.admitted_mac(worker, final_lane)
            if mac is None and ended.is_set() and worker.lane_now and worker.lane_now[0] == final_lane:
                mac = lane_wait.farm_mac(worker.ran_on) if worker.ran_on else HERE_MAC if worker.ran_where else None
            if mac is not None:
                try: hosts = farm.destinations()
                except (OSError, ValueError): hosts = ()
                return apart(mac, hosts, waits=waits)
            if ended.is_set(): return None
            ended.wait(BESIDE_POLL)

    def weigh(self, config, base, older_landed, older=None):
        """Settle the newer half by its lanes' result: send back the one entry that failed, queue several that failed
        to bisect next (BISECT), land a pass, or, once the older half landed, land it only when its result carries
        over, else queue it to gate again (PASSED). No verdict, another Mac declining among them, queues it. older is
        the Evidence of the older half's failed gate, if one was looked at."""
        result, log = self.result
        if result == WITHDRAWN:
            self.say(f"{self.stopped_for() if self.ahead else ', '.join(self.withdrawn) + ' left the queue'}, which "
                     "stopped its gate: queued again")
            self.queue.mark(self.newer, QUEUED)
            self.outcome = QUEUED
            return
        if self.worker.slept_split(self.newer, result, log, self.say):
            self.queue.mark(self.newer, QUEUED)
            self.outcome = BISECT
            return
        if result in NO_VERDICT:
            locked = self.screen_locked(result, log)
            if locked: self.unlocked.add(locked[0])
            self.say(f"no verdict (exit {result}){self.ran_where}: queued again, behind the older half"
                     + (f"; {locked[0]} ran behind a locked screen, and goes next only to a Mac whose screen reads "
                        "unlocked" if locked else ""))
            self.queue.mark(self.newer, QUEUED)
            self.outcome = QUEUED
            return
        unstarted = self.unstarted(result)
        if unstarted:
            # Never ran, as no verdict did: the older half meets the same and holds (Worker.older, #108).
            self.say(f"{self.failed_lane} could not start{self.ran_where}: {unstarted}; no commit is blamed: queued "
                     "again, behind the older half")
            self.queue.mark(self.newer, QUEUED)
            self.outcome = QUEUED
            return
        flakes = None
        if result:
            flakes = self.counted(config, base)
            if self.result != (result, log):
                # Its failed tests passed alone, but a lane it had not reached did not pass: that lane is judged.
                return self.weigh(config, base, older_landed, older)
            if self.found.outcome == failure_evidence.WITHDRAWN:
                self.queue.mark(self.newer, QUEUED)
                self.outcome = QUEUED
                return
            if not flakes and self.found.outcome == failure_evidence.REGATE:
                self.queue.mark(self.newer, QUEUED)
                self.outcome = QUEUED
                return
            if not flakes:
                blamed, unblamed = self.blame(self.newer, self.found)
                held = None if blamed else self.failed_on_main(self.newer, self.found)
                if held is not None:
                    self.main_settles(self.newer, held, bisect=self.worker)
                    self.outcome = QUEUED
                    return
                if unblamed and self.repeats(log, unblamed, older):
                    self.outcome = QUEUED
                    return
                if blamed:
                    self.send_back(self.newer, log, *blamed, self.rejection_facts(blamed[0], log, config, base, blamed[1]))
                    self.outcome = FAILED
                elif len(self.newer) == 1:
                    self.failed(self.newer, log, self.rejection_facts(self.newer[0], log, config, base))
                    self.outcome = FAILED
                else:
                    self.say(f"{len(self.newer)} commits fail together here too: they bisect once the older half has")
                    self.worker.bisect_failures |= summary_failures(log) or set()
                    self.queue.mark(self.newer, QUEUED)
                    self.outcome = BISECT
                return
        current = [self.queue.read(entry["id"]) for entry in self.newer]
        if any(entry is None or entry["state"] not in WAITING for entry in current):
            self.say("an entry was removed during the run: gating what is left")
            self.queue.mark(self.newer, QUEUED)
            self.outcome = QUEUED
            return
        if older_landed: self.say("passed beside the older half, which landed first: landing on top of it if the "
                                  "result carries over, else gating again")
        head = self.mark_flaky(flakes, base) if flakes else self.head()
        self.keep(self.newer, base, head, None, None, flakes)
        self.outcome = self.push(config, self.newer, base, None, None, flakes)
        if self.outcome == LANDED:
            self.worker.bisected(self.newer, base)
        elif self.outcome == QUEUED:
            self.queue.mark(self.newer, QUEUED)
            self.outcome = PASSED

    def counted(self, config, base):
        """The flakes the newer half passes by, once its gate failed with a verdict, its failed tests rerun alone
        (Worker.rerun) at most once a round: before either half lands, so that the worker can tell whether both
        halves count as passed (Worker.round, vocaro/queuekeeper#261), and weigh then reads the same verdict. None when
        a failure stands, or the gate passed or gave no verdict."""
        if self.found is None:
            result, log = self.result
            self.found = Evidence()  # what stands unless its failed tests are rerun, however later asks would answer
            if result and result not in NO_VERDICT and result != WITHDRAWN and not self.unstarted(result):
                now, said, found = self.weigh_gate(config, self.newer, base, self.tip, result, log, self.round_name)
                self.result, self.found = (now, said), found or Evidence()
        return self.found.flakes

    def repeats(self, log, unblamed, older):
        """Whether the refusal no newer entry brings (unblamed) is the one the gate before this round gave, or the
        older half's beside it, which older, the Evidence of that half's gate, holds when it failed too: then the
        worker holds (Worker.refused_again) and sends back no newer entry, not even a lone one, whose tree the refusal
        does not name. Either way it records the refusal, on which the older half's gate, or the next gate, holds when
        it gives the same (Worker.older)."""
        key, line = unblamed["key"], unblamed["line"]
        refused = older.refusal if older else None
        other = self.prior.get(key) or ("the bisect's older half beside it"
                                        if refused and refusal_key(refused[1]) == key else None)
        self.worker.refusals[key] = "the bisect's newer half beside it"
        if other: self.worker.refused_again(self.newer, line, other, log)
        return bool(other)

    def failed(self, applied, log, facts=""):
        """The one newer entry that failed comes back, as a lone entry that fails does (Worker.failed)."""
        why = f"the queue's lanes fail on this commit on top of origin/main: fix it and add it again.{facts}"
        self.say(f"{applied[0]['id']}: {why}")
        self.settle_failure(applied[0], log, why)


class Beforehand:
    """The probe of a bisect's lone entry on the main before the bisect's landings, before, gated in the newer half's
    checkout beside the entry's own gate on a Mac other than the one that admitted its final lane, as a bisect's halves
    are (Worker.beforehand, vocaro/queuekeeper#263), so that the check partners_landed makes when the entry fails costs
    no wall time. found is landed_under's answer. A pass of the entry's gate cancels it; a failure waits for it, and
    raw is then its (result, log), or None when no other Mac could start it now, and partners_landed gates it after."""
    def __init__(self, worker, entry, partners, before, search):
        self.worker, self.entry, self.found, self.before = worker, entry, (partners, before, search), before
        self.runner = search.runner(0)
        self.ended, self.cancel = threading.Event(), threading.Event()
        self.raw, self.error, self.thread, self.head, self.name = None, None, None, None, None

    def start(self, final_lane):
        """Put the entry on before and start the probe's thread, which waits for the Mac that admits final_lane of
        the worker's gate; False when the entry does not apply there by itself."""
        runner, entry = self.runner, self.entry
        runner.unreachable = []
        applied = runner.integrate([entry], self.before)
        if runner.unreachable or len(applied) != 1: return False
        runner.gating = (entry["id"],)
        self.head = runner.head()
        self.name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.head[:8]}"
        self.worker.lane_now = None
        lanes, kept = self.found[2].lanes, runner.environment
        def gate():
            try:
                where = runner.apart_from(self.worker, final_lane, self.ended)
                if where is None or self.cancel.is_set(): return
                options, excluded, said_where = where
                if excluded is not None: runner.environment = {**kept, remote.QUEUE_GATE_EXCLUDE: excluded}
                runner.say(f"gating {entry['id']} at {self.head[:12]} on {self.before[:12]}, the main before this "
                           f"bisect's landings, beside its own gate: its lanes go {said_where.replace(' them ', ' it ')}")
                result = runner.gate(lanes, self.name, where=options, cancel=self.cancel)
                # A Mac that declined ran nothing: the probe gates after, if the entry fails.
                if not self.cancel.is_set() and not (result[0] in UNRUN and not runner.ran_where):
                    self.raw = result
            except BaseException as error: self.error = error
            finally: runner.environment = kept
        self.thread = threading.Thread(target=gate, name="probe before the landings", daemon=True)
        self.thread.start()
        return True

    def finish(self, failed):
        """Once the entry's own gate has ended, failed or not, wait for the probe, canceled unless failed."""
        self.ended.set()
        if not failed: self.cancel.set()
        self.thread.join()
        if isinstance(self.error, processes.Interrupted): raise self.error
        if self.error is not None: self.runner.say(f"its lanes could not run: {self.error}")
        if not failed: self.raw = None


class Probe(Beside):
    """A gate of the search for the entries that fail together (Joint), in the newer half's checkout or, with checkout,
    the worker's own; it settles nothing, and the flakes its reruns find say what became of the search's probe."""
    def __init__(self, worker, checkout=None):
        super().__init__(worker, checkout, label=TOGETHER, settles=False)
        self.checks = worker.checks

    def confirm(self, config, members, base, head, log, round_name, result=1):
        """(whether members, whose probe at head exited result, fail together, the log that says so), by a rerun of the
        failed tests alone, and by the lanes the probe had not reached when they all pass (Worker.weigh_gate,
        vocaro/queuekeeper#260): True when a rerun fails again, or when no failed test can be rerun, as
        a round's bisect counts a failure; None, no proof, when every failed test passed alone, so that a flaky test
        drops no entry the failure needs."""
        if self.failed_lane in self.required_isolation:
            status, repeated_log = self.gate([self.failed_lane], f"{round_name}-whole-rerun", quick=[])
            if status in NO_VERDICT or status == WITHDRAWN:
                raise Unsettled(members, status, repeated_log, head, self)
            return (True if status else None), log
        result, log, found = self.weigh_gate(config, members, base, head, result, log, round_name)
        if found is None: raise Unsettled(members, result, log, head, self)
        if found.outcome == failure_evidence.WITHDRAWN: raise Unsettled(members, WITHDRAWN, log, head, self)
        if found.repeated: return True, log
        if found.passed_alone:
            self.say(f"every failed test of {', '.join(entry['id'] for entry in members)} passed alone on rerun")
            return None, log
        return True, log

    def keep_flakes(self, flakes, applied, touching, outcome):
        super().keep_flakes(flakes, applied, touching, "It failed a probe of the search for the entries that fail "
                                                       "together, which counted this failure as no proof.")


class Stack:
    """Entries that arrived while a batch gates, gated stacked on its tip, head, in runner's checkout, on a Mac other
    than the batch's (where, with said_where its words; apart), in a thread of their own (owner's decision of
    2026-11-07, historical issue 241). The batch's push
    makes head origin/main, and then the next round adopts the stacked gate as its own (Worker.adopted). During a
    serial bisect or joint-failure probe it gates on origin/main itself and survives only when isolation ends
    without moving main and the stack has already finished. Otherwise it is thrown away (drop), with its entries
    queued again. It settles nothing itself."""
    def __init__(self, worker, runner, entries, base, lanes, where, below=(), paths=(),
                 said_where="on another Mac if it can start them now", isolating=False, parallel_config=None,
                 config=None):
        self.parallel_config, self.members, self.config = parallel_config, None, config
        self.worker, self.runner, self.entries, self.base, self.lanes = worker, runner, entries, base, lanes
        self.paths = set(paths)  # what entries change, by which lanes_of chose lanes and adopted checks them
        self.where, self.said_where, self.tip, self.name = where, said_where, None, None
        self.below = list(below)  # the batch whose tip base is, which a conflict names (Worker.conflict)
        self.isolating = isolating
        self.cancel, self.box, self.thread = threading.Event(), {}, None

    def begin(self):
        """Put the entries on base in runner's checkout and start their lanes; False when none applies there."""
        self.runner.prepare()
        self.runner.protected = isolation_data(self.runner.checkout, self.base)
        applied = self.runner.integrate(self.entries, self.base, below=self.below)
        if not applied: return False
        self.entries, self.tip = applied, self.runner.head()
        actual = set(self.runner.changed(self.base, self.tip))
        # A merge commit's own edits, or a file main moved, change paths that the entries' commits do not name. Lanes
        # they alone select are not among those chosen for the stack, so a round of the entries' own gates them.
        if self.config is not None and lanes_of(self.config, self.paths | actual) != self.lanes:
            self.runner.forget(applied)
            self.worker.say(f"{', '.join(entry['id'] for entry in applied)} wait for a round of their own: on top of the "
                            "batch they change files of other lanes than their commits name")
            return False
        if self.parallel_config is not None:
            # Confirm the plan against the integrated tree: conflicts or canceled-out edits can change its footprint.
            if actual != self.paths:
                self.runner.forget(applied)
                return False
            self.members = group_members(self.parallel_config, self.lanes, actual)
        self.paths |= actual  # adopted reads them under the configuration that lands below, which may give them lanes
        self.name = f"{time.strftime('%Y%m%d-%H%M%S')}-{self.tip[:8]}"
        self.worker.queue.mark(applied, TESTING)
        kind = (" with disjoint paths and gate lanes" if self.parallel_config is not None
                else " that arrived during the gate")
        self.worker.say(f"testing {len(applied)} entr{'y' if len(applied) == 1 else 'ies'}{kind}, "
                        f"at {self.tip[:12]}, stacked on {self.base[:12]}, {self.said_where}")
        def gate():
            try:
                selected = {"members": self.members} if self.members else {}
                self.box["result"] = self.runner.gate(self.lanes, self.name, where=self.where, cancel=self.cancel,
                                                       **selected)
                _, log = self.box["result"]
                if log is not None and self.not_admitted():
                    with contextlib.suppress(OSError), log.open("a") as kept:
                        kept.write("\n" + STACK_ADMISSION_DECLINED + "\n")
            except BaseException as error: self.box["error"] = error
        self.thread = threading.Thread(target=gate, name="stacked gate", daemon=True)
        self.thread.start()
        return True

    def done(self):
        return self.thread is None or not self.thread.is_alive()

    def peek(self):
        """(status, log) of a stacked gate that has ended, None for one whose lanes raised."""
        return self.box.get("result")

    def not_admitted(self):
        """Whether the stacked gate's last lane exited busy without running on any Mac."""
        result = self.peek()
        return result is not None and result[0] == resources.BUSY and not self.runner.ran_where

    def void(self):
        """Why a stacked gate that has ended cannot be kept, or None: it gave no verdict, its lanes raised, or an
        entry of it left the queue, which stopped them (Worker.gate)."""
        result = self.peek()
        if result is not None and result[0] == WITHDRAWN:
            if self.runner.ahead: return self.runner.stopped_for()
            return f"{', '.join(self.runner.withdrawn)} left the queue"
        if result is None or result[0] in NO_VERDICT:
            return f"it gave no verdict (exit {result[0] if result else resources.BUSY})"
        return None

    def stale(self, waiting):
        """Why the next round cannot adopt it, or None: an entry gone from the queue, or one qk land put first or
        lands without the gate, or a batch that passed waiting for its push, all of which go first."""
        ids = {entry["id"] for entry in waiting}
        gone = [entry["id"] for entry in self.entries if entry["id"] not in ids]
        if gone: return f"{', '.join(gone)} left the queue"
        if self.parallel_config is not None and [entry["id"] for entry in waiting[:len(self.entries)]] != [
                entry["id"] for entry in self.entries]:
            return "an entry ahead of the disjoint stack still waits"
        first = next((entry for entry in waiting if entry["id"] not in {e["id"] for e in self.entries}
                      and (entry.get("front") or entry.get("noGate") or entry.get("screenAhead")
                           or entry["state"] == PASSED)), None)
        if first: return f"{first['id']} goes first"
        return None

    def wait(self):
        """(status, log) of its lanes once they end. A stop request that ended them ends the round too."""
        while self.thread.is_alive(): self.thread.join(1)
        error = self.box.get("error")
        if isinstance(error, processes.Interrupted): raise error
        if error is not None:
            self.runner.say(f"its lanes could not run: {error}")
            return resources.BUSY, None
        return self.box["result"]

    def drop(self, why):
        """Cancel its lanes, wait for them to end, and queue its entries again."""
        self.cancel.set()
        if self.thread is not None: self.thread.join()
        # A resolution on top of a batch that did not land is no entry's: the next integration records its own.
        self.runner.forget(self.entries)
        self.worker.say(f"the gate of {', '.join(entry['id'] for entry in self.entries)} stacked on {self.base[:12]} is "
                        f"thrown away, since {why}: queued again")
        self.worker.queue.mark(self.entries, QUEUED)


class HostedOperations:
    """hosted_batches.Operations on a Worker: what a hosted round may ask of the queue, and nothing more of it."""
    def __init__(self, worker, config, base):
        self._worker, self._config, self._base, self._round_name = worker, config, base, None

    def say(self, words):
        self._worker.say(words)

    def prepare(self):
        self._worker.prepare()

    def entry(self, identifier):
        return self._worker.queue.read(identifier)

    def withdraw_lapsed(self, github, entries):
        from . import hosted_batches
        label = configuration.queue_label(self._config)
        lapsed = False
        for entry in entries:
            why = hosted_batches.original_lapse(github, entry, label)
            if why:
                self._worker.queue.settle(entry, REMOVED, removedWhy=why)
                lapsed = True
        return lapsed

    def original_checks_failed(self, entries):
        return self._worker.original_checks_failed(entries, self._config)

    def integrate(self, selected, base):
        from . import hosted_batches
        worker = self._worker
        entries = worker.integrate(selected, base, exact_pull_requests=True)
        if not entries: return hosted_batches.Candidate(entries)
        return hosted_batches.Candidate(entries, worker.head(), worker.alone)

    def stage(self, entries, head, alone):
        worker, base = self._worker, self._base
        worker.reset(head)
        worker.alone = alone
        worker.required_isolation = worker.entry_isolation(entries)
        selected = check_landing(worker.queue.main_checkout, self._config, isolation_data(worker.checkout, head),
                                 lambda: worker.changed(base, head))
        for lane, requirement in selected.items():
            worker.required_isolation[lane] = isolation.resolve(lane, worker.required_isolation.get(lane), requirement)
        if worker.required_isolation: worker.start_project = None
        return bool(worker.required_isolation)

    def reuse_local_pass(self, head, executions):
        self._worker.gate_executions = executions
        return self._isolated(head)

    def _isolated(self, head):
        worker = self._worker
        return all(worker.isolated_pass(lane, requirement, head)
                   for lane, requirement in worker.required_isolation.items())

    def begin(self, entries, head, base):
        worker = self._worker
        worker.gating = tuple(entry["id"] for entry in entries)
        worker.queue.mark(entries, TESTING)
        self._round_name = f"{time.strftime('%Y%m%d-%H%M%S')}-{head[:8]}"
        worker.begun(self._round_name, head, base, entries)

    def gate(self, head):
        from . import hosted_batches
        found = hosted_batches.LocalGate
        worker, config = self._worker, self._config
        worker.load_project()
        worker.toolkit()
        worker.pin()
        worker.reset(head)
        result, log = worker.gate(lanes_of(config), self._round_name, quick=quick_lanes(config, code=True))
        if result == WITHDRAWN: return found("withdrawn")
        if result in NO_VERDICT: return found("no verdict", log)
        if result: return found("failed", log)
        if not config.get("queue", {}).get("hookCoveredBy"):
            status, log = worker.pre_push(head, bool(worker.required_isolation))
            if status in NO_VERDICT: return found("no verdict", log, hook=True)
            if status: return found("failed", log, hook=True)
        if worker.head() != head or not self._isolated(head): return found("unverified")
        return found("passed", measured=worker.measured, executions=worker.gate_executions)

    def record_evidence(self, entries, checks, number, log, status):
        queue = self._worker.queue
        for entry in entries:
            current = queue.read(entry["id"]) or {}
            logs = [item for item in current.get("logs", []) if item.get("path") != str(log)]
            logs.append({"lane": "hosted", "path": str(log), "status": status})
            queue.record(entry, candidateChecks=checks, batchPullRequest=number, logs=logs)

    def forget_evidence(self, entries):
        self._worker.queue.drop_field(entries, "candidateChecks")
        self._worker.queue.drop_field(entries, "batchPullRequest")

    def waiting(self, words):
        self._worker.queue.note(lambda state: state.update(waiting=words, waitingSince=time.time()))


class Trial(Worker):
    """qk land's trial integration of a new entry (trial): the worker's own integrate, pick and conflict
    resolution, so that the trial and the round cannot disagree on what conflicts, in a scratch checkout, settling,
    recording and saying nothing."""
    def __init__(self, queue, checkout):
        super().__init__(queue)
        self.checkout = checkout
        self.outcomes = {}  # (state, why) of each entry integrate left out, by its ID
        self.notes = {}  # what integrate noted of each entry it put on top, by its ID

    def say(self, words):
        pass

    def left_out(self, entry, state, **fields):
        self.outcomes[entry["id"]] = (state, fields.get("why"))

    def noted(self, entry, **fields):
        self.notes[entry["id"]] = fields

    def hunks_of(self, conflicted):
        return conflict_hunks(self.checkout, conflicted)


def conflict_ahead(commit, touching, files):
    """Why commit did not apply when it conflicts with touching, entries ahead of it, and not with origin/main."""
    return (f"{commit[:12]} conflicts with {', '.join(touching)}, ahead of it, not with origin/main, in {files}: "
            f"once {'they land' if len(touching) > 1 else 'it lands'}, rebase onto origin/main and add it again")


def conflict_hunks(checkout, conflicted):
    """Each conflict block Git left in the files of conflicted in checkout, as `PATH:FIRST-LAST`, the lines of the
    picked commit's own version of the file that the block holds (`PATH:N` for one line, `PATH before line N` where
    the commit's side is empty), so that a refused author knows which hunks to resolve without replaying the queue
    (historical issue 302). A file in conflict with no block, as a deletion leaves, gives none."""
    hunks = []
    for path in conflicted:
        try: lines = (Path(checkout) / path).read_text(errors="replace").splitlines()
        except OSError: continue
        # line is the next line of the commit's version; side, which part of a block a line is in, or None outside.
        line, side, first = 1, None, None
        for content in lines:
            if side is None and content.startswith("<<<<<<< "): side = "ours"
            elif side in ("ours", "base") and content.startswith("||||||| "): side = "base"
            elif side in ("ours", "base") and content == "=======": side, first = "theirs", line
            elif side == "theirs" and content.startswith(">>>>>>> "):
                last = line - 1
                hunks.append(f"{path}:{first}" if last == first else f"{path}:{first}-{last}" if last > first
                             else f"{path} before line {first}")
                side = None
            elif side in (None, "theirs"): line += 1
    return hunks


def commit_identities(entry, commit):
    """The IDs that name entry's commit commit: its own, and for a replayed entry (add's replays) the commit of the
    branch it was replayed from (sources), which a branch built on the same one still holds."""
    return {commit, entry.get("sources", {}).get(commit, commit)}


def held_by(entry):
    """Every ID that names one of entry's commits."""
    return set().union(*(commit_identities(entry, commit) for commit in entry["commits"]))


def holds_all(entry, other):
    """Whether entry holds every commit of other."""
    held = held_by(entry)
    return all(commit_identities(other, commit) & held for commit in other["commits"])


def built_on(entry, waiting):
    """{ID: entry's commits it holds of that entry} for each of waiting, the entries queued before it, that entry is
    built on: it holds a commit that entry brought to the queue, and commits beyond what that entry holds. A commit an
    entry itself took from one queued earlier still (its heldFrom) is not one it brought, so that a piece queued again
    with a fix does not depend on the later pieces that still hold its old commits. lost says what follows."""
    found = {}
    for other in waiting:
        theirs = held_by(other)
        shared = [commit for commit in entry["commits"] if commit_identities(entry, commit) & theirs]
        if not shared or len(shared) == len(entry["commits"]): continue
        taken = set().union(*(commit_identities(other, commit)
                              for commits in other.get("heldFrom", {}).values() for commit in commits))
        if any(not commit_identities(entry, commit) & taken for commit in shared): found[other["id"]] = shared
    return found


def trial(queue, entry, ahead, base):
    """What a round would make of entry now: the worker's integrate (Trial) of ahead, the waiting entries ahead of it
    in round_order, and then entry, onto base, origin/main, in a scratch worktree of the repository outside every
    checkout, which goes when it ends. A dict: why, why entry does not apply, or None when
    it applies or main holds it already; against, the entries ahead that went on top; left, those ahead that a round
    would itself leave out, with why; touching, those of against that change a file in conflict; kept, the
    conflicts of entry that a round would settle; waits, the entries ahead it conflicts with alone, not
    with origin/main (Worker.conflict); hunks, its conflict blocks (conflict_hunks)."""
    with scratch(queue, base, "trial") as path:
        worker = Trial(queue, path)
        applied = worker.integrate([*ahead, entry], base)
        state, why = worker.outcomes.get(entry["id"], (None, None))
        why = why if state == CONFLICT else None
        against = [other for other in applied if other["id"] != entry["id"]]
        touching = []
        if why:
            conflicted = set(getattr(worker, "conflicted", ()))
            for other in (other for other in against if not holds_all(entry, other)):
                changed = git_paths(path, "diff", "--name-only", "--no-renames", f"{other['commits'][0]}^", other["tip"])
                if conflicted & set(changed): touching.append(other["id"])
        waits = list(getattr(worker, "only_ahead", ())) if why else []
        # origin/main has changed the files in conflict as well, as after one entry ahead of several landed: whether
        # the conflict is with it, which no wait ends, is what the entry alone on it says (vocaro/queuekeeper#440).
        maybe = getattr(worker, "maybe_ahead", None) if why else None
        if maybe:
            alone = Trial(queue, path)
            alone.integrate([{**entry, "heldFrom": {}}], base)
            state, why_alone = alone.outcomes.get(entry["id"], (None, None))
            if state is None: why, waits = conflict_ahead(*maybe), maybe[1]
            elif state == CONFLICT: why, touching, worker.hunks = why_alone, [], getattr(alone, "hunks", ())
        return {"why": why, "against": [other["id"] for other in against], "touching": touching,
                "waits": waits,
                "hunks": list(getattr(worker, "hunks", ())) if why else [],
                "left": {other["id"]: worker.outcomes[other["id"]][1] for other in ahead
                         if other["id"] in worker.outcomes},
                "kept": worker.notes.get(entry["id"], {}).get("kept", [])}


@contextlib.contextmanager
def scratch(queue, base, kind):
    """A detached worktree of the repository at base, locked with TRIAL_REASON so that no sweep takes it, in a
    folder of its own outside every checkout, which goes when the block ends. Its record
    names this process as its maker, so that `qk queue reclaim` and the next worker can remove one a killed process
    left, and only such a one (worktree_ownership, vocaro/queuekeeper#138)."""
    with worktree_ownership.scratch(queue.root, base, kind, TRIAL_REASON, queue.main_checkout.name,
                                    git=functools.partial(git, hooks=False)) as path:
        yield path


def reclaim_scratch(queue, say):
    """Remove the scratch worktrees whose makers have ended, as a worker does when it starts, saying what it removed
    and what it keeps for a reason other than a maker that still runs. A failure changes nothing and stops nothing."""
    try: results = worktree_ownership.reclaim(queue.root, quiet_running=True)
    except Exception as error:  # noqa: BLE001 -- what only tidies up never stops a worker
        say(f"could not look for scratch worktrees left behind: {error}")
        return []
    for result in results: say(f"scratch worktree {worktree_ownership.words(result)}")
    return results


def reclaim_branches(queue, say):
    """Delete each local branch the queue proves landed, as `qk queue reclaim` does and a worker does when it starts,
    by origin/main as last fetched (a stale one only keeps more), saying what it deleted. A branch some worktree has
    checked out stays, unsaid: it goes at a later start, once that worktree is gone or detached
    (vocaro/queuekeeper#311). A failure changes nothing and stops nothing."""
    try: results = landed_cleanup.branches(queue.root, queue.all(), emit=queue.emit)
    except Exception as error:  # noqa: BLE001 -- what only tidies up never stops a worker
        say(f"could not look for landed branches left behind: {error}")
        return []
    deleted = [result for result in results if result["outcome"] == landed_cleanup.DELETED]
    for result in deleted: say(landed_cleanup.branch_words(result))
    return deleted


def gone_checkouts(root, dry_run):
    """The registrations of root's repository that a merge queue's checkout or copy of the toolkit left locked when
    its folder went (worktree_ownership.forget_gone), forgotten unless dry_run. A queue in a temporary folder left
    such a copy in the shared toolkit checkout (vocaro/queuekeeper#356)."""
    return worktree_ownership.forget_gone(root, QUEUE_REASONS, dry_run=dry_run)


def reclaim(root, dry_run=False, as_json=False, out=print):
    """`qk queue reclaim`: recover the scratch worktrees whose makers have ended, and list those made before records
    were kept, which nothing removes; forget the registrations a queue's checkout or copy of the toolkit left when its
    folder went (gone_checkouts); delete each local branch the queue proves landed, and list the linked
    worktrees that hold only landed work, removing none (landed_cleanup). 0 when no scratch worktree is kept but for
    a maker that still runs, 1 otherwise: a branch or worktree kept is a report, not a failure."""
    results = worktree_ownership.reclaim(root, dry_run=dry_run)
    older = worktree_ownership.legacy(root)
    gone = gone_checkouts(root, dry_run)
    queue = Queue(root)
    try: fetch_main(root, say=lambda words: print(f"queue: {words}", file=sys.stderr))
    except Exception as error:  # noqa: BLE001 -- a stale origin/main only keeps more
        print(f"queue: could not fetch origin/main, so what it lacks as last fetched is kept: {error}", file=sys.stderr)
    entries = queue.all()
    branches = landed_cleanup.branches(root, entries, dry_run=dry_run, emit=queue.emit)
    trees = landed_cleanup.worktrees(root, entries)
    if as_json:
        out(json.dumps({"schemaVersion": 1, "dryRun": dry_run, "records": results, "legacy": older,
                        "gone": gone, "branches": branches, "worktrees": trees}, default=str))
    else:
        for result in results:
            out(("would be " if dry_run and result["outcome"] != worktree_ownership.KEPT else "")
                + worktree_ownership.words(result))
        for each in older: out(f"legacy {each['path']}: {each['why']}")
        for each in gone:
            out(("would be " if dry_run and each["outcome"] != worktree_ownership.KEPT else "")
                + f"{each['outcome']} {each['path']} ({each['reason']}): {each['why']}")
        if not results and not older: out("no scratch worktree is left behind")
        for result in branches: out(landed_cleanup.branch_words(result, dry_run))
        for row in trees: out(landed_cleanup.worktree_words(row))
    needs = [result for result in results
             if result["outcome"] == worktree_ownership.KEPT and result.get("maker") != "running"]
    needs += [each for each in gone if each["outcome"] == worktree_ownership.KEPT]
    return 1 if needs or older else 0


def linear(queue, root, tip, conflicts=None, sources=None):
    """The commit that tip's own commits, replayed in order onto origin/main, make, or None when they cannot be:
    a merge in origin/main..tip brings in work of its own (landing_proofs.own_merges), as a merge of another branch does, or a
    commit conflicts. The merges are refreshes of the branch from main, as the desktop app's sync makes, which a
    queue must not put on main; the branch and its worktree are left as they are. A commit origin/main holds as an
    equal patch is left out before the replay, as `git rebase` leaves it out (already_landed, vocaro/queuekeeper#352),
    and one whose replay comes out empty is passed over, as a round's pick does. When
    conflicts is a list and a commit conflicts, it is given (commit, subject, files, hunks) for that commit, so that
    a refusal can name what conflicts (vocaro/queuekeeper#466). When sources is a dict, it is given {replayed commit:
    the commit of tip it replays}, by which an entry's commits are still known (commit_identities)."""
    if landing_proofs.own_merges(lambda *words: git(root, *words), MAIN, tip) != []: return None
    own = text(root, "rev-list", "--reverse", "--no-merges", "--cherry-pick", "--right-only", f"{MAIN}...{tip}").split()
    with scratch(queue, text(root, "rev-parse", MAIN), "linear") as path:
        for commit in own:
            if git(path, "cherry-pick", commit, hooks=False).returncode == 0:
                if sources is not None: sources[text(path, "rev-parse", "HEAD")] = commit
                continue
            files = git_paths(path, "diff", "--name-only", "--diff-filter=U")
            if files or git(path, "status", "--porcelain").stdout.strip():
                if conflicts is not None:
                    conflicts.append((commit, text(root, "log", "-1", "--format=%s", commit), files,
                                      conflict_hunks(path, files)))
                git(path, "cherry-pick", "--abort", hooks=False)
                return None
            git(path, "cherry-pick", "--skip", hooks=False, check=True)
        return text(path, "rev-parse", "HEAD")


def already_landed(root, tip):
    """The commits of tip that origin/main lacks by ID but holds as an equal patch, oldest first: what `git rebase` and
    `git log --cherry-pick --right-only origin/main...TIP` leave out. A branch kept after its landing holds them, as the
    queue's replay gave its commits new IDs, and replayed again one can conflict with a later landed commit's change to
    the same lines, though it is already on main (vocaro/queuekeeper#352). A commit the queue landed by settling a
    conflict has another patch, so it is not among them, and is refused as a conflict as before. Merges are left out."""
    own = text(root, "rev-list", "--reverse", "--no-merges", f"{MAIN}..{tip}").split()
    if not own: return []
    kept = set(text(root, "rev-list", "--no-merges", "--cherry-pick", "--right-only", f"{MAIN}...{tip}").split())
    return [commit for commit in own if commit not in kept]


def landed_refusal(tip, landed, commits, reference):
    """Why qk land queues nothing for a branch holding commits origin/main already has as equal patches (landed) whose
    other commits, replayed onto origin/main without them, conflict: the rebase that moves those commits alone, so that
    the conflict left to settle is the branch's own (vocaro/queuekeeper#352). When the landed commits are the branch's
    oldest, as for a branch kept after its landing, `--onto` names the newest of them; otherwise a plain rebase, which
    leaves them out wherever they are."""
    named = [] if reference == "HEAD" else [reference]
    command = (["git", "rebase", "--onto", "origin/main", landed[-1], *named] if commits[:len(landed)] == landed
               else ["git", "rebase", "origin/main", *named])
    many = len(landed) > 1
    words = (f"{tip[:12]} is not queued: {', '.join(commit[:12] for commit in landed)} "
             f"{'are commits' if many else 'is a commit'} origin/main already holds as an equal patch under another ID, "
             f"which the queue leaves out, and the branch's other commits, replayed onto origin/main without "
             f"{'them' if many else 'it'}, conflict with it. Move them alone onto origin/main with "
             f"`{shlex.join(command)}`, settle the conflict, and land it again")
    return Refused(words, recovery=recovery.advice("already-landed", "session", True, "rebase", words, [command]))


# How many commits a refused merge's message lists; the rest it only counts.
MERGED_IN_LISTED = 10


def conflict_refusal(tip, conflict, reference):
    """Why qk land queues nothing for a branch whose own commits, replayed onto origin/main, conflict with it, though
    its merges bring in no work of their own (a refresh from main): the commit, the files and lines in conflict, and
    the rebase that settles it, as for a branch with no merge (vocaro/queuekeeper#466)."""
    commit, subject, files, hunks = conflict
    command = ["git", "rebase", "origin/main"] + ([] if reference == "HEAD" else [reference])
    where = f" in {', '.join(files)}" if files else ""
    lines = f" (its lines in conflict: {', '.join(hunks)})" if hunks else ""
    words = (f"{tip[:12]} is not queued: its own commit {commit[:12]} {subject} conflicts with origin/main{where}"
             f"{lines}, as replayed onto it without the branch's merges of main. Settle it with "
             f"`{shlex.join(command)}`, which puts the branch's own commits on origin/main, and land it again")
    return Refused(words, recovery=recovery.advice("conflict", "session", True, "rebase", words, [command]))


def merge_refusal(root, merges, tip):
    """Why qk land queues nothing for a branch with merges, which linear could not replay. A merge that brings in
    commits origin/main lacks is another branch's work, which rebasing the branch's own commits would drop, so the
    refusal names those commits and the two ways to carry them. Any other merge, as one
    whose replay conflicts, has only the branch's own commits to move."""
    read = lambda *words: git(root, *words)
    bringing = landing_proofs.own_merges(read, MAIN, tip)
    commits = landing_proofs.brought_in(read, MAIN, bringing) if bringing else None
    if not commits:
        return (f"{merges[0][:12]} is a merge, which a queue would have to put on main: rebase the branch's own "
                "commits onto origin/main and add it again")
    many = len(bringing) > 1
    listed = "; ".join(f"{commit[:12]} {subject}" for commit, subject in commits[:MERGED_IN_LISTED])
    if len(commits) > MERGED_IN_LISTED: listed += f"; and {len(commits) - MERGED_IN_LISTED} more not listed here"
    them = "them" if many else "it"
    return (f"{', '.join(merge[:12] for merge in bringing)} "
            f"{'are merges that bring' if many else 'is a merge that brings'} in {len(commits)} "
            f"commit{'' if len(commits) == 1 else 's'} origin/main lacks: {listed}. A queue would have to put {them} on "
            f"main: take {them} off the branch and cherry-pick those commits onto it, or wait until their own branch "
            "lands and merge origin/main, and add the branch again")


def tried(found, base, front, elapsed):
    """What qk land says of a trial that let its entry through, line by line."""
    after = f" after {', '.join(found['against'])}" if found["against"] else ""
    lines = [f"checked in {elapsed:.1f}s: it applies onto origin/main at {base[:12]}{after}"
             + (", alone, as --front tests it" if front else "") + ", as a round would integrate it now"]
    lines += [f"a round would settle {kept}" for kept in found["kept"]]
    lines += [f"left out of the check, as a round would leave it: {identifier}, {why}"
              for identifier, why in found["left"].items()]
    return lines


def refusal(tip, found, base, root):
    """Why qk land queues nothing: the trial's conflict, with what it was checked against, its hunks, and the command
    that waits for the entries ahead that change the files in conflict."""
    checked_ = f"origin/main at {base[:12]}" + (f" and, in order, {', '.join(found['against'])}" if found["against"]
                                                else "")
    words = f"{tip[:12]} is not queued: {found['why']}. Checked against {checked_}"
    if found["touching"]:
        many = len(found["touching"]) > 1
        words += f"; {', '.join(found['touching'])} change{'' if many else 's'} the files in conflict"
    if found["left"]:
        words += f"; left out, as a round would leave {'them' if len(found['left']) > 1 else 'it'}: " + \
            ", ".join(found["left"])
    if found["hunks"]:
        words += f"; its lines in conflict: {', '.join(found['hunks'])}"
    words += (". An entry ahead that comes back may let it apply: `qk queue status` says, and `qk land` again "
              "checks again")
    if found["touching"]:
        many = len(found["touching"]) > 1
        words += (f". To be told when {'they leave' if many else 'it leaves'} the queue, run as a background command: "
                  f"{qk_said(['queue', 'wait', *found['touching']], root, anywhere=True)}, which says "
                  f"whether {'they all' if many else 'it'} landed, so rebase, or came back, so `qk land` may apply it "
                  "as it is" + (f"; `qk land --wait` waits for {'them' if many else 'it'} itself and checks again"
                                + (" as each settles" if many else "") if found["waits"] else ""))
    return words


# Under the queue's directory: {pull request number: the head qk land --pr last refused}, so that a scan does not try a
# refused pull request again until it is pushed (queue_labeled).
REFUSED_PULL_REQUESTS = "pull-requests-refused.json"
# The queuekeeper/gate status each journaled change of a pull request's entry posts (Queue.pull_request_status);
# entries.testing posts pending as well.
PULL_REQUEST_STATUSES = {"entry.queued": ("pending", "queued for the merge queue"),
                         "entry.landed": ("success", "landed on main"),
                         "entry.failed": ("failure", "the merge queue sent it back"),
                         "entry.conflict": ("failure", "the merge queue sent it back as a conflict"),
                         "entry.removed": ("error", "taken out of the merge queue")}


def scan_labeled(root, start_project=None):
    """queue_labeled for a worker, whose own run it never stops: a failure is said and passed over."""
    try: queue_labeled(root, say=lambda words: print(f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True),
                       start_project=start_project)
    except Exception as error:  # noqa: BLE001 -- looking for labeled pull requests never stops the worker
        print(f"queue: could not look for labeled pull requests: {error}", flush=True)


def look_at_pull_requests(root, start_project=None):
    """The queue launcher's look at a project's pull requests, every two minutes: a pull-request-queue project queues
    those labeled (scan_labeled); a pull-request project, which has no queue, checks each whose head has no status yet
    (pull_requests.check_open, vocaro/queuekeeper#396), holding the worker's lock meanwhile, so that the next look
    waits for it. Any other project asks GitHub nothing. Never stops the launcher."""
    try: config = isolation_data(root, MAIN)
    except (ValueError, OSError, subprocess.SubprocessError): return
    if config.get("integration") == PULL_REQUEST_QUEUE: return scan_labeled(root, start_project)
    if config.get("integration") != "pull-request": return
    from . import pull_requests
    try:
        configuration.pull_request_settings(config.get("pullRequests", {}))
        lanes = configuration.check_lanes(config)
        if not set(lanes) <= set(config.get("lanes", {})): return
        pull_requests.check_open(root, lanes, say=lambda words: print(
            f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True), start_project=start_project)
    except Exception as error:  # noqa: BLE001 -- checking pull requests never stops the launcher
        print(f"queue: could not check open pull requests: {error}", flush=True)


def queue_labeled(root, say=print, quiet=True, *, start_project=None):
    """In a pull-request-queue project, queue each open pull request on main that carries the queue's label and has
    no entry at its head yet, waiting, landed, failed or in conflict (vocaro/queuekeeper#376): the label is then the
    person's only step. An entry removed at that head does not count, so a label taken off and put back queues it
    again, and taking it off is how a person stops it. A pull request refused at a head, as one holding a merge is, is
    not tried again until its head moves, but one whose label does not approve its head (pull_requests.NotApproved) is
    looked at each time, as the label put back approves it, and said once. Other projects ask GitHub nothing. 0, or 1 when gh could not list them.
    quiet leaves out a project that is not pull-request-queue and a scan that queued nothing."""
    from . import pull_requests
    # origin/main as last fetched says whether to ask GitHub at all, so that no other project's look reaches out.
    try: config = isolation_data(root, MAIN)
    except (ValueError, OSError, subprocess.SubprocessError): config = {}
    if config.get("integration") == PULL_REQUEST_QUEUE:
        try: config = isolation_data(root, MAIN) if fetch_main(root, say=lambda words: None) else {}
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            if not quiet: say(f"cannot read origin/main's queuekeeper.json: {error}")
            return 1
    if config.get("integration") != PULL_REQUEST_QUEUE:
        if not quiet: say(f"{config.get('name', 'this project')} does not land pull requests through the queue "
                          f"(\"integration\": \"{PULL_REQUEST_QUEUE}\"), so nothing is asked of GitHub")
        return 0
    configuration.pull_request_settings(config.get("pullRequests", {}))
    label = configuration.queue_label(config)
    try: found = pull_requests.labeled(root, label)
    except ValueError as error:
        say(f"could not look for pull requests labeled {label}: {error}")
        return 1
    queue = Queue(root)
    refused_file = queue.directory / REFUSED_PULL_REQUESTS
    try: refused = json.loads(refused_file.read_text())
    except (OSError, ValueError): refused = {}
    if not isinstance(refused, dict): refused = {}
    # Each refusal as {"head", "why"}; an older file kept the head alone.
    refused = {number: value if isinstance(value, dict) else {"head": value, "why": None}
               for number, value in refused.items() if isinstance(value, (dict, str))}
    skipped, unapproved = [], []
    held = {(entry.get("branch"), entry.get("tip")) for entry in queue.all() if entry.get("state") != REMOVED}
    queued = blocked = 0
    for request in found:
        number, head = request["number"], request["head"]
        if (f"pull/{number}", head) in held: continue
        before = refused.get(str(number), {})
        if before.get("head") == head and not before.get("unapproved"):
            skipped.append(f"#{number}" + (f" ({refused[str(number)]['why']})" if refused[str(number)].get("why") else ""))
            continue
        try:
            request = pull_requests.for_queue(root, number, label)
            identifier = add(root, request["head"], quiet_wait=True, pull_request=request, start_project=start_project)
        except pull_requests.NotApproved as error:
            why = str(error)
            unapproved.append(why)
            known = before if before.get("head") == head else {}
            # A look GitHub did not answer takes back nothing said of this head, and is itself said once.
            if error.unsure and known: continue
            told = known.get("why") == why
            posted = error.unsure or told and known.get("posted", False)
            if not posted:
                with contextlib.suppress(Exception):
                    posted = pull_requests.post(root, head, "gate", "error", f"not queued: {why}",
                                                say=(lambda words: None) if told else say)
            refused[str(number)] = {"head": head, "why": why, "unapproved": True, "posted": bool(posted)}
            if told: continue
            say(f"pull request {number}, labeled {label}, was not queued at {head[:12]}: {why}")
            continue
        except (ValueError, subprocess.SubprocessError, OSError) as error:
            if isinstance(error, (isolation.Invalid, isolation.Unavailable)): blocked = error.status
            refused[str(number)] = {"head": head, "why": str(error).split(":")[0][:120]}
            skipped.append(f"#{number}")
            with contextlib.suppress(Exception):
                pull_requests.post(root, head, "gate", "error", f"not queued: {error}", say=say)
            say(f"pull request {number}, labeled {label}, was not queued at {head[:12]}: {error}")
            continue
        refused.pop(str(number), None)
        if identifier:
            queued += 1
            say(f"queued pull request {number}, labeled {label}, at {head[:12]} as {identifier}")
    # What is refused stays refused only while its pull request is still labeled at that head.
    current = {str(request["number"]): request["head"] for request in found}
    refused = {number: value for number, value in refused.items() if current.get(number) == value["head"]}
    with contextlib.suppress(OSError): refused_file.write_text(json.dumps(refused))
    if not queued and not quiet:
        say(f"no pull request labeled {label} is waiting to be queued"
            + (f"; skipped until pushed again: {', '.join(skipped)}" if skipped else "")
            + "".join(f"; {why}" for why in unapproved))
    return blocked


def run(root, *, if_waiting=False, start_project=None):
    """Be the repository's worker until nothing waits. A second worker exits at once. Anything
    unexpected holds the queue, with every entry still waiting, rather than guessing at a verdict; the hold's
    reason says whom it is for (worded). A cause that clears by itself, a remote out of reach past its backoff,
    runs the round again after each of CLEARING_WAITS first, this process staying the worker through the wait,
    and holds for a session only when the last try fails too."""
    # Its gate lanes inherit its signal dispositions, which must not depend on whether `qk land` ran as `&`.
    processes.default_background_signals()
    from . import hosted_batches
    queue = Queue(root)
    progress, tries, lock = carried(), 0, kept_lock()
    while True:
        with queue.worker(lock) as free, contextlib.ExitStack() as observation:
            lock = None
            if not free: return 0
            postflight.recover(queue.directory, queue.main_checkout, environment())
            # The launcher's look, every two minutes, is when a label a person added is noticed (queue_labeled).
            if if_waiting and not queue.held(): look_at_pull_requests(root, start_project)
            if if_waiting and (queue.held() or (not queue.waiting() and not hosted_batches.active(queue))): return 0
            if queue.waiting() or hosted_batches.active(queue):
                identity = landing_identity(root)
                observation.enter_context(advertise_landing(identity))
                # A submission can end before the worker starts. Check again once the worker is visible.
                concurrent_landing(identity)
            # A gate its worker's crash left running holds a slot and admission this worker needs.
            remote.stop_dead_dispatches()
            # And a scratch worktree a killed `qk land` or worker left, once its record proves its maker gone.
            reclaim_scratch(queue, lambda words: print(f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True))
            # And each branch the queue proves landed that no worktree holds any longer (vocaro/queuekeeper#311).
            reclaim_branches(queue, lambda words: print(f"queue: {time.strftime('%H:%M:%S')} {words}", flush=True))
            # Whatever a worker that died left testing was never pushed. What it left passed is pushed first,
            # and a push that had gone through lands it then, as a push of what main already has.
            queue.mark([entry for entry in queue.all() if entry["state"] == TESTING], QUEUED)
            # Nor is its account of its round this worker's (ROUND_FILE).
            with contextlib.suppress(OSError): queue.round_file.unlink()
            worker = Worker(queue, progress)
            worker.start_project, start_project = start_project, None
            progress = None
            try:
                with processes.forwarding_signals():
                    worker.drain()
                    worker.full_run()
                    worker.load_project()
                    worker.catch_up()
                    # A pull request labeled while this worker ran is this worker's to take as well (queue_labeled),
                    # looked for while it still holds the lock, so that `qk queue status` never reads no worker then.
                    if not queue.held(): scan_labeled(root)
            except NoLocalNetwork as lost:
                # Holding nothing: the next `qk land`, `qk queue wait` or `qk queue resume` starts a worker of its
                # session's, and a hold would wait for a session to resume it instead.
                queue.mark([entry for entry in queue.all() if entry["state"] == TESTING], QUEUED)
                worker.say(f"exits, holding nothing, since this worker cannot reach another Mac: {lost}; the next "
                           "`qk land`, `qk queue wait` or `qk queue resume` from a live session starts another")
                return 0
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                queue.mark([entry for entry in queue.all() if entry["state"] == TESTING], QUEUED)
                if worker.rounds: tries = 0  # a round that went through since the last try starts the count again
                kind = error.kind if isinstance(error, Hold) else SESSION
                if kind == CLEARS and tries < len(CLEARING_WAITS):
                    delay = CLEARING_WAITS[tries]
                    tries += 1
                    worker.say(f"{error}: a cause that clears by itself, so the round runs again in {delay}s, "
                               f"try {tries} of {len(CLEARING_WAITS)}")
                    progress = worker.progress()
                    queue.note(lambda state: state.update(
                        waiting=f"the round to run again after {delay}s, since {error}", waitingSince=time.time()))
                    pause(delay)
                    continue
                cause = f"{error}{passed_push(queue)}"
                if kind == CLEARS:
                    kind = SESSION
                    cause = (f"{error}, after {tries} more tr{'y' if tries == 1 else 'ies'} of the round over "
                             f"{sum(CLEARING_WAITS[:tries])}s did not clear it{passed_push(queue)}")
                queue.hold(worded(kind, cause))
                if isinstance(error, (isolation.Invalid, isolation.Unavailable)): return error.status
                return 1
        # An entry added after the last look, while its adder found this worker running, is this
        # worker's to take: its adder's own worker has already exited.
        if queue.held() or (not queue.waiting() and not hosted_batches.active(queue)): return 0


def journal(root, as_json=False, since=None, kinds=(), following=False, out=print):
    """`qk queue events`: the journal's events (events), oldest first, as a line of words each or, with
    as_json, as the journal's own lines; then, when following, each new one as it is written, until interrupted."""
    queue, since, shown = Queue(root), since.timestamp() if since else None, set()
    def show(event):
        shown.add(event.get("id"))
        out(json.dumps(event) if as_json else events.words(event), flush=True)
    for event in events.read(queue.directory, since, kinds): show(event)
    if following:
        with contextlib.suppress(KeyboardInterrupt):
            # From the journal's start, less what is shown, so that nothing written since the reading is missed.
            for event in events.follow(queue.directory, kinds, whole=True):
                if event.get("id") not in shown and events.wanted(event, since): show(event)
    return 0


def estimates_report(root, as_json=False, since=None):
    """`qk queue estimates`: how the landing estimates the journal holds (journal_estimates) fared against the landings
    it holds (landing_estimate.compare), in words or as JSON (vocaro/queuekeeper#467)."""
    queue = Queue(root)
    found = events.read(queue.directory, kinds=(landing_estimate.ESTIMATE, "entry.landed"))
    if since is not None:
        early = {event["entry"] for event in found if landing_estimate.shown(event) and event["time"] < since.timestamp()}
        found = [event for event in found if event.get("entry") not in early]
    result = landing_estimate.compare(found)
    if as_json: print(json.dumps({"schemaVersion": 1, **result}, indent=2))
    else:
        for line in landing_estimate.compare_words(result): print(line)
    return 0


def passed_push(queue):
    """What a hold keeps of a batch that passed, for its reason: the push it waits for, and a push whose answer
    never came (publication-unverified)."""
    marked = next((entry for entry in queue.waiting() if entry.get("publishing")), None)
    unverified = f"; {unverified_said(marked['publishing'])}" if marked else ""
    passed = [entry for entry in queue.all() if entry["state"] == PASSED]
    # The resume's words last, which a hold's reason ends with before whom it is for.
    return unverified + (passed_words(passed) if passed else "")


def unverified_said(marker):
    """Words for a push whose answer never came, by its record (Worker.push's publishing)."""
    heads = ", ".join(attempt["head"][:12] for attempt in marker.get("attempts", []))
    return (f"{PUBLICATION_UNVERIFIED}: pushed as {heads or 'nothing'} without an answer; the worker's next round "
            "fetches origin/main and lands it if main holds that push, or pushes or gates it again if not")


def passed_words(passed):
    """passed_push's words for the entries of a batch that passed."""
    verdict = passed[0]["passed"]
    return (f"; passed {verdict['head'][:12]} on {verdict['base'][:12]} ({len(passed)} "
            f"entr{'y' if len(passed) == 1 else 'ies'}), which the resume pushes without gating again")


def resume(root):
    queue = Queue(root)
    was = queue.held()
    with contextlib.suppress(OSError): queue.hold_file.unlink()
    if was: queue.emit("queue.resumed", was=was)
    postflight.recover(queue.directory, queue.main_checkout, environment())
    queue.start()
    print(f"{len(queue.waiting())} waiting; worker {'running' if queue.working() else 'not needed'}")
    return 0


def close(root, why, by=None, lasting=None, extend=False):
    """`qk queue close --why TEXT [--for DURATION]`: refuse new entries for DURATION, an hour unless it says, for
    maintenance that needs the queue empty, which then waits for `qk queue status --idle` and reopens it
    (vocaro/queuekeeper#32). The closure lapses by itself at its deadline, so that one whose closer is gone does not
    refuse every landing forever (#286); with --extend, its closer renews it for DURATION from now instead. by names
    who closes it, the session and worktree the command ran in unless --by says. A queue already closed stays as it
    was closed, with status 1, so that two sessions do not each think the closure theirs and reopen under the other;
    --extend on a queue that is not closed is status 1 too."""
    seconds = closing_seconds(lasting) if lasting is not None else CLOSE_SECONDS
    queue = Queue(root)
    if extend:
        renewed = queue.extend(seconds)
        if not renewed:
            print("queuekeeper: the queue is not closed, so there is no closure to extend; `qk queue close --why TEXT` "
                  "closes it", file=sys.stderr)
            return 1
        print(f"{closed_words(renewed)}\n{lapse_words(renewed)[0].upper()}{lapse_words(renewed)[1:]}")
        return 0
    if not why or not why.strip(): raise ValueError("qk queue close needs --why TEXT, which each refused `qk land` is told")
    origin = resources.work_origin()
    by = " ".join((by or resources.whence(origin) or "an unnamed session").split())
    already = queue.close(" ".join(why.split()), by, seconds, (origin or {}).get("worktree"))
    if already:
        print(f"queuekeeper: the queue is already {closed_words(already)}; it stays as that closed it, "
              f"{lapse_words(already)}, and one `qk queue reopen` opens it for everyone", file=sys.stderr)
        return 1
    waiting, closure = len(queue.waiting()), queue.closed()
    print(f"{closed_words(closure)}\n{waiting} waiting, which the worker finishes; `qk queue status --idle` exits 0 "
          f"once none is left and no worker runs, or one only waits to move the shared checkout, and `qk queue reopen` takes new entries again. Until then "
          f"{lapse_words(closure)}")
    return 0


def reopen(root):
    """`qk queue reopen`: take new entries again. It touches no hold and starts no worker. Any session may run it,
    and should once the session that closed the queue is gone."""
    was = Queue(root).reopen()
    if not was: print("the queue was not closed")
    elif was["until"] <= time.time():
        print(f"the queue was not closed: its closure by {was.get('by')} lapsed at {local_time(was['until'])}")
    else: print(f"reopened: the queue was {closed_words(was)}")
    return 0


def closed_state(root):
    """`qk queue closed --json`'s answer: whether the queue is closed, its closure (Queue.closed) or None, how many
    seconds it has been closed and how many are left before it reopens by itself."""
    queue = Queue(root)
    queue.lapse()
    closure, now = queue.closed(), time.time()
    at = (closure or {}).get("at")
    return {"schemaVersion": 1, "closed": bool(closure), "closure": closure,
            "closedSeconds": round(now - at) if isinstance(at, (int, float)) else None,
            "reopensInSeconds": max(0, round(closure["until"] - now)) if closure else None}


def closed(root, as_json=False):
    """`qk queue closed`: whether the queue is closed to new entries, and if so by whom, why, for how long so far and
    when it reopens by itself (vocaro/queuekeeper#286). 0 when it is closed and 1 when it is open, so that a script
    can wait with `while qk queue closed; do sleep 30; done`."""
    state = closed_state(root)
    if as_json: print(json.dumps(state, indent=2))
    elif state["closed"]: print(f"{closed_words(state['closure'])}; {lapse_words(state['closure'])}")
    else: print("open: the queue takes new entries")
    return 0 if state["closed"] else 1


def land_arguments(parser):
    parser.add_argument("reference", nargs="?", help="the commit or branch; HEAD by default, and required with --repo")
    parser.add_argument("--pr", type=int, metavar="NUMBER", help="in a pull-request-queue project, the pull request to "
                        "queue, once a person has labeled it: the queue merges it into main with a merge commit")
    parser.add_argument("--repo", help="another project to land in: its path, or its name beside this project")
    parser.add_argument("--wait", action="store_true", help="follow it to its result and print the landed commit: "
                        "0 landed, 1 came back or was refused, as it conflicts with what is ahead of it, 75 held or "
                        "still waiting at the limit. Refused for entries ahead alone, it waits for them and checks "
                        "again as each settles; until that queues it, it is not queued, each line says so, and if the "
                        "wait ends first, at 75 or by a signal, nothing lands it until you run the command again. Once "
                        "the output says `queued ID`, or that ID already holds it, it stays queued without the wait")
    parser.add_argument("--limit", type=float, default=WAIT_LIMIT, metavar="SECONDS")
    parser.add_argument("--detach-landed", action="store_true", help="with --wait, once the branch is proven landed "
                        "and this worktree has it checked out at the landed tip with no change to a tracked file, "
                        "detach this worktree's HEAD without changing a file and delete the branch")
    parser.add_argument("--note", help="what the entry is, for `qk queue status`")
    parser.add_argument("--json", action="store_true", help="write one versioned JSON result, whose `queued` says "
                        "whether the queue took the commit; progress goes to standard error")
    options(parser)


def options(parser):
    """qk land's emergency options, in every repository, which `qk queue add` takes too."""
    parser.add_argument("--front", action="store_true", help="for an emergency, such as an important fix stuck behind "
                        "queued changes: test it next, ahead of everything waiting, as a batch of its own, once a gate "
                        "already running finishes. Again with a commit already queued, it moves that entry, as "
                        "`qk queue front ID` does")
    parser.add_argument("--no-gate", action="store_true", help="for an emergency, such as an important fix held up by "
                        "an unrelated flaky test: land it alone on the project's preflight lanes and "
                        "the pre-push hook, without the gate, and record it as ungated, which the next gate on main "
                        "covers. Needs --why; tell the owner you used it and why. With --front it lands next: ahead "
                        "of a round whose gate waits to start, or once a gate already running finishes")
    parser.add_argument("--alone", action="store_true", help="test it in its own round at its usual place in line; "
                        "hold every path it changes until it settles or is removed")
    parser.add_argument("--why", metavar="TEXT", help="the reason for --front or --no-gate, which --no-gate requires: "
                        "the entry, the log, the landed commit's trailer and `qk queue status` record it")


def add_arguments(parser):
    operations = parser.add_subparsers(dest="operation", required=True)
    adding = operations.add_parser("add", help="queue the commits a ref has and origin/main lacks, and return at once")
    adding.add_argument("reference", nargs="?", default="HEAD")
    adding.add_argument("--note", help="what the entry is, for `qk queue status`")
    adding.add_argument("--json", action="store_true", help="write one versioned JSON submission result")
    options(adding)
    state = operations.add_parser("status", help="say what is waiting, what is running, what came back and, when the "
                                  "queue is held, why and for whom")
    state.add_argument("--json", action="store_true")
    state.add_argument("--idle", action="store_true",
                       help=f"exit 0 only when no entry is queued, testing or passed and no worker runs, or one "
                       f"only waits to move the shared checkout, and {resources.BUSY} otherwise; the lines printed "
                       "are the same")
    doctoring = operations.add_parser("doctor", help="read the queue for the signs that it is stuck rather than testing, "
                                      "such as gates that ran nothing, and say what each means and what heals it; it "
                                      "changes nothing: 0 healthy, 1 with findings")
    doctoring.add_argument("--json", action="store_true")
    healthy = operations.add_parser("health", help="say in one sentence whether the queue is healthy, by its progress, "
                                    "its pace, its Macs, its devices and what came back, and when the entries waiting "
                                    "should land; a sign it cannot read is unknown, never healthy: 0 healthy or quiet, "
                                    "1 needs attention, 3 cannot tell")
    healthy.add_argument("--json", action="store_true")
    placing =operations.add_parser("placement", help="probe current host capacity for a gate lane without queuing it")
    placing.add_argument("lane", nargs="?", help="lane to inspect, on origin/main unless --worktree or --ref says "
                         "otherwise (default: the first configured gate lane)")
    reading = placing.add_mutually_exclusive_group()
    reading.add_argument("--worktree", action="store_true", help="read the lane from this checkout's working tree's "
                         "queuekeeper.json, to check a placement change before it lands")
    reading.add_argument("--ref", metavar="REF", help="read the lane from the queuekeeper.json at REF, such as a branch")
    placing.add_argument("--json", action="store_true")
    following = operations.add_parser("wait", help="follow an entry to its result, or several, such as the entries an "
                                       "qk land conflict names, until none waits: 0 landed, or each did, 1 came back, "
                                       "or one did, 75 held or still waiting at the limit")
    following.add_argument("id", nargs="+")
    following.add_argument("--limit", type=float, default=WAIT_LIMIT, metavar="SECONDS")
    following.add_argument("--json", action="store_true", help="write one versioned JSON result, the entry's for one ID "
                           "and {schemaVersion, entries: [...]} for several; progress goes to standard error")
    logs = operations.add_parser("logs", help="read a bounded portion of an entry's exact log with a continuation cursor")
    logs.add_argument("id", help="entry whose exact recorded logs are read, including settled entries")
    logs.add_argument("--json", action="store_true", help="one JSON chunk with content, artifact and nextCursor")
    logs.add_argument("--offset", type=int, default=0, help="starting byte offset (default: 0); use nextOffset to continue")
    logs.add_argument("--limit", type=int, default=16384, help="maximum bytes per read, 4..1048576 (default: 16384)")
    logs.add_argument("--artifact", help="recorded log kind or full path; full path resolves ambiguous kinds")
    logs.add_argument("--cursor", help="nextCursor from the previous read; detects replaced or truncated logs")
    result = operations.add_parser("result", help="read one entry and its durable result without starting a worker")
    result.add_argument("id", help="entry to look up directly, including old settled entries")
    result.add_argument("--json", action="store_true", help="one versioned result; exit 0 means lookup succeeded, not gate passed")
    told = operations.add_parser("events", help="print the queue's journal, one line for each change of its state: "
                                 "entries queued, testing, landed and sent back, rounds, gates, flaky tests and holds")
    told.add_argument("--json", action="store_true", help="each event as the journal holds it, one JSON object a line")
    told.add_argument("--follow", action="store_true", help="then print each new event as it happens, until interrupted")
    told.add_argument("--since", type=resources.local_time, metavar="WHEN", help="only events from WHEN, an ISO 8601 "
                      "date or time, local unless it names a zone")
    told.add_argument("--kind", action="append", default=[], metavar="KIND", help="only events of KIND, such as "
                      "entry.landed, or of every kind that begins with it when it ends in a dot, such as entry.; "
                      "repeatable")
    estimated = operations.add_parser("estimates", help="compare the landing estimates the journal holds with the "
                                      "landings it holds: the share of entries that landed before an estimate's low "
                                      "end, inside its range and after its high end, and the share unknown, by reason")
    estimated.add_argument("--json", action="store_true", help="the comparison, with a row for each entry, as one JSON "
                           "object")
    estimated.add_argument("--since", type=resources.local_time, metavar="WHEN", help="only entries first estimated "
                           "from WHEN, an ISO 8601 date or time, local unless it names a zone")
    seen = operations.add_parser("activity", help="print what the queue did, newest first, from its journal: each round it "
                                 "tested with its entries and how each ended, its lanes and flaky tests, and each hold, "
                                 "resume and closure")
    seen.add_argument("--json", action="store_true", help="the core's judgments as one versioned JSON object")
    seen.add_argument("--rounds", type=int, default=60, metavar="N", help="the last N rounds (default: 60)")
    reading_log = operations.add_parser("log-summary", help="say how a queue log's run ended and which tests failed in it, or "
                                        "with no NAME how each recent log's run ended")
    reading_log.add_argument("name", nargs="?", help="a log's file name, as `qk queue activity` or `qk queue logs` gives it")
    reading_log.add_argument("--json", action="store_true", help="the core's judgments as one versioned JSON object")
    history = operations.add_parser("trends", help="print the journal's period figures and timing baselines, with no dashboard")
    history.add_argument("--json", action="store_true", help="the core's judgments as one versioned JSON object")
    history.add_argument("--days", type=int, choices=(7, 30), default=7, help="local calendar days to compare with the "
                         "same period before, today included (default: 7)")
    removing = operations.add_parser("remove", help="take an entry out; a gate testing it stops within "
                                   "seconds on whichever Mac runs it, and the rest of its batch gates again")
    removing.add_argument("id")
    removing.add_argument("--why", metavar="TEXT", help="the reason, which the entry's `queue result`, `queue wait`, "
                          "`queue inbox` and recovery say to the session that submitted it")
    fronting = operations.add_parser("front", help="for an emergency, such as an important fix stuck behind queued "
                                     "changes: move an entry already queued to the front, so that it is tested next, "
                                     "as a batch of its own, once a gate already running finishes. It still gets its "
                                     "full gate: 0 moved, 1 refused, as it is testing or settled",
                                     description="Move an entry already queued to the front of the queue, as `qk land "
                                     "--front` does for a commit already queued. For emergencies only, such as an "
                                     "important fix stuck behind queued changes, never routine. A gate already running "
                                     "finishes first; then the entry is tested next, as a batch of its own, ahead of "
                                     "everything waiting but an older entry put first. It still gets its full gate, "
                                     "unless it was queued with --no-gate. Exits 0 once moved, and 1 for an entry already testing or settled.")
    fronting.add_argument("id")
    fronting.add_argument("--why", metavar="TEXT", help="the reason, which the entry and `qk queue status` record; "
                          "optional, but give it, so that others see why their entries wait")
    inbox = operations.add_parser("inbox", help="list the outcomes of this worktree's or branch's entries nobody has "
                                  "confirmed: landed, sent back, removed, or waiting in a held queue, with the next "
                                  "command for each; for a session that lost its entry IDs or took over from one that "
                                  "died")
    inbox.add_argument("--json", action="store_true", help="one versioned JSON result")
    confirming = operations.add_parser("confirm", help="acknowledge an entry's outcome, which takes it out of "
                                       "`qk queue inbox`: 0 confirmed, 1 still waiting in the queue")
    confirming.add_argument("id")
    confirming.add_argument("--json", action="store_true", help="one versioned JSON result")
    operations.add_parser("resume", help="clear a hold and start the worker: any session does this itself once the "
                          "hold's cause is dealt with or gone, and asks the owner only for a hold that says it is his")
    closing = operations.add_parser("close", help="refuse new entries for an hour, or --for, saying why and who "
                                    "closed it, while the worker finishes the entries the queue has; for maintenance "
                                    "that needs the queue empty, which waits for `status --idle` and then runs "
                                    "`reopen`. It reopens by itself at its deadline unless renewed with --extend: 0 "
                                    "closed, 1 already closed")
    closing.add_argument("--for", dest="lasting", metavar="DURATION", help="how long until the queue reopens by "
                         "itself, such as 30m or 2h, at most 24h (default: 1h); with --extend, from now")
    chosen = closing.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--why", metavar="TEXT", help="the reason, which each refused `qk land` and `qk queue status` say")
    chosen.add_argument("--extend", action="store_true", help="renew the closure, as its closer does while the "
                        "maintenance runs: it lapses --for from now; 1 when the queue is not closed")
    closing.add_argument("--by", metavar="WHO", help="who closes it, for the same lines (default: the repository, "
                         "branch, worktree, agent session and Mac the command ran in)")
    operations.add_parser("reopen", help="take new entries again after `close`; it clears no hold. Any session may, "
                          "once the session that closed the queue is gone")
    asking = operations.add_parser("closed", help="whether the queue is closed to new entries, by whom, why, for how "
                                   "long so far and when it reopens by itself: 0 closed, 1 open")
    asking.add_argument("--json", action="store_true", help="one versioned JSON result")
    reclaiming = operations.add_parser("reclaim", help="remove each scratch worktree qk land left when its process "
                                       "was killed, once its record proves that process gone and nothing uses or "
                                       "needs it, and list older ones no record proves; delete each local branch "
                                       "the queue proves landed, and list the worktrees holding only landed work, "
                                       "removing none: 0 no scratch worktree left to look at, 1 otherwise")
    reclaiming.add_argument("--dry-run", action="store_true", help="say what it would remove or delete, changing nothing")
    reclaiming.add_argument("--json", action="store_true")
    operations.add_parser("postflight-retry", help="retry an unsuccessful postflight lane at its latest requested revision").add_argument("lane")
    running = operations.add_parser("run", help="be the worker in the foreground; `add` starts one by itself")
    running.add_argument("--if-waiting", action="store_true", help="do nothing when the queue is empty or held")
    launcher = operations.add_parser("launcher-plist", help="print this queue's LaunchAgent for a signed launcher app")
    launcher.add_argument("app", type=Path)
    launcher.add_argument("--toolkit-root", type=Path, help="pin this agent to a clean Queuekeeper checkout at a stable path")


def main(root, args):
    if args.operation == "logs":
        from . import agent_logs
        return agent_logs.main(root, args)
    if args.operation == "result":
        from . import agent_results
        return agent_results.result(root, args.id, args.json)
    if args.operation in {"add", "wait"} and getattr(args, "json", False):
        from . import agent_cli
        if args.operation == "add":
            details = {"root": root}
            def submit():
                details["id"] = add(root, args.reference, args.note, quiet_wait=True,
                                    front=args.front, no_gate=args.no_gate, why=args.why, alone=args.alone,
                                    start_project=getattr(args, "start_project", None))
                return 0
            return agent_cli.execute(root, "queue.add", submit, reference=args.reference, details=details)
        return agent_cli.execute(root, "queue.wait",
                                 lambda: wait(root, args.id[0], args.limit) if len(args.id) == 1
                                 else wait_for(root, args.id, args.limit), identifiers=args.id)
    if args.operation == "add":
        try: add(root, args.reference, args.note, front=args.front, no_gate=args.no_gate, why=args.why, alone=args.alone,
                 start_project=getattr(args, "start_project", None))
        except Refused as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return 1
        return 0
    if args.operation == "status": return status(root, args.json, idle=args.idle)
    if args.operation == "doctor": return doctor(root, args.json)
    if args.operation == "health":
        from . import health
        return health.main(root, args.json)
    if args.operation == "placement": return placement(root, args.lane, args.json, args.worktree, args.ref)
    if args.operation == "wait":
        return wait(root, args.id[0], args.limit) if len(args.id) == 1 else wait_for(root, args.id, args.limit)
    if args.operation == "estimates": return estimates_report(root, args.json, args.since)
    if args.operation == "events": return journal(root, args.json, args.since, args.kind, args.follow)
    if args.operation in ("activity", "log-summary", "trends"):
        from . import queue_views
        if args.operation == "activity": return queue_views.activity(root, args.json, max(1, args.rounds))
        if args.operation == "trends": return queue_views.history(root, args.json, args.days)
        return queue_views.log(root, args.name, args.json)
    if args.operation == "front":
        try: return move_to_front(Queue(root), args.id, why=args.why)
        except Refused as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return 1
    if args.operation == "remove": return remove(Queue(root), args.id, why=args.why)
    if args.operation in ("inbox", "confirm"):
        from . import agent_results
        if args.operation == "inbox": return agent_results.inbox(root, args.json)
        return agent_results.confirm(root, args.id, args.json)
    if args.operation == "postflight-retry":
        queue = Queue(root)
        try: postflight.retry(queue.directory, queue.main_checkout, args.lane, environment())
        except (OSError, ValueError) as error:
            print(f"queuekeeper: {error}", file=sys.stderr)
            return 1
        return 0
    if args.operation == "resume": return resume(root)
    if args.operation == "close": return close(root, args.why, args.by, args.lasting, args.extend)
    if args.operation == "closed": return closed(root, args.json)
    if args.operation == "reopen": return reopen(root)
    if args.operation == "reclaim": return reclaim(root, args.dry_run, args.json)
    if args.operation == "launcher-plist":
        queue = Queue(root)
        agent = queue.launcher_plist(args.app, toolkit_root=args.toolkit_root)
        sys.stdout.write(plistlib.dumps(agent).decode())
        print(launcher_words(queue.launcher_loads(agent), "this LaunchAgent"), file=sys.stderr)
        return 0
    return run(root, if_waiting=args.if_waiting, start_project=getattr(args, "start_project", None))
