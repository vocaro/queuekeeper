"""`qk agents`: tell a project's coding agents how their work reaches main, in one command and undone by another.

Setup writes a rule the user guide gives under "Tell your agents" into the project's agent instructions, between
two marker lines: the merge queue's, or, in a project whose queuekeeper.json says `"integration": "pull-request"`,
the pull request's (vocaro/queuekeeper#374). It merges Claude Code hooks into .claude/settings.json: one at
SessionStart that reports this worktree's entries that came back or wait (agent_hooks.session_start), and optionally
a PreToolUse guard that refuses landing on main by hand and sleeping loops that poll for a run
(agent_hooks.pre_tool_use). A plugin can add to both, as the Apple plugin does for a project with a simulator pool
(plugins.AGENT_RULES and AGENT_GUARDS, vocaro/queuekeeper#676), or to the rule alone, as the Android plugin does for one
with an emulator pool (vocaro/queuekeeper#733). With --guard it merges both hooks into .codex/hooks.json too, as Codex gives a
hook the same input and honors the same refusal (vocaro/queuekeeper#734).

The begin marker records a hash of what was written. Setup run again rewrites a block that still matches it, so the
rule follows Queuekeeper's and the project's integration; removal deletes only such a block, never one a person
edited since. Removal takes out of either hooks file only the hook commands setup writes, and leaves every other entry as it was.

Claude Code runs a hook in the session's current directory, which a Bash `cd` moves, so a launcher path relative to the
project is written anchored on $CLAUDE_PROJECT_DIR (vocaro/queuekeeper#275). Check reports a hook written before that, and setup run
again anchors it. Codex runs one in the session's directory, which may be a folder of the project, and sets no such
variable, so there the path is anchored on the checkout Git names."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from . import plugins
from .agent_hooks import (DIRECT_MAIN, PULL_REQUEST, PULL_REQUEST_QUEUE, agent_parts, hosted_queue, integration,
                          project_settings)

# The rules, word for word the blocks under "Tell your agents" in the user guide (a test keeps them equal): RULE for
# a project that lands through the merge queue, PULL_REQUEST_RULE for one that integrates through pull requests.
RULE = """\
Never push to main. Commit on your own branch, then run `qk land --wait BRANCH` as a
background command from your own session's folder, even when the branch is checked out in
another worktree such as a subagent's, and follow it to its result. Exit 0 means landed, 1 means it came back
with a reason, and 75 means the queue is held or the wait reached its limit. Your branch is in the queue
only once the output says `queued ID` or `ID already holds`: it then stays queued if the wait ends at 75 or
is interrupted, so follow it with `qk queue wait ID`, or run the same `qk land --wait BRANCH` again, which
follows the entry already queued. While the output says that your commit `is not queued`, as it does while it
waits for conflicting entries ahead, nothing lands it: if the wait ends there, run the same command again, and
never report the branch as queued. Run tests and builds with `qk run LANE` or
`qk admit -- COMMAND`, never bare, so that they wait their turn on the shared Macs. Add `--here`
only when this session uses the products on this Mac afterwards or the command works on large local files, since
it waits for this Mac alone and delays all other work here. For any other reason to stay, do what
https://github.com/vocaro/queuekeeper/blob/main/doc/user_guide.md#keeping-work-on-this-mac says. Run unittest
suites with `qk unittest`, never `python3 -m unittest`. Send a long run's output to a file, never
through `tail` or `head`, and trim when reading it; `qk progress` says how far a run has got.
Never poll for a run in a `sleep` loop: a background command reports when it ends.
Do not commit, switch branch or otherwise move HEAD in a checkout while a `qk run` is running in it: a run on
this Mac then ends unmeasured (exit 3), so commit first or hold the commit until the run reports.
A commit that removes tests carries a trailer `Tests-Removed: LANE`, beside its other trailers, for each
lane that then runs fewer tests, or the queue sends the branch back; a gate that runs those lanes needs none of its own.
When a landing comes back with a conflict, settle it by rebasing your own commits onto
`origin/main`, not by merging main into the branch. Unlike other long runs, run `qk land --wait BRANCH`
bare, with no `cd`, redirect or wrapper around it: the background command's output file and exit
status already hold the result, and a permission rule that allows `qk land` matches only the bare
command, leaving a compound one to Claude Code auto mode's classifier, which may refuse it.
"""
PULL_REQUEST_RULE = """\
Never push to main or merge a pull request. Commit on your own branch, push it and open a
pull request; a person reviews and merges it. Then run `qk pr check` as a background command,
which tests the pull request on the shared Macs and posts the result on it, and follow it to its
result: exit 0 means every lane passed, 1 that one failed, and 75 that one gave no verdict and
needs another check. Check again after each push. Run tests and builds with `qk run LANE` or
`qk admit -- COMMAND`, never bare, so that they wait their turn on the shared Macs. Add `--here`
only when this session uses the products on this Mac afterwards or the command works on large local files, since
it waits for this Mac alone and delays all other work here. For any other reason to stay, do what
https://github.com/vocaro/queuekeeper/blob/main/doc/user_guide.md#keeping-work-on-this-mac says. Run unittest
suites with `qk unittest`, never `python3 -m unittest`. Send a long run's output to a file, never
through `tail` or `head`, and trim when reading it; `qk progress` says how far a run has got.
Never poll for a run in a `sleep` loop: a background command reports when it ends.
Do not commit, switch branch or otherwise move HEAD in a checkout while a `qk run` is running in it: a run on
this Mac then ends unmeasured (exit 3), so commit first or hold the commit until the run reports.
"""
PULL_REQUEST_QUEUE_RULE = """\
Never push to main or merge a pull request. Commit on your own branch, push it and open a
pull request; a person reviews it and labels it for the merge queue, which tests it with the
pull requests ahead of it and merges it. The label approves only what was pushed before it, so say
when you push again: a person must review that, take the label off and add it again. Run tests and builds with `qk run LANE` or
`qk admit -- COMMAND`, never bare, so that they wait their turn on the shared Macs. Add `--here`
only when this session uses the products on this Mac afterwards or the command works on large local files, since
it waits for this Mac alone and delays all other work here. For any other reason to stay, do what
https://github.com/vocaro/queuekeeper/blob/main/doc/user_guide.md#keeping-work-on-this-mac says. Run unittest
suites with `qk unittest`, never `python3 -m unittest`. Send a long run's output to a file, never
through `tail` or `head`, and trim when reading it; `qk progress` says how far a run has got.
Never poll for a run in a `sleep` loop: a background command reports when it ends.
Do not commit, switch branch or otherwise move HEAD in a checkout while a `qk run` is running in it: a run on
this Mac then ends unmeasured (exit 3), so commit first or hold the commit until the run reports.
"""
HOSTED_QUEUE_MODE = "hosted-pull-request-queue"
HOSTED_QUEUE_RULE = PULL_REQUEST_QUEUE_RULE.replace(
    "pull request; a person reviews it and labels it for the merge queue, which tests it with the\n"
    "pull requests ahead of it and merges it. The label approves only what was pushed before it, so say\n"
    "when you push again: a person must review that, take the label off and add it again.",
    "pull request and add the project's queue label. Queuekeeper waits for the configured checks\n"
    "and validates the combined candidate before merging it automatically. The label covers only what was\n"
    "pushed before it: after pushing again, take it off and add it again.")
RULES = {DIRECT_MAIN: RULE, PULL_REQUEST: PULL_REQUEST_RULE, PULL_REQUEST_QUEUE: PULL_REQUEST_QUEUE_RULE,
         HOSTED_QUEUE_MODE: HOSTED_QUEUE_RULE}
# What each integration is called where setup and check name it.
MODES = {DIRECT_MAIN: "landing through the merge queue", PULL_REQUEST: "integrating through pull requests",
         PULL_REQUEST_QUEUE: "landing labeled pull requests through the merge queue",
         HOSTED_QUEUE_MODE: "landing labeled pull requests using hosted batch checks"}
BEGIN = "<!-- queuekeeper:agents begin sha256={} -- written by `qk agents setup`; `qk agents remove` takes it out -->"
END = "<!-- queuekeeper:agents end -->"
FENCED = re.compile(r"^<!-- queuekeeper:agents begin sha256=([0-9a-f]{16})\b[^\n]*-->\n(.*?)^<!-- queuekeeper:agents end -->\n?",
                    re.MULTILINE | re.DOTALL)
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")
SETTINGS = Path(".claude/settings.json")
CODEX_HOOKS = Path(".codex/hooks.json")
SESSION_START, PRE_TOOL_USE = "session-start", "pre-tool-use"
EVENTS = {SESSION_START: ("SessionStart", None), PRE_TOOL_USE: ("PreToolUse", "Bash")}
# A command setup wrote, under whichever launcher: `qk hook session-start`, `python3 scripts/qk hook pre-tool-use`.
OURS = re.compile(r"(?:^|[\s/])qk hook (session-start|pre-tool-use)$")
TIMEOUT = 15


def rule_for(root):
    """(mode, rule) for the project at root: its integration's key in RULES, and that rule with what the plugins of its
    settings add to the end, sorted, so that the rule is the same whichever plugin loaded first. Raises whatever a plugin
    that does not load raises."""
    mode, settings = HOSTED_QUEUE_MODE if hosted_queue(root) else integration(root), project_settings(root)
    added = [text for part in plugins.AGENT_RULES if (text := part(settings))] if agent_parts(settings) else []
    return mode, "".join([RULES[mode], *sorted(added)])


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def block(body=RULE):
    return f"{BEGIN.format(digest(body))}\n{body}{END}\n"


def find_block(text):
    """(match, intact) for the fenced block in text, or (None, None) when it has none."""
    found = FENCED.search(text)
    if found is None: return None, None
    return found, digest(found.group(2)) == found.group(1)


# What the rule forbids, as a command an instruction can still give (vocaro/queuekeeper#481): the form, and what the
# rule says instead. A line that goes through `qk run` or `qk admit` is not a bare test or build.
CONFLICTS = (
    (re.compile(r"(?<![\w-])python[\d.]*\s+-m\s+unittest\b"), "runs unittest bare; the rule says `qk unittest`"),
    (re.compile(r"(?<![\w-])(?:swift\s+test|xcodebuild)\b"), "runs a test or build bare; the rule says `qk run LANE` "
                                                          "or `qk admit -- COMMAND`"),
    (re.compile(r"\bgit\s+push\b[^\n]*(?:\bHEAD:|\s|/)(?:main|master)(?![\w/.-])"), "pushes to main; the rule says never to"),
    (re.compile(r"\b(?:while|until)\b[^\n]*\bsleep\b"), "polls with a `sleep` loop; the rule says a background "
                                                      "command reports when it ends"),
    (re.compile(r"\b(?:qk\s+(?:run|admit|unittest)|xcodebuild|swift\s+test)\b[^\n|]*\|\s*(?:tail|head)\b"),
     "pipes a run's output through `tail` or `head`; the rule says to send it to a file"),
)
PULL_REQUEST_CONFLICT = (re.compile(r"\bgh\s+pr\s+merge\b"), "merges a pull request; the rule says a person does")
# A line that says what not to do is not one that tells an agent to do it.
PROHIBITION = re.compile(r"\b(?:never|not|don't|do not|avoid|instead of|rather than|refuses?|refused|forbids?|forbidden|"
                         r"must not|no longer)\b|n't\b", re.IGNORECASE)
ADMITTED = re.compile(r"\bqk\s+(?:run|admit)\b")


FENCE = re.compile(r"^\s*(?:```|~~~)")
SPAN = re.compile(r"(`+)(.+?)\1")


def code_of(text):
    """text's lines with all but code blanked: a line in a fenced block whole, else only its inline code spans."""
    fenced, kept = False, []
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            kept.append("")
        else: kept.append(line if fenced else " ".join(span.group(2) for span in SPAN.finditer(line)))
    return kept


def conflicts(path, text, mode, code_only=False):
    """(path, line number, line, why) for each line of text outside the Queuekeeper block that tells an agent to do
    what the rule for mode forbids. A line that states a prohibition, or runs a build through `qk run` or `qk admit`,
    is left out, so that a warning is nearly always a real contradiction. With code_only, as for a README that
    prose names commands in to explain them, only a fenced block or an inline code span can be a contradiction."""
    found, _ = find_block(text)
    skipped = range(text[:found.start()].count("\n"), text[:found.end()].count("\n")) if found else ()
    forms = CONFLICTS + ((PULL_REQUEST_CONFLICT,) if mode != DIRECT_MAIN else ())
    warned = []
    code = code_of(text) if code_only else None
    for number, line in enumerate(text.splitlines()):
        if number in skipped or PROHIBITION.search(line): continue
        seen = code[number] if code_only else line
        for form, why in forms:
            if form.search(seen) and not (form is CONFLICTS[1][0] and ADMITTED.search(seen)):
                warned.append((path, number + 1, line.strip(), why))
                break
    return warned


def conflict_line(path, number, line, why):
    return f'warning: {path}:{number}: "{line}" {why}; the agent is told both, so settle it by hand'


def toplevel(directory):
    try:
        found = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"], capture_output=True,
                               text=True, timeout=30)
    except (OSError, subprocess.SubprocessError): return None
    return Path(found.stdout.strip()) if found.returncode == 0 and found.stdout.strip() else None


def instruction_files(root, named):
    """The files named, else the first of AGENTS.md and CLAUDE.md that exists, else a new AGENTS.md."""
    if named: return [Path(path) if Path(path).is_absolute() else root / path for path in named]
    return [next((root / name for name in INSTRUCTIONS if (root / name).exists()), root / INSTRUCTIONS[0])]


def readme_conflicts(root, scanned, mode):
    """Warnings for the project's README.md (any case) at the root, unless it is among the files already scanned."""
    try: found = next((path for path in sorted(root.iterdir()) if path.name.lower() == "readme.md" and path.is_file()), None)
    except OSError: return []
    if found is None or any(found.resolve() == path.resolve() for path in scanned): return []
    try: return conflicts(found, found.read_text(), mode, code_only=True)
    except (OSError, ValueError): return []


def write_rule(path, force, mode, body):
    """Put the block of body, mode's rule, in path. Returns (status, line)."""
    try: text = path.read_text() if path.exists() else ""
    except OSError as error: return 2, f"{path}: cannot read: {error}"
    found, intact = find_block(text)
    if found is None:
        updated = text + ("\n" if text and not text.endswith("\n") else "") + ("\n" if text.strip() else "") + block(body)
        said = f"{path}: added the Queuekeeper rule"
    elif not intact and not force:
        return 1, (f"{path}: the Queuekeeper block was edited since it was written, so it is left as it is; "
                   "`qk agents setup --force` replaces it")
    elif found.group(0) == block(body):
        return 0, f"{path}: the Queuekeeper rule is current"
    else:
        updated = text[:found.start()] + block(body) + text[found.end():]
        other = other_mode(found.group(2), mode)
        said = f"{path}: rewrote the Queuekeeper rule" + (f", which was the rule for {MODES[other]}" if other else "")
    try: path.write_text(updated)
    except OSError as error: return 2, f"{path}: cannot write: {error}"
    return 0, said


def other_mode(written, mode):
    """The integration other than mode whose rule written is, whatever a plugin added to its end, or None."""
    return next((other for other, rule in RULES.items() if other != mode and written.startswith(rule)), None)


def remove_rule(path):
    try: text = path.read_text()
    except FileNotFoundError: return 0, f"{path}: absent, nothing to remove"
    except OSError as error: return 2, f"{path}: cannot read: {error}"
    found, intact = find_block(text)
    if found is None: return 0, f"{path}: holds no Queuekeeper block"
    if not intact:
        return 1, (f"{path}: the Queuekeeper block was edited since it was written, so it is left in place; "
                   "delete it by hand, between its two marker lines")
    before, after = text[:found.start()], text[found.end():]
    # The blank line setup put before the block goes with it.
    if before.endswith("\n\n"): before = before[:-1]
    updated = before + after
    try:
        if updated.strip(): path.write_text(updated)
        else: path.unlink()
    except OSError as error: return 2, f"{path}: cannot write: {error}"
    return 0, f"{path}: removed the Queuekeeper rule" + ("" if updated.strip() else ", and the file, now empty")


# Claude Code runs a hook in the session's current directory, which a Bash `cd` moves, and sets this to the project.
PROJECT_DIR = '"$CLAUDE_PROJECT_DIR"'
# Codex runs a hook in the directory the session started in, through the user's shell, and names the project nowhere.
CHECKOUT = '"$(git rev-parse --show-toplevel)"'
# Codex passes over a project's hook, saying so only as a session starts, until a person has trusted both. It takes a
# linked worktree's hooks from the main checkout's file, though only when the worktree has a .codex folder itself.
CODEX_TRUST = ("Codex runs these hooks only once a person has trusted the project and reviewed each hook with /hooks in "
               "Codex, and again after a hook changes; until then it skips them and the guard refuses nothing. In a "
               "linked worktree it reads them from the main checkout, so they must be there too")


@dataclass(frozen=True)
class HookFile:
    """An agent's file of hooks in a project: whose it is, where, and what a launcher's relative path is anchored on."""
    agent: str
    path: Path
    anchor: str
    anchored_on: str


CLAUDE = HookFile("Claude Code", SETTINGS, PROJECT_DIR, "$CLAUDE_PROJECT_DIR")
CODEX = HookFile("Codex", CODEX_HOOKS, CHECKOUT, "the checkout Git names")


def relative_words(words, root):
    """The indexes of the words of a launcher that name a path relative to the project: one with a slash that starts at
    neither /, ~ nor a variable, or an argument naming a file in the project. Such a launcher fails once a session
    leaves the project root (vocaro/queuekeeper#275); a bare command, found on PATH, does not."""
    return [index for index, word in enumerate(words)
            if not word.startswith(("/", "~", "$", "-"))
            and ("/" in word or (index and root is not None and (root / word).exists()))]


def anchored(launcher, root, anchor=PROJECT_DIR):
    """The launcher with each word relative to the project put after anchor, quoted for the shell."""
    words = shlex.split(launcher)
    relative = set(relative_words(words, root))
    return " ".join(anchor + "/" + shlex.quote(word.removeprefix("./")) if index in relative else shlex.quote(word)
                    for index, word in enumerate(words))


def unanchored(command, root, anchor=PROJECT_DIR):
    """True when a hook command of ours runs its launcher by a path relative to the session's directory, or by
    $CLAUDE_PROJECT_DIR in a file of an agent that does not set it, as one copied from Claude Code's settings does."""
    if anchor != PROJECT_DIR and "CLAUDE_PROJECT_DIR" in command: return True
    launcher = command.strip().removesuffix(f" hook {OURS.search(command.strip()).group(1)}")
    try: return bool(relative_words(shlex.split(launcher), root))
    except ValueError: return False


def hook_command(launcher, name):
    return f"{launcher} hook {name}"


def read_settings(path):
    """The settings as an object, {} when the file is absent. Raises ValueError for a file that is not one."""
    try: text = path.read_text()
    except FileNotFoundError: return {}
    settings = json.loads(text) if text.strip() else {}
    if not isinstance(settings, dict): raise ValueError(f"{path} does not hold a JSON object")
    return settings


def write_settings(path, settings):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(settings, indent=2) + "\n")
    os.replace(staged, path)


def commands_of(settings, event):
    """Each hook command of event in settings, as (group, hook)."""
    for group in (settings.get("hooks") or {}).get(event) or []:
        if not isinstance(group, dict): continue
        for hook in group.get("hooks") or []:
            if isinstance(hook, dict) and isinstance(hook.get("command"), str): yield group, hook


def ours(hook):
    """Which of setup's hooks a hook entry runs, or None for anyone else's."""
    if not isinstance(hook, dict) or not isinstance(hook.get("command"), str): return None
    found = OURS.search(hook["command"].strip())
    return found.group(1) if found else None


def installed(settings, name):
    return [hook["command"] for _, hook in commands_of(settings, EVENTS[name][0]) if ours(hook) == name]


def add_hook(settings, name, launcher, root=None, anchor=PROJECT_DIR):
    """Add the hook name in settings unless one of ours is there already, anchoring one that an earlier setup wrote
    with a relative launcher. True when it changed settings."""
    changed = False
    for _, hook in commands_of(settings, EVENTS[name][0]):
        if ours(hook) == name and unanchored(hook["command"], root, anchor):
            hook["command"] = hook_command(launcher, name)
            changed = True
    if installed(settings, name): return changed
    event, matcher = EVENTS[name]
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict): raise ValueError("its hooks is not an object")
    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list): raise ValueError(f"its hooks.{event} is not a list")
    group = {"hooks": [{"type": "command", "command": hook_command(launcher, name), "timeout": TIMEOUT}]}
    if matcher: group = {"matcher": matcher, **group}
    groups.append(group)
    return True


def remove_hooks(settings):
    """Take every hook command of ours out of settings, and the groups, events and hooks object left empty. The names
    of the hooks removed."""
    removed = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict): return removed
    for name, (event, _) in EVENTS.items():
        groups = hooks.get(event)
        if not isinstance(groups, list): continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            kept = [hook for hook in group["hooks"] if ours(hook) != name]
            if len(kept) != len(group["hooks"]): removed.append(name)
            if kept: kept_groups.append({**group, "hooks": kept})
        if kept_groups: hooks[event] = kept_groups
        else: hooks.pop(event)
    if not hooks: settings.pop("hooks")
    return removed


def write_hooks(root, file, wanted, launcher):
    """Put the hooks wanted in an agent's file, and anchor any of ours there already. Returns (status, lines)."""
    path, lines = root / file.path, []
    command = anchored(launcher, root, file.anchor)
    try:
        settings = read_settings(path)
        before = {name: installed(settings, name) for name in EVENTS}
        # A hook there already is anchored too, wanted or not.
        added = [name for name in EVENTS if (name in wanted or before[name])
                 and add_hook(settings, name, command, root, file.anchor)]
        if added:
            write_settings(path, settings)
            if command != launcher:
                lines.append(f"{file.agent}'s hooks run `{command}`, anchored on the project, since {file.agent} runs a "
                             "hook wherever the session is")
        for name in EVENTS:
            if name in added and before[name]:
                lines.append(f"{path}: anchored the {EVENTS[name][0]} hook on the project: `{installed(settings, name)[0]}`")
            elif name in added: lines.append(f"{path}: added the {EVENTS[name][0]} hook `{hook_command(command, name)}`")
            elif installed(settings, name): lines.append(f"{path}: the {EVENTS[name][0]} hook was there already")
    except (OSError, ValueError) as error:
        return 2, [f"{path}: left as it is: {error}"]
    if file is CODEX and any(installed(settings, name) for name in EVENTS): lines.append(CODEX_TRUST)
    return 0, lines


def setup(root, args):
    mode = integration(root)
    try: rule_mode, rule = rule_for(root)
    except Exception as error:  # noqa: BLE001 -- whatever a plugin raises as it loads
        print(f"queuekeeper: a plugin that adds to the project's agent rule did not load, so nothing was written: {error}",
              file=sys.stderr)
        return 2
    status, lines = 0, [f"the project is {MODES[rule_mode]} (\"integration\" in queuekeeper.json), so agents get that rule"]
    warnings, files = [], instruction_files(root, args.file)
    for path in files:
        found, said = write_rule(path, args.force, rule_mode, rule)
        status = max(status, found)
        lines.append(said)
        if found != 2:
            try: warnings.extend(conflicts(path, path.read_text(), mode))
            except OSError: pass
    warnings.extend(readme_conflicts(root, files, mode))
    for file, wanted in ((CLAUDE, EVENTS if args.guard else (SESSION_START,)), (CODEX, EVENTS if args.guard else ())):
        found, said = write_hooks(root, file, wanted, args.launcher)
        status = max(status, found)
        lines.extend(said)
    for line in lines: print(line)
    for warning in warnings: print(conflict_line(*warning))
    if status == 0 and mode == PULL_REQUEST_QUEUE and main_integration(root) != PULL_REQUEST_QUEUE:
        # origin/main does not take labeled pull requests yet, so the change that makes it do so is merged by hand.
        print("commit these files on a branch and open a pull request, which a person merges by hand: origin/main "
              "does not land labeled pull requests until this change is on it; later pull requests are labeled")
    elif status == 0 and rule_mode == HOSTED_QUEUE_MODE:
        print("commit these files on a branch, open a pull request and add the queue label once hosted validation is configured on main")
    elif status == 0 and mode == PULL_REQUEST_QUEUE:
        print("commit these files on a branch, open a pull request and have a person label it for the merge queue, "
              "so that every worktree has them once it lands")
    elif status == 0 and mode == PULL_REQUEST:
        print("commit these files on a branch and merge them through a pull request, so that every worktree has them")
    elif status == 0:
        print("commit these files on a branch and land them with `qk land --wait`, so that every worktree has them")
    return status


def remove(root, args):
    status, lines = 0, []
    for path in instruction_files(root, args.file) if args.file else [root / name for name in INSTRUCTIONS]:
        found, said = remove_rule(path)
        status = max(status, found)
        if args.file or "absent" not in said: lines.append(said)
    for file in (CLAUDE, CODEX):
        path = root / file.path
        try:
            settings = read_settings(path)
            removed = remove_hooks(settings)
            if removed:
                if settings: write_settings(path, settings)
                else: path.unlink()
                lines.append(f"{path}: removed the {' and '.join(EVENTS[name][0] for name in removed)} hook"
                             + ("" if settings else ", and the file, now empty"))
            elif path.exists(): lines.append(f"{path}: holds no Queuekeeper hook")
        except (OSError, ValueError) as error:
            status = 2
            lines.append(f"{path}: left as it is: {error}")
    for line in lines: print(line)
    return status


def check(root, args):
    """Exit 0 when the project's integration's rule and the SessionStart hook are both in place."""
    mode, rule, wrong = integration(root), False, False
    try: rule_mode, body = rule_for(root)
    except Exception as error:  # noqa: BLE001 -- whatever a plugin raises as it loads
        print(f"queuekeeper: a plugin that adds to the project's agent rule did not load, so nothing was checked: {error}",
              file=sys.stderr)
        return 1
    files = instruction_files(root, args.file) if args.file else [root / name for name in INSTRUCTIONS]
    for warning in readme_conflicts(root, files, mode): print(conflict_line(*warning))
    for path in files:
        try: text = path.read_text()
        except OSError: continue
        found, intact = find_block(text)
        if found is None: continue
        rule = True
        for warning in conflicts(path, text, mode): print(conflict_line(*warning))
        current = found.group(0) == block(body)
        if other := other_mode(found.group(2), rule_mode) if intact else None:
            wrong = True
            print(f"{path}: the Queuekeeper rule for {MODES[other]}, but the project is {MODES[rule_mode]}: "
                  "`qk agents setup` rewrites it")
            continue
        print(f"{path}: the Queuekeeper rule, " + ("current" if current else "written by another version, which "
              "`qk agents setup` rewrites" if intact else "edited since it was written"))
    if not rule: print("no agent instructions hold the Queuekeeper rule: `qk agents setup` writes it")
    started, broken = False, False
    for file in (CLAUDE, CODEX):
        path = root / file.path
        try: settings = read_settings(path)
        except (OSError, ValueError) as error:
            print(f"{path}: unreadable: {error}")
            broken = True
            continue
        hooked = {name: installed(settings, name) for name in EVENTS}
        if file is CLAUDE: started = bool(hooked[SESSION_START])
        for name in EVENTS:
            print(f"{path}: {EVENTS[name][0]} " + (f"hook `{hooked[name][0]}`" if hooked[name] else "hook absent"))
            for command in hooked[name]:
                if unanchored(command, root, file.anchor):
                    broken = True
                    print(f"{path}: the {EVENTS[name][0]} hook `{command}` runs its launcher by a path that {file.agent} "
                          "resolves relative to the session's directory, or not at all, so it fails once a session leaves "
                          f"the project root; `qk agents setup` anchors it on {file.anchored_on}")
        if file is CODEX and any(hooked.values()): print(CODEX_TRUST + ". This check does not see whether that was done")
    return 0 if rule and started and not broken and not wrong else 1


def main_integration(root):
    """origin/main's integration as last fetched, read raw, or None when it has no readable queuekeeper.json."""
    try:
        shown = subprocess.run(["git", "-C", str(root), "show", "refs/remotes/origin/main:queuekeeper.json"],
                               capture_output=True, text=True, timeout=30)
        return json.loads(shown.stdout).get("integration", DIRECT_MAIN) if shown.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError): return None


def doctor_warnings(root, config):
    """A warning for each agent instructions file holding the other integration's rule, unedited, which tells the
    project's agents to reach main the way it does not (vocaro/queuekeeper#374)."""
    mode = config.get("integration", DIRECT_MAIN) if config.get("integration") in RULES else DIRECT_MAIN
    if mode == PULL_REQUEST_QUEUE and config.get("pullRequests", {}).get("validation") in ("hosted", "combined"):
        mode = HOSTED_QUEUE_MODE
    warnings = []
    for name in INSTRUCTIONS:
        try: found, intact = find_block((Path(root) / name).read_text())
        except OSError: continue
        if found is not None and intact and (other := other_mode(found.group(2), mode)):
            warnings.append(f"{name} tells agents the rule for {MODES[other]}, but queuekeeper.json's integration "
                            f"is {mode}: run `qk agents setup` to write the rule that fits")
    return warnings


def doctor_notes(root):
    """A note when the project's coding agents have no Queuekeeper rule, or Claude Code no session-start hook, as
    `qk agents check` finds them (vocaro/queuekeeper#676). A project with neither agent instructions nor a .claude folder
    shows no sign of agents and gets none, nor does one that lacks only the guard, a choice. The hooks count only
    where Claude Code is used: a CLAUDE.md or a .claude folder."""
    root, texts = Path(root), {}
    for name in INSTRUCTIONS:
        try: texts[name] = (root / name).read_text()
        except (OSError, UnicodeError): continue
    claude = "CLAUDE.md" in texts or (root / SETTINGS.parent).is_dir()
    if not texts and not claude: return []
    missing = []
    if not any(find_block(text)[0] for text in texts.values()):
        missing.append(f"{' and '.join(texts) or 'the project'} {'hold' if len(texts) > 1 else 'holds'} no Queuekeeper rule")
    if claude:
        try: settings = read_settings(root / SETTINGS)
        except (OSError, ValueError): settings = None  # `qk agents check` says why it cannot be read.
        if settings is not None and not installed(settings, SESSION_START):
            absent = [EVENTS[name][0] for name in EVENTS if not installed(settings, name)]
            missing.append(f"{SETTINGS} has no Queuekeeper {' or '.join(absent)} hook")
    if not missing: return []
    return [f"the project's coding agents are not set up for Queuekeeper: {', and '.join(missing)}. `qk agents check` says "
            "what is in place, and `qk agents setup --guard` adds the rule and the hooks"]


def main(argv, project=None):
    parser = argparse.ArgumentParser(prog="qk agents", description="Wire a project's coding agents to the queue: the "
                                     "rule in their instructions, and the hooks of Claude Code in .claude/settings.json "
                                     "and of Codex in .codex/hooks.json.")
    actions = parser.add_subparsers(dest="action", required=True)
    for name, described in (("setup", "write the rule and merge the hooks; run again to bring them up to date"),
                            ("remove", "take out the rule, unless edited since, and the hooks setup added"),
                            ("check", "say what is in place; exit 0 when the rule and Claude Code's SessionStart hook are")):
        action = actions.add_parser(name, help=described)
        action.add_argument("--file", action="append", metavar="PATH",
                            help="the agent instructions to change, relative to the project; repeat for more. Without "
                                 "it, setup uses AGENTS.md, else CLAUDE.md, else creates AGENTS.md, and remove and "
                                 "check read both")
        if name == "setup":
            action.add_argument("--guard", action="store_true", help="add the PreToolUse guard, which refuses git push "
                                "to main, git merge on main, moving main with update-ref or branch -f, and gh pr merge, "
                                "and both hooks for Codex, which skips them until a person reviews them with /hooks")
            action.add_argument("--launcher", default="qk", help="the command that runs Queuekeeper in the hooks "
                                "(default qk; for example python3 scripts/qk). A path in it relative to the project is anchored "
                                "on the project, so that the hooks run wherever the session has gone")
            action.add_argument("--force", action="store_true", help="replace a block edited since it was written")
    args = parser.parse_args(argv)
    if getattr(args, "launcher", "qk") and not shlex.split(getattr(args, "launcher", "qk")):
        parser.error("--launcher names no command")
    root = toplevel(Path(project or ".").resolve())
    if root is None:
        print("queuekeeper: qk agents runs in a Git checkout", file=sys.stderr)
        return 2
    return {"setup": setup, "remove": remove, "check": check}[args.action](root, args)
