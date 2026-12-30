"""What a project with a simulator pool tells its coding agents, and what the guard refuses them: every simulator
comes from the pool, since nothing reserves, accounts for or cleans up one made beside it (vocaro/queuekeeper#676).

`qk agents setup` writes RULE at the end of the project's rule, and Claude Code's PreToolUse guard asks refused about
each command that names simctl. The guard sees only Bash, so RULE covers the simulator tools of MCP servers."""
from pathlib import Path

# Word for word the block tagged simulatorPool under "Tell your agents" in the user guide (a test keeps them equal).
RULE = """\
**Simulators**

- Take every simulator from this project's pool, also for a quick check by hand:
  `qk admit --here -- qk apple simulator-pool take --device TYPE --runtime RUNTIME` prints its UDID, and
  `qk apple simulator-pool release UDID` gives it back when you are done. `qk apple simulator-tests` takes its own.
- Never create or clone a simulator yourself, and never use one of another project, another session or Xcode's defaults.
- Give the UDID that `take` printed to every tool that drives a simulator, one from an MCP server included, before it
  attaches to a device or picks one itself; never a name or `booted`.
"""
# The options of xcrun and of simctl, before the tool and the action, that take the next word as their value.
VALUED = {"-sdk", "--sdk", "-toolchain", "--toolchain", "--set", "--profiles"}
MAKES = ("create", "clone")


def after_options(words):
    """words from the first that is neither an option nor an option's value."""
    index = 0
    while index < len(words) and words[index].startswith("-"): index += 2 if words[index] in VALUED else 1
    return words[index:]


def simctl_action(words):
    """The simctl action a simple command runs, itself or through xcrun, or None."""
    if words and Path(words[0]).name == "xcrun": words = after_options(words[1:])
    if not words or Path(words[0]).name != "simctl": return None
    return next(iter(after_options(words[1:])), None)


def rule(config):
    return RULE if config.get("simulatorPool") else None


def refused(words, config):
    """Why the guard refuses an agent words in a project with a pool, or None. Only making a simulator is refused. Booting,
    erasing or deleting one another session holds is not: the guard sees the command before the shell expands it, so
    a device is mostly a variable's name, and the owner a reservation names need not be the session's id (`take
    --owner`, QUEUEKEEPER_DEVICE_OWNER)."""
    pool, action = config.get("simulatorPool"), simctl_action(words)
    if not pool or action not in MAKES: return None
    return (f"`simctl {action}` would make a simulator outside the {pool} pool, which nothing reserves, accounts for or "
            "cleans up. Take one from the pool: `qk admit --here -- qk apple simulator-pool take --device iPhone-17-Pro "
            "--runtime iOS-27-2`, with your device type and runtime, makes a member when none is free, boots it and prints "
            "its UDID. Give it back with `qk apple simulator-pool release UDID`.")


def register(plugins):
    if rule not in plugins.AGENT_RULES: plugins.AGENT_RULES.append(rule)
    if refused not in plugins.AGENT_GUARDS: plugins.AGENT_GUARDS.append(refused)
