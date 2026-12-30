"""`qk hook`: the Claude Code and Codex hooks `qk agents setup` installs.

Each reads the event's JSON on standard input and answers in Claude Code's hook JSON on standard output. Codex gives and
takes the same: its shell tool is called Bash, with the command in tool_input, and permissionDecision "deny" with a reason
blocks it (codex-rs/hooks at 0.177.3, vocaro/queuekeeper#734). It rejects an
answer with a field it does not know. Neither
ever stops a session over its own failure: a hook that cannot read its input, the repository or the queue says
nothing and exits 0.

- session-start tells a starting or resumed session what became of this worktree's and branch's entries since an
  earlier session queued them: sent back, still waiting, or waiting behind a held queue, each with its recovery's
  suggested commands. An agent otherwise learns of a send-back only while it follows `qk land --wait`. It adds one
  line when the project's `qk agents` rule block is intact but is not the rule this Queuekeeper writes.
- pre-tool-use refuses a Bash command that would land on main by hand, `git push` to main, `git merge` or `git pull`
  on main other than a fast-forward to the remote's main, moving main with `git update-ref` or `git branch -f`, and
  `gh pr merge`; in a pull-request-queue project, adding the queue's label too (labeling, vocaro/queuekeeper#391),
  unless the project's validation is hosted or combined, where agents may add it (hosted_queue,
  vocaro/queuekeeper#605).
  It gives next steps from the target checkout's integration mode (vocaro/queuekeeper#374, #437). It also refuses a
  `while` or `until` loop that sleeps while it polls for a Queuekeeper run or a background command's output file
  (polling): such a loop outlives its run when its test matches something else, such as another session's run. And
  it refuses `tail -f` piped into a reader that quits at its first match, such as `grep -m1` or `head` (following):
  tail learns its reader is gone only when it next writes, so it waits forever once the match was the file's last
  line, as a run's summary is. And it refuses what a plugin says the project's agents may not run, such as creating
  a simulator in a project with a simulator pool (plugin_refusal, vocaro/queuekeeper#676). It reads the command's
  words, follows `cd`, `git -C` and `sh -c`, and lets through anything it cannot parse."""
from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
import shlex
import subprocess
import sys
import time

from . import config, plugins

MAIN = "main"
# A sent-back entry older than this is history, not news for a new session.
RECENT = 14 * 24 * 3600
SHOWN = 10
WHY_LIMIT = 600
SENT_BACK = ("failed", "conflict")
WAITING = ("queued", "testing", "passed")
GUARD_SWITCH = "QUEUEKEEPER_GUARD"
# How a project's changes reach main: queuekeeper.json's "integration", which config.parse checks.
DIRECT_MAIN, PULL_REQUEST, PULL_REQUEST_QUEUE = "direct-main", "pull-request", "pull-request-queue"


def git(directory, *words):
    """git's output in directory, stripped, or None when it fails."""
    try:
        found = subprocess.run(["git", "-C", str(directory), *words], capture_output=True, text=True, timeout=10,
                               env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError): return None
    return found.stdout.strip() if found.returncode == 0 else None


def integration_from_json(source):
    try: value = json.loads(source).get("integration", DIRECT_MAIN)
    except (ValueError, AttributeError): return None
    return value if value in (DIRECT_MAIN, PULL_REQUEST, PULL_REQUEST_QUEUE) else None


def integration(root):
    """How the project checked out at root integrates, from its queuekeeper.json: pull-request, pull-request-queue
    or direct-main, the default, which a missing or unreadable file gives too. A hook reads it raw, as it must not
    fail over a setting."""
    try: source = (Path(root) / "queuekeeper.json").read_text()
    except (OSError, UnicodeError): return DIRECT_MAIN
    return integration_from_json(source) or DIRECT_MAIN


def hosted_queue(root, main=False):
    """Whether the pull-request queue's configured validation allows agent labels."""
    try:
        source = git(root, "show", "refs/remotes/origin/main:queuekeeper.json") if main else (
            Path(root) / "queuekeeper.json").read_text()
        config = json.loads(source)
        return (config.get("integration") == PULL_REQUEST_QUEUE and
                config.get("pullRequests", {}).get("validation") in ("hosted", "combined"))
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def queue_label(root):
    """The label that approves a pull request for the queue of the project at root, read raw as integration reads its
    integration: pullRequests.label, else queue."""
    try: label = json.loads((Path(root) / "queuekeeper.json").read_text()).get("pullRequests", {}).get("label")
    except (OSError, ValueError, AttributeError): label = None
    return label if isinstance(label, str) and label.strip() else "queue"


def project_settings(root):
    """The queuekeeper.json of the project checked out at root as read, unchecked, or {}."""
    try: found = json.loads((Path(root) / "queuekeeper.json").read_text())
    except (OSError, ValueError): return {}
    return found if isinstance(found, dict) else {}


def agent_parts(settings, command=None):
    """Load the plugins that add to the agent rule and guard of a project with these settings, and say whether there
    are any: the owners of the keys of config.PLUGIN_AGENT_KEYS it sets, or with command only of those whose pattern
    command matches. The project's other plugins are not loaded, so one of its own that is broken changes nothing."""
    owners = [config.PLUGIN_CONFIG_KEYS[key] for key, pattern in config.PLUGIN_AGENT_KEYS.items()
              if settings.get(key) and (command is None or (pattern and pattern.search(command)))]
    plugins.load(owners)
    return bool(owners)


def event():
    try: found = json.loads(sys.stdin.read() or "{}")
    except ValueError: return {}
    return found if isinstance(found, dict) else {}


def answer(name, **fields):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": name, **fields}}))


# SessionStart

def queue_directory(checkout):
    """The repository's queue store, without creating it as merge_queue.Queue would, or None."""
    common = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common: return None
    directory = Path(common) / "queuekeeper-queue"
    return directory if (directory / "entries").is_dir() else None


def entries(directory):
    found = []
    for path in (directory / "entries").glob("*.json"):
        try: entry = json.loads(path.read_text())
        except (OSError, ValueError): continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry.get("state"): found.append(entry)
    return sorted(found, key=lambda entry: (entry.get("submitted") or 0, entry["id"]))


def queued_refs(checkout):
    """The IDs whose refs/queuekeeper/queue ref remains: a sent-back entry loses it when its author removes it."""
    listed = git(checkout, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/queuekeeper/queue")
    return set((listed or "").split())


def relevant(found, checkout, branch, refs, now):
    """The entries a session in checkout on branch should hear of: of each branch's or worktree's entries, the
    newest, when it is waiting, or was sent back recently and is not yet removed. A worktree's folder outlives its
    branch, as Claude Code gives a finished session's folder to a new session on a branch of its own, so an entry
    queued from this folder on another branch is another session's, unless this checkout is on no branch, as in a
    rebase."""
    newest = {}
    for entry in found:
        here = entry.get("directory") and Path(entry["directory"]) == checkout
        mine = here and (not branch or not entry.get("branch") or entry.get("branch") == branch)
        same_branch = branch and branch not in (MAIN, "HEAD") and entry.get("branch") == branch
        if mine or same_branch: newest[entry.get("branch") or entry.get("directory")] = entry
    chosen = []
    for entry in newest.values():
        if entry["state"] in WAITING: chosen.append(entry)
        elif (entry["state"] in SENT_BACK and entry["id"] in refs
              and now - (entry.get("settled") or entry.get("submitted") or 0) < RECENT): chosen.append(entry)
    return sorted(chosen, key=lambda entry: entry.get("submitted") or 0)[-SHOWN:]


def hold(directory):
    """The queue's hold as (why, recovery), or (None, None)."""
    from . import recovery
    path = directory / "hold"
    try: why = path.read_text().strip()
    except OSError: return None, None
    return (why, recovery.read_hold(path, why)) if why else (None, None)


def notice(chosen, checkout, held, held_recovery):
    from . import recovery
    lines = ["Queuekeeper: entries this worktree or branch put in the merge queue need attention."]
    for entry in chosen:
        state = entry["state"]
        advice = recovery.in_project(recovery.for_entry(entry, held_recovery), checkout)
        what = {"failed": "came back: its gate failed", "conflict": "came back: it conflicts",
                }.get(state, f"is still in the queue ({state})" + (", which is held" if held else ""))
        line = f"- {entry['id']} ({entry.get('branch') or 'no branch'}: {entry.get('subject') or ''}) {what}."
        why = (entry.get("why") or "").strip() if state in SENT_BACK else (held or "")
        if why: line += " " + (why if len(why) <= WHY_LIMIT else why[:WHY_LIMIT] + "...")
        if advice.get("suggestedCommands"):
            line += " Next: " + "; ".join(f"`{shlex.join(command)}`" for command in advice["suggestedCommands"])
        lines.append(line)
    if any(entry["state"] in SENT_BACK for entry in chosen):
        lines.append("Fix what came back on its branch and land it again with `qk land --wait`, or take it out with "
                     "`qk queue remove ID` if it is no longer wanted.")
    return "\n".join(lines)


def outdated_rule(checkout):
    """One line naming the instruction files whose Queuekeeper block is intact but is not the rule this Queuekeeper
    writes, or None. An edited block is left alone, as `qk agents setup` leaves it. It reads two small files and
    compares text, so a session start pays no subprocess for it (vocaro/queuekeeper#485); a project whose rule a plugin
    adds to loads that plugin."""
    from . import agent_setup
    blocks = {}
    for name in agent_setup.INSTRUCTIONS:
        try: found, intact = agent_setup.find_block((checkout / name).read_text())
        except (OSError, UnicodeError): continue
        if found is not None and intact: blocks[name] = found.group(0)
    if not blocks: return None
    try: rule = agent_setup.rule_for(checkout)[1]
    except Exception: return None  # A plugin that does not load leaves the rule unknown, and the rest of the notice.
    stale = [name for name, written in blocks.items() if written != agent_setup.block(rule)]
    if not stale: return None
    return (f"Queuekeeper: the agent rule in {' and '.join(stale)} was written by another version of Queuekeeper, which "
            "`qk agents setup` brings up to date. Do not run it yourself, as every session would; mention it to the "
            "owner, and refresh it only if your task is agent setup.")


def session_start(payload):
    checkout = Path(payload.get("cwd") or os.getcwd())
    top = git(checkout, "rev-parse", "--show-toplevel")
    if not top: return None
    checkout = Path(top).resolve()
    lines = []
    directory = queue_directory(checkout)
    if directory is not None:
        branch = git(checkout, "symbolic-ref", "--short", "-q", "HEAD")
        chosen = relevant(entries(directory), checkout, branch, queued_refs(checkout), time.time())
        if chosen:
            held, held_recovery = hold(directory)
            lines.append(notice(chosen, checkout, held, held_recovery))
    if line := outdated_rule(checkout): lines.append(line)
    return "\n".join(lines) or None


# PreToolUse

SHELLS = {"sh", "bash", "zsh", "dash"}
WRAPPERS = {"sudo", "command", "exec", "nohup", "time", "builtin"}
# git's options before its command that take a value as the next word.
GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def segments(command):
    """command's simple commands, each a list of words with their quotes taken off, or None when a quote is left open.
    ;, &, |, parentheses and a newline outside quotes end a command; # at a word's start begins a comment."""
    found = separated(command)
    return None if found is None else [words for words, _ in found]


def substitution(command, start):
    """The text of the command substitution whose first character is at start, up to the parenthesis that closes it."""
    depth = 1
    for index in range(start, len(command)):
        depth += {"(": 1, ")": -1}.get(command[index], 0)
        if not depth: return command[start:index]
    return command[start:]


def separated(command, quoted=None):
    """segments(command), each with what ended it: "|" for a pipe (| or |&), or "" for anything else. A $(...) in double
    quotes stays part of its word, and its text is added to the list quoted when one is given."""
    found, current, word, quote, index = [], [], None, None, 0
    def finish_word():
        nonlocal word
        if word is not None: current.append(word)
        word = None
    def finish_command(by=""):
        nonlocal current
        finish_word()
        if current: found.append((current, by))
        current = []
    while index < len(command):
        character = command[index]
        if quote == "'":
            if character == "'": quote = None
            else: word += character
        elif quote == '"':
            if character == '"': quote = None
            elif character == "\\" and command[index + 1:index + 2] in ('"', "\\", "$", "`"):
                index += 1
                word += command[index]
            else:
                if quoted is not None and command.startswith("$(", index):
                    quoted.append(substitution(command, index + 2))
                word += character
        elif character == "\\":
            index += 1
            if command[index:index + 1] != "\n": word = (word or "") + command[index:index + 1]
        elif character in "'\"":
            quote = character
            word = word or ""
        elif character == "&" and word and word[-1] in "<>": word += character
        elif character == "|":
            # >| is a redirection that overwrites, which ends the command as before but pipes nothing.
            if word and word.endswith(">"): finish_command()
            elif command[index + 1:index + 2] == "|":
                index += 1
                finish_command()
            else:
                if command[index + 1:index + 2] == "&": index += 1
                finish_command("|")
        elif character in ";&()\n": finish_command()
        elif character in " \t\r": finish_word()
        elif character == "#" and word is None:
            while index < len(command) and command[index] != "\n": index += 1
            continue
        else: word = (word or "") + character
        index += 1
    if quote: return None
    finish_command()
    return found


REDIRECTION = re.compile(r"\d*(?:[<>]+&?|&>>?)(.*)")


def plain(words):
    """words without their redirections, and without leading variable assignments, env and wrappers such as sudo."""
    unredirected, skip = [], False
    for word in words:
        if skip:
            skip = False
            continue
        redirected = REDIRECTION.fullmatch(word)
        if redirected: skip = not redirected.group(1)
        else: unredirected.append(word)
    words = unredirected
    while words:
        if "=" in words[0] and not words[0].startswith("-") and words[0].split("=", 1)[0].isidentifier():
            words.pop(0)
        elif words[0] in WRAPPERS or Path(words[0]).name == "env":
            words.pop(0)
            while words and words[0].startswith("-"): words.pop(0)
        else: break
    return words


def is_main(ref):
    ref = ref.lstrip("+")
    return ref in (MAIN, f"refs/heads/{MAIN}")


# git push's options that take the next word as their value.
PUSH_VALUED = {"--repo", "--receive-pack", "--exec", "-o", "--push-option"}


def push_targets_main(arguments, directory, branch):
    """Whether `git push ARGUMENTS`, from directory's checkout on branch, updates main."""
    positional, skip = [], False
    for word in arguments:
        if skip: skip = False
        elif word in ("--all", "--mirror", "--branches"): return True
        elif word in PUSH_VALUED: skip = True
        elif not word.startswith("-"): positional.append(word)
    refspecs = positional[1:]
    if not refspecs:
        # Where a bare push goes: the current branch's push destination, which upstream tracking can make main.
        if branch == MAIN: return True
        pushed = git(directory, "rev-parse", "--symbolic-full-name", f"{branch}@{{push}}" if branch else "@{push}") or ""
        return pushed.rsplit("/", 1)[-1] == MAIN and pushed.startswith("refs/remotes/")
    for spec in refspecs:
        destination = spec.rsplit(":", 1)[1] if ":" in spec else spec
        if destination.lstrip("+") in ("HEAD", "@"): destination = branch or ""
        if is_main(destination): return True
    return False


# Options of git merge and git pull that change only what they print or fetch, never what main becomes.
QUIET_OPTIONS = {"-q", "--quiet", "-v", "--verbose", "--stat", "-n", "--no-stat", "--progress", "--no-progress",
                 "--summary", "--no-summary", "--log", "--no-log"}
PULL_OPTIONS = QUIET_OPTIONS | {"--ff-only", "--no-rebase", "-p", "--prune", "--no-prune", "-t", "--tags",
                                "--no-tags", "--autostash", "--no-autostash"}


def main_remote(directory):
    """The remote main follows, from its upstream configuration or else origin."""
    return git(directory, "config", "--get", f"branch.{MAIN}.remote") or "origin"


def remote_main(directory):
    """The remote-tracking ref of the remote's main, which only the merge queue moves, or None."""
    upstream = git(directory, "rev-parse", "--symbolic-full-name", f"{MAIN}@{{upstream}}") or ""
    if upstream.startswith("refs/remotes/") and upstream.endswith(f"/{MAIN}"): return upstream
    tracking = f"refs/remotes/{main_remote(directory)}/{MAIN}"
    return tracking if git(directory, "rev-parse", "--verify", "-q", tracking) is not None else None


def fast_forwards_to_remote_main(arguments, directory):
    """Whether `git merge ARGUMENTS` on main only fast-forwards it to a commit the remote's main already holds."""
    if "--ff-only" not in arguments: return False
    if any(word.startswith("-") and word not in QUIET_OPTIONS | {"--ff-only"} for word in arguments): return False
    tracking = remote_main(directory)
    if not tracking: return False
    targets = [word for word in arguments if not word.startswith("-")] or [f"{MAIN}@{{upstream}}"]
    if len(targets) > 1: return False
    commit = git(directory, "rev-parse", "--verify", "-q", f"{targets[0]}^{{commit}}")
    return bool(commit) and git(directory, "merge-base", "--is-ancestor", commit, tracking) is not None


def pull_fast_forwards_to_remote_main(arguments, directory):
    """Whether `git pull ARGUMENTS` on main only fast-forwards it to the remote's main."""
    if any(word.startswith("-") and word not in PULL_OPTIONS for word in arguments): return False
    if "--ff-only" not in arguments and git(directory, "config", "--get", "pull.ff") != "only": return False
    if not remote_main(directory): return False
    positional = [word for word in arguments if not word.startswith("-")]
    remote = main_remote(directory)
    if positional and positional[0] != remote: return False
    refspecs = positional[1:]
    if not refspecs:
        merged = git(directory, "config", "--get", f"branch.{MAIN}.merge")
        return merged in (None, f"refs/heads/{MAIN}")
    return all(is_main(spec.split(":", 1)[0]) and ":" not in spec for spec in refspecs)


# What an earlier `git switch` or `git checkout` in the same command left checked out, when it is not a branch:
# a detached HEAD, or a branch the guard cannot read from the words (switched_to).
DETACHED, UNREAD = object(), object()
SWITCH_VALUED = {"-c", "-C", "--create", "--force-create", "--orphan", "-t", "--track", "--conflict"}
CHECKOUT_VALUED = {"-b", "-B", "--orphan", "-t", "--track", "--conflict"}


def switched_to(action, arguments, directory):
    """What `git switch|checkout ARGUMENTS` in directory leaves checked out: a branch's name, DETACHED, UNREAD, or None
    when it changes no branch, as a checkout of paths does (vocaro/queuekeeper#390)."""
    # Short options run together, as -qc NAME is -q -c NAME.
    arguments = [part for word in arguments for part in
                 ([f"-{letter}" for letter in word[1:]] if re.fullmatch(r"-[A-Za-z]{2,}", word) else [word])]
    created = next((arguments[index + 1] for index, word in enumerate(arguments[:-1])
                    if word in ({"-c", "-C", "--create", "--force-create", "--orphan"} if action == "switch"
                                else {"-b", "-B", "--orphan"})), None)
    created = created or next((word.split("=", 1)[1] for word in arguments
                               if word.startswith(("--create=", "--force-create=", "--orphan="))), None)
    if created: return created
    if "--detach" in arguments or (action == "switch" and "-d" in arguments): return DETACHED
    if action == "checkout" and "--" in arguments: return None
    valued = SWITCH_VALUED if action == "switch" else CHECKOUT_VALUED
    positional, skip = [], False
    for word in arguments:
        if skip: skip = False
        elif word in valued: skip = True
        elif word == "-" or not word.startswith("-"): positional.append(word)
    if not positional: return None if action == "checkout" else UNREAD
    target = positional[0]
    if target == "-": return git(directory, "rev-parse", "--abbrev-ref", "@{-1}") or UNREAD
    if git(directory, "rev-parse", "--verify", "-q", f"refs/heads/{target}"): return target
    # A remote's branch of that name, which both commands check out as a new local branch.
    if any(ref.endswith(f"/{target}") for ref in (git(directory, "for-each-ref", "--format=%(refname)",
                                                        "refs/remotes") or "").split()):
        return target
    if git(directory, "rev-parse", "--verify", "-q", f"{target}^{{commit}}"): return DETACHED
    return None if action == "checkout" else UNREAD


@dataclass(frozen=True)
class Refusal:
    reason: str
    directory: Path | None
    switched: object = None


GIT_TARGET_OPTIONS = {"--git-dir", "--work-tree", "--namespace", "--config-env"}
GIT_TARGET_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_NAMESPACE"}


def git_refusal(words, directory, switched, target_known=True):
    """The refusal for the git command words, run in directory, or None. switched holds, by directory, what
    an earlier `git switch` or `git checkout` of the same command checked out there (switched_to), which this updates:
    a push or merge after it is judged by that branch, not the one checked out when the guard reads the command."""
    index = 1
    while index < len(words) and words[index].startswith("-"):
        option = words[index]
        if option.split("=", 1)[0] in GIT_TARGET_OPTIONS or (
                option == "-c" and index + 1 < len(words) and words[index + 1].lower().startswith("core.worktree=")):
            target_known = False
        if option in GIT_VALUED and index + 1 < len(words):
            if option == "-C": directory = directory / words[index + 1]
            index += 2
        else:
            if option.startswith("-C") and len(option) > 2: directory = directory / option[2:]
            index += 1
    if index >= len(words): return None
    action, arguments = words[index], words[index + 1:]
    where = str(Path(directory).resolve())
    if action in ("switch", "checkout"):
        target = switched_to(action, arguments, directory)
        if target is not None: switched[where] = target
        return None
    branch, unread = None, False
    earlier = switched.get(where)
    if action in ("push", "merge", "pull"):
        if earlier is UNREAD: unread = True
        if earlier is None or earlier is UNREAD: branch = git(directory, "symbolic-ref", "--short", "-q", "HEAD")
        elif earlier is not DETACHED: branch = earlier
    # When an earlier switch names no branch the guard can read, it judges by the one checked out now, and says so.
    judged = (f" (judged by the branch checked out now, {branch}, since an earlier git switch or checkout in this "
              "command names no branch the guard can read: name the branch, or switch in a command of its own)"
              if unread else "")
    def denied(reason):
        return Refusal(reason, directory if target_known else None, earlier)

    if action == "push" and push_targets_main(arguments, directory, branch):
        return denied("git push would update main" + judged)
    if action == "merge" and branch == MAIN and not {"--abort", "--continue", "--quit"} & set(arguments) \
            and not fast_forwards_to_remote_main(arguments, directory):
        return denied("git merge would change main other than by fast-forwarding it to the remote's main" + judged)
    if action == "pull" and branch == MAIN and not pull_fast_forwards_to_remote_main(arguments, directory):
        return denied("git pull would change main other than by fast-forwarding it to the remote's main" + judged)
    if action == "update-ref" and any(is_main(word) for word in arguments if not word.startswith("-")):
        return denied("git update-ref would move main")
    if action == "branch" and any(word in ("-f", "--force", "-D", "-M", "-C") or word.startswith("--force")
                                  for word in arguments) and any(is_main(word) for word in arguments):
        return denied("git branch would move or delete main")
    return None


def refusal(command, directory, depth=0, switched=None, *, target_known=True):
    """The first refusal, or None. Follow each cd and Git switch or checkout (git_refusal)."""
    found = segments(command)
    if found is None or depth > 3: return None
    switched = {} if switched is None else switched
    for segment in found:
        words = plain(segment)
        if not words: continue
        name = Path(words[0]).name
        if name == "cd":
            target = next((word for word in words[1:] if not word.startswith("-")), None)
            directory = (directory / os.path.expanduser(target)) if target and target != "-" else Path.home()
            continue
        # A repository override on a command or a wrapping shell leaves no known checkout for advice.
        assigned = {word.split("=", 1)[0] for word in segment[:segment.index(words[0])] if "=" in word}
        known = target_known and not GIT_TARGET_ENV & (assigned | os.environ.keys())
        if name in SHELLS and "-c" in words[1:-1]:
            inner = refusal(words[words.index("-c", 1) + 1], directory, depth + 1, switched, target_known=known)
            if inner: return inner
            continue
        if name == "git":
            denied = git_refusal(words, directory, switched, known)
            if denied: return denied
        if name == "gh" and words[1:3] == ["pr", "merge"]:
            explicit = ("GH_REPO" in os.environ or "GH_REPO" in assigned
                        or any(word.startswith(("--repo", "-R", "https://", "http://")) for word in words[3:]))
            return Refusal("gh pr merge would merge a pull request into main", directory if known and not explicit else None)
    return None


# The commands a polling loop's test runs to see whether a run has ended, the shell words that may come before a
# command in a loop, a word that names a Queuekeeper run, and a Claude Code background command's output file.
PROBES = {"pgrep", "pidof", "ps", "grep", "egrep", "fgrep", "rg", "test", "[", "[[", "tail", "cat", "lsof", "kill"}
LOOP_WORDS = {"until", "while", "do", "then", "else", "elif", "if", "!", "{", "}"}
QUEUEKEEPER_RUN = re.compile(r"(?:^|[\s/])qk(?:\s|$)|queuekeeper", re.IGNORECASE)
TASK_OUTPUT = re.compile(r"/tasks/[^/\s]+\.output$")


def polling(command, depth=0):
    """What a `while` or `until` loop in command polls for while it sleeps, when its test or body probes a Queuekeeper
    run (pgrep, ps or grep naming qk or queuekeeper) or reads a background command's output file, or None. Such a loop
    never ends when its test matches another session's run, and a background command reports its own end."""
    found = segments(command)
    if found is None or depth > 3: return None
    loops, sleeps, watched = 0, False, None
    for segment in found:
        words = list(segment)
        while words and words[0] in LOOP_WORDS:
            if words[0] in ("until", "while"): loops += 1
            words.pop(0)
        if words and words[0] == "done":
            if loops and sleeps and watched: return watched
            loops = max(loops - 1, 0)
            if not loops: sleeps, watched = False, None
            continue
        words = plain(words)
        if not words: continue
        name = Path(words[0]).name
        if name in SHELLS and "-c" in words[1:-1]:
            inner = polling(words[words.index("-c", 1) + 1], depth + 1)
            if inner: return inner
            continue
        if not loops: continue
        if name == "sleep": sleeps = True
        elif name in PROBES:
            if any(TASK_OUTPUT.search(word) for word in words[1:]): watched = "a background command's output file"
            elif any(QUEUEKEEPER_RUN.search(word) for word in words[1:]): watched = "a Queuekeeper run"
    return None


# A reader that ends at its first match or after a few lines, by its name and the options that make it do so: a
# `tail -f` piped into one outlives it (following).
QUITTERS = {"grep": ("-m", "--max-count", "-q", "--quiet", "--silent", "-l", "--files-with-matches"),
            "egrep": None, "fgrep": None, "rg": ("-m", "--max-count", "-q", "--quiet", "-l", "--files-with-matches")}
QUITTERS["egrep"] = QUITTERS["fgrep"] = QUITTERS["grep"]
# The short options of grep and rg that take a value.
VALUED = "efABCDgtT"
# sed's q and Q commands and awk's exit, which end the reader early.
SED_QUIT = re.compile(r"(?:^|[;{}\s/])[qQ]\s*\d*\s*(?:[;}]|$)")
AWK_EXIT = re.compile(r"\bexit\b")


def follows(words):
    """Whether words, a plain command, is a tail that follows its file: -f, -F or --follow."""
    if not words or Path(words[0]).name != "tail": return False
    for word in words[1:]:
        if word == "--": break
        if word.startswith("--follow"): return True
        if word.startswith("-") and not word.startswith("--") and ("f" in word[1:] or "F" in word[1:]): return True
    return False


def quits_early(words):
    """Whether words, a plain command, ends before its input does: head, grep -m or -q, sed with q, awk with exit."""
    if not words: return False
    name = Path(words[0]).name
    if name == "head": return True
    if name == "sed": return any(SED_QUIT.search(word) for word in words[1:] if not word.startswith("-"))
    if name in ("awk", "gawk", "nawk"): return any(AWK_EXIT.search(word) for word in words[1:])
    options = QUITTERS.get(name)
    if not options: return False
    valued = False
    for word in words[1:]:
        if valued:
            valued = False
            continue
        if word == "--": break
        if word.startswith("--"):
            if word.split("=", 1)[0] in options: return True
        elif word.startswith("-") and len(word) > 1:
            # A short option's value is the rest of its word, as in -m1, or else the next word, as in -e -m: only
            # the letters before the first that takes a value are options.
            for position, letter in enumerate(word[1:], 1):
                if f"-{letter}" in options: return True
                if letter in VALUED:
                    valued = position == len(word) - 1
                    break
    return False


def following(command, depth=0):
    """The reader a `tail -f` is piped into when that reader quits at its first match or after a few lines, or None.
    tail learns that its reader is gone only when it next writes, so when the match was the file's last line, as a
    run's summary is, the pipe never ends and holds a background command open for good."""
    found = separated(command)
    if found is None or depth > 3: return None
    tail_seen = False
    for words, by in found:
        words = plain(words)
        while words and words[0] in LOOP_WORDS: words = words[1:]
        if words and Path(words[0]).name in SHELLS and "-c" in words[1:-1]:
            inner = following(words[words.index("-c", 1) + 1], depth + 1)
            if inner: return inner
        if tail_seen and quits_early(words): return " ".join(words[:2])
        tail_seen = (tail_seen or follows(words)) and by == "|"
    return None


# gh's commands that put labels on a pull request or issue as they make or edit it, and the options that name them.
LABELING = {("pr", "edit"): ("--add-label",), ("issue", "edit"): ("--add-label",),
            ("pr", "create"): ("--label", "-l"), ("issue", "create"): ("--label", "-l")}
# A gh api path to an issue's or pull request's labels, and the options that make gh api write rather than read.
LABELS_PATH = re.compile(r"(?:^|/)(?:issues|pulls)/\d+/labels(?:$|[/?])")
WRITES = {"-f", "--raw-field", "-F", "--field", "--input"}


def option_values(arguments, names):
    """Each value arguments give the options names, as `--name VALUE` or `--name=VALUE`."""
    values = []
    for index, word in enumerate(arguments):
        for name in names:
            if word == name and index + 1 < len(arguments): values.append(arguments[index + 1])
            elif word.startswith(name + "=") and name.startswith("--"): values.append(word[len(name) + 1:])
    return values


def labeling(command, label, depth=0):
    """Why command puts label on a pull request, which only a person may do in a pull-request-queue project
    (vocaro/queuekeeper#391), or None: gh pr|issue edit --add-label, gh pr|issue create --label, or a gh api write to an
    issue's or pull request's labels, REST or GraphQL, that names label or reads its fields from a file. Taking the
    label off, which stops a pull request, passes."""
    found = segments(command)
    if found is None or depth > 3: return None
    for words in found:
        words = plain(words)
        if not words: continue
        name = Path(words[0]).name
        if name in SHELLS and "-c" in words[1:-1]:
            inner = labeling(words[words.index("-c", 1) + 1], label, depth + 1)
            if inner: return inner
            continue
        if name != "gh" or len(words) < 2: continue
        options = LABELING.get(tuple(words[1:3]))
        if options and any(label in (part.strip() for part in value.split(","))
                           for value in option_values(words[3:], options)):
            return f"gh {' '.join(words[1:3])} would add the {label} label, a person's approval for the merge queue"
        if words[1] != "api": continue
        arguments = words[2:]
        method = (option_values(arguments, ("-X", "--method")) or ["GET"])[-1].upper()
        writes = method in ("POST", "PUT", "PATCH") or (method == "GET" and any(
            word in WRITES or any(word.startswith(option + "=") for option in WRITES if option.startswith("--"))
            for word in arguments) and not option_values(arguments, ("-X", "--method")))
        if not writes: continue
        named = any(label in word for word in arguments) or "--input" in arguments \
            or any(word.startswith("--input=") for word in arguments)
        if any(LABELS_PATH.search(word) for word in arguments) and named:
            return f"gh api would add the {label} label to a pull request, a person's approval for the merge queue"
        if "graphql" in arguments and any("addLabelsToLabelable" in word for word in arguments):
            return f"gh api graphql would add labels to a pull request, and the {label} label is a person's approval"
    return None


def simple_commands(command, depth=0):
    """The words of each simple command in command, without redirections, assignments and wrappers (plain), also of
    those in a shell's -c script, in a double-quoted $(...) and after `qk admit --`. None that cannot be parsed."""
    quoted = []
    found = separated(command, quoted) if depth <= 3 else None
    if found is None: return
    for inner in quoted: yield from simple_commands(inner, depth + 1)
    for words, _ in found:
        while words and words[0] in LOOP_WORDS: words = words[1:]
        words = plain(words)
        if (admitted := config.queuekeeper_at(words, "admit")) is not None and "--" in words[admitted:]:
            words = plain(words[words.index("--", admitted) + 1:])
        if not words: continue
        script = next((index for index, word in enumerate(words[1:-1], 1) if re.fullmatch(r"-[a-z]*c", word)), None)
        if Path(words[0]).name in SHELLS and script: yield from simple_commands(words[script + 1], depth + 1)
        else: yield words


def plugin_refusal(command, directory):
    """Why a plugin refuses command to an agent of the project directory is in, or else of the session's project, or
    None. Only a command that matches the pattern of a key the project sets loads a plugin (agent_parts)."""
    if not any(pattern and pattern.search(command) for pattern in config.PLUGIN_AGENT_KEYS.values()): return None
    for folder in (git(directory, "rev-parse", "--show-toplevel"), os.environ.get("CLAUDE_PROJECT_DIR")):
        settings = project_settings(folder) if folder else {}
        if not agent_parts(settings, command): continue
        return next((why for words in simple_commands(command) for guard in plugins.AGENT_GUARDS
                     if (why := guard(words, settings))), None)
    return None


def refusal_integration(refusal):
    """Use the target's fetched main, or the branch's configuration when adopting Queuekeeper."""
    top = git(refusal.directory, "rev-parse", "--show-toplevel") if refusal.directory is not None else None
    if not top:
        return None, "The guard could not identify a local target checkout"
    root = Path(top)
    try:
        source = git(root, "show", "refs/remotes/origin/main:queuekeeper.json")
        if source is None:
            if refusal.switched is None:
                try: source = (root / "queuekeeper.json").read_text()
                except FileNotFoundError: source = git(root, "show", "HEAD:queuekeeper.json")
            elif isinstance(refusal.switched, str):
                source = git(root, "show", f"refs/heads/{refusal.switched}:queuekeeper.json")
            else:
                return None, f"The guard could not identify the target branch in {root}"
    except (OSError, UnicodeError):
        return None, f"The guard could not read the target's queuekeeper.json in {root}"
    if source is None:
        return None, f"The target branch and its fetched origin/main have no known queuekeeper.json in {root}"
    mode = integration_from_json(source)
    return mode, None if mode else f"The guard could not read the target's integration mode from queuekeeper.json in {root}"


def pre_tool_use(payload):
    if os.environ.get(GUARD_SWITCH, "").strip().lower() == "off": return None
    if payload.get("tool_name") != "Bash": return None
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str): return None
    directory = Path(payload.get("cwd") or os.getcwd())
    denied = refusal(command, directory)
    switch = f"A person can turn this guard off with {GUARD_SWITCH}=off in the environment Claude Code or Codex runs in."
    # Only a gh command that may name labels reads the project's mode for them, so that the guard stays quick: one
    # with "label" in it, or -l, gh pr create's short --label.
    if not denied and "gh" in command and ("label" in command.lower() or re.search(r"(?:^|\s)-l", command)):
        top = git(directory, "rev-parse", "--show-toplevel")
        main = git(top, "show", "refs/remotes/origin/main:queuekeeper.json") if top else None
        if (top and (integration(top) == PULL_REQUEST_QUEUE or integration_from_json(main or "") == PULL_REQUEST_QUEUE)
                and not hosted_queue(top, main=True)):
            label = queue_label(top)
            try:
                landed_label = json.loads(main or "{}").get("pullRequests", {}).get("label")
                if isinstance(landed_label, str) and landed_label.strip(): label = landed_label
            except (ValueError, AttributeError): pass
            if labeled := labeling(command, label):
                return (f"Queuekeeper refused this: {labeled}. In this project the {label} label approves a pull "
                        "request for the merge queue, which then merges it, so only a person adds it: open the pull "
                        f"request and leave the label to a person. {switch}")
    if not denied and (polled := polling(command)):
        return (f"Queuekeeper refused this: the loop sleeps while it polls for {polled}. Such a loop never ends when its "
                "test matches something else, such as another session's run, and keeps running after its own work is "
                "done. Follow a landing with `qk queue wait ID` or the same `qk land --wait`, see how far a run has got "
                "with `qk progress`, and leave a command you started in the background alone: you are told when it "
                f"ends. {switch}")
    if not denied and (reader := following(command)):
        return (f"Queuekeeper refused this: `tail -f` is piped into `{reader}`, which stops at its first match, but tail "
                "notices only when it next writes, so when the match was the file's last line, as a run's summary is, "
                "the command never ends and stays a running background task. To learn when a run ends, start the run "
                "itself as a background command: you are told when it ends. See how far it has got with `qk progress`, "
                "and read its output file with `grep` or `tail -n` once it has ended. Follow a landing with "
                f"`qk queue wait ID` or the same `qk land --wait`. {switch}")
    if not denied:
        why = plugin_refusal(command, directory)
        return f"Queuekeeper refused this: {why} {switch}" if why else None
    why = denied.reason
    mode, uncertain = refusal_integration(denied)
    if uncertain:
        return (f"Queuekeeper refused this: {why}. {uncertain}. "
                "Ask a person to follow the target repository's integration rules.")
    if mode == PULL_REQUEST:
        return (f"Queuekeeper refused this: {why}, and in this project changes reach main only through a pull request "
                "that a person merges. Commit on your own branch, push it and open a pull request, and leave the "
                f"merge to a person. {switch}")
    if mode == PULL_REQUEST_QUEUE:
        top = git(denied.directory, "rev-parse", "--show-toplevel") if denied.directory is not None else None
        if top and hosted_queue(Path(top), main=True):
            return (f"Queuekeeper refused this: {why}. Open a pull request on your own branch and add the project's "
                    f"queue label; Queuekeeper validates and merges passing batches through GitHub. {switch}")
        return (f"Queuekeeper refused this: {why}, and in this project changes reach main only through a pull request "
                "that a person labels for the merge queue, which merges it. Commit on your own branch, push it and "
                f"open a pull request, and leave the rest to a person and the queue. {switch}")
    return (f"Queuekeeper refused this: {why}, and changes reach main only through the merge queue. Commit on your own "
            f"branch and run `qk land --wait` as a background command, following it to its result. {switch}")


def main(argv, project=None):
    name = argv[0] if argv else None
    if name not in ("session-start", "pre-tool-use") or len(argv) > 1:
        print("usage: qk hook {session-start,pre-tool-use} < the event's JSON\n"
              "Claude Code's and Codex's hooks, which qk agents setup installs.", file=sys.stderr)
        return 2
    try:
        payload = event()
        if name == "session-start":
            context = session_start(payload)
            if context: answer("SessionStart", additionalContext=context)
        else:
            why = pre_tool_use(payload)
            if why: answer("PreToolUse", permissionDecision="deny", permissionDecisionReason=why)
    except Exception as error:  # noqa: BLE001 -- a hook's own failure never stops a session
        print(f"queuekeeper: hook {name}: {error}", file=sys.stderr)
    return 0
