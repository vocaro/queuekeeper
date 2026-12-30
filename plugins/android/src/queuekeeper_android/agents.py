"""What a project with an emulator pool tells its coding agents: every emulator comes from the pool, since one started
beside it is outside the reservations and may be one another session holds (vocaro/queuekeeper#733).

`qk agents setup` writes RULE at the end of the project's rule. The guard refuses nothing for it."""

# Word for word the block tagged emulatorPool under "Tell your agents" in the user guide (a test keeps them equal).
RULE = """\
**Emulators**

- Take every emulator from this project's pool, also for a quick check by hand:
  `qk admit --here -- qk android emulator-pool take --purpose "WHY"` prints its AVD and adb serial as JSON (`--help` has
  the options for its device and image), and
  `qk android emulator-pool release --serial SERIAL --outcome "RESULT"` stops it and gives it back when you are done.
  `qk android emulator-tests` and `qk android cargo` take their own.
- Never create an AVD or start an emulator yourself, and never use one of another project or another session.
- Name that serial in every `adb` command, as `adb -s SERIAL`, and give it to every other tool that drives an emulator;
  never rely on the only one running.
"""


def rule(config):
    return RULE if config.get("emulatorPool") else None


def register(plugins):
    if rule not in plugins.AGENT_RULES: plugins.AGENT_RULES.append(rule)
