"""How plugin options and operations join the core's parser, even for commands read before any plugin loads.

When the parser does not recognize a command, option or operation, the plugins' registrations tell us which
plugin supplies it.
"""
import argparse
import json
import os
import subprocess
import sys
from importlib.metadata import packages_distributions

from . import config, isolation, plugins, visibility

HELP = {"-h", "--help"}


def subcommands(parser):
    """{word: its parser} for the commands or operations a parser groups, or {} when it groups none."""
    return next((action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)), {})


def option_names(parser):
    return {name for action in parser._actions for name in action.option_strings}


def usage(command):
    """What command's own usage line adds for the options plugins gave it, with a space after it, or ''."""
    words = []
    for options in plugins.COMMAND_OPTIONS.get(command, ()):
        if options.usage is not None: words.append(options.usage)
        else:
            for action in plugins.option_actions(options):
                value = "" if action.nargs == 0 else f" {action.metavar or action.dest.upper()}"
                words.append(f"[{action.option_strings[0]}{value}]")
    return "".join(f"{word} " for word in words)


def attach(commands):
    """Add what the loaded plugins registered to the parsers in commands, {word: parser}. One that collides with the
    core's own raises ValueError, naming the plugin; a visibility feature is said and left out instead, since a broken
    feature never costs its owner the command (visibility.load)."""
    features = set(visibility.available().values())

    def each(entries, add):
        for owner, entry in entries:
            try: add(entry)
            except ValueError as error:
                if owner not in features: raise
                print(f"queuekeeper: {error}; that feature's option is left out", file=sys.stderr)

    each([(operation.owner, (command, name, operation)) for (command, name), operation in plugins.OPERATIONS.items()],
         lambda entry: attach_operation(commands, *entry))
    each([(plugins.owner_of(options), options) for held in plugins.COMMAND_OPTIONS.values() for options in held],
         lambda options: attach_options(commands, options))


def attach_operation(commands, command, name, operation):
    named = next((action for action in commands[command]._actions if isinstance(action, argparse._SubParsersAction)),
                 None) if command in commands else None
    if named is None: raise ValueError(f"{operation.owner} adds the operation qk {command} {name}, and qk {command} groups none")
    if name in named.choices:
        raise ValueError(f"{operation.owner} adds the operation qk {command} {name}, which Queuekeeper itself has")
    operation.add_arguments(named.add_parser(name, help=operation.help))


def attach_options(commands, options):
    owner, said, parser = plugins.owner_of(options), f"qk {' '.join(options.command)}", None
    for word in options.command:
        parser = (commands if parser is None else subcommands(parser)).get(word)
        if parser is None: raise ValueError(f"{owner} adds options to {said}, which is no command")
    own, meanings = option_names(parser), {action.dest for action in parser._actions}
    for action in plugins.option_actions(options):
        for name in action.option_strings:
            # argparse reads an unambiguous beginning of an option as that option, so a plugin's --iso would take over
            # what is read as --isolation before the plugin loads.
            taken = next((core for core in sorted(own) if core.startswith(name)), None)
            if taken: raise ValueError(f"{owner} adds {name} to {said}, where Queuekeeper itself reads it as {taken}")
        if action.dest in meanings:
            raise ValueError(f"{owner} adds {action.option_strings[0]} to {said} as {action.dest}, which another argument "
                             "of the command already is")
    options.add(parser.add_argument_group(f"options of the {owner} plugin"))


def read(parser, commands, words, folder):
    """The arguments words give, read by a parser that has the loaded plugins' options. A word none of them takes ends the
    command as argparse does, followed by the plugin that has it, when one that is not loaded does."""
    try:
        args, unread = parser.parse_known_args(words)
        if unread: parser.error(f"unrecognized arguments: {' '.join(unread)}")
    except SystemExit as stopped:
        if stopped.code:
            for line in owners(commands, words, folder): print(f"queuekeeper: {line}", file=sys.stderr)
        raise
    return args


def path_of(commands, words):
    """(the command words name, as a tuple; its parser; the word after it) from {word: parser}."""
    if words[:1] == ["--project"]: words = words[2:]
    elif words[:1] and words[0].startswith("--project="): words = words[1:]
    path, parser = (), None
    for word in words:
        nested = (commands if parser is None else subcommands(parser))
        if word not in nested: return path, parser, word
        path, parser = (*path, word), nested[word]
    return path, parser, None


def unavailable_command(name, folder):
    """Explain a missing plugin command. Features and the old plugins key have their own messages in cli.perform."""
    if name.startswith("-") or name in visibility.available() or config.renamed_plugins_key(folder): return None
    owner = inventory()["commands"].get(name)
    if not owner or owner in plugins.LOADED or listed(owner, folder): return None
    return (f"qk {name} is unavailable because this project does not enable the {owner} plugin. "
            f"Check plugins in {config.FILE} or select another project with `qk --project PATH`.")


def owners(commands, words, folder):
    """Lines that name the plugin of each option, and of the operation, in words that no loaded parser takes. Only a
    refusal asks, since the answer loads every plugin in a process of its own."""
    path, parser, after = path_of(commands, words)
    if parser is None: return []
    known = option_names(parser)
    asked = [word.partition("=")[0] for word in words if word.startswith("--") and len(word) > 2]
    unknown = [name for name in dict.fromkeys(asked)
               if name != "--project" and not any(option.startswith(name) for option in known)]
    operation = after if after and subcommands(parser) and not after.startswith("-") else None
    if operation is not None: unknown = []  # Its options are the operation's, which the plugin adds with it.
    if not unknown and operation is None: return []
    found = inventory()
    command = " ".join(path)
    lines = [(owner, f"{name} is an option of qk {command}") for name in unknown
             for option, owner in found["options"].get(command, {}).items() if option == name]
    if operation is not None and (owner := found["operations"].get(f"{command} {operation}")):
        lines.append((owner, f"qk {command} {operation} is an operation"))
    return [f"{said} that the {owner} plugin adds, and {missing(owner, folder)}" for owner, said in lines]


def listed(owner, folder):
    """Whether the project lists this plugin, even if the command left it out."""
    try: return any(module == owner for module, _ in config.plugins_of(folder))
    except (OSError, ValueError): return False


def missing(owner, folder):
    """Why the plugin owner is not loaded, and what loads it, for the project in folder."""
    feature = next((name for name, module in visibility.available().items() if module == owner), None)
    if feature is not None: return f"that feature is off or did not load: `qk features enable {feature}` turns it on"
    if listed(owner, folder): return "this command did not load it, although the project lists it"
    return (f"the project does not switch that plugin on: list {owner}, or a plugin that requires it, in plugins in "
            f"{config.FILE}")


# Run in a process of its own, so that registering every plugin leaves this one's registries as the project has them.
EVERY_PLUGIN = """
import json, sys
from queuekeeper import parameters, plugins
commands = {}
for name in json.loads(sys.argv[1]):
    try: plugins.load([name], command_owners=commands)
    except Exception: pass
print(json.dumps({"commands": commands, **parameters.registered()}))
"""


def registered():
    """What the plugins loaded here add: {"options": {command: {option: plugin}}, "operations": {command: plugin}}."""
    return {"options": {" ".join(command): {name: plugins.owner_of(options) for options in held
                                            for action in plugins.option_actions(options) for name in action.option_strings}
                        for command, held in plugins.COMMAND_OPTIONS.items()},
            "operations": {f"{command} {name}": operation.owner for (command, name), operation in plugins.OPERATIONS.items()}}


def shipped():
    """The modules of the plugins that come with Queuekeeper: a checkout's components, or an installation's packages."""
    from .checkout import components
    installed = {module for module, names in packages_distributions().items()
                 if any(name.lower().replace("_", "-").startswith("queuekeeper-") for name in names)}
    return sorted({*components(), *visibility.available().values(), *installed})


def inventory():
    """The commands and parameters of every plugin that comes with Queuekeeper, empty when they cannot be asked."""
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    try:
        answered = subprocess.run([sys.executable, "-c", EVERY_PLUGIN, json.dumps(shipped())], capture_output=True, text=True,
                                  timeout=60, env=environment, cwd=config.TOOLKIT_ROOT)
        return json.loads(answered.stdout.splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {"commands": {}, "options": {}, "operations": {}}


def refuse_unread(root, args, unread):
    """Raise isolation.Invalid when the command args were read for, which has words the core's own parser does not know,
    could run a lane that needs isolation. A plugin's option may take the next word as its value, so before the plugin
    loads nothing says which word is the lane or the commit: each that could be is taken to be it."""
    option = next(word for word in unread if word.startswith("--")).partition("=")[0]
    words = [word for word in unread if not word.startswith("--")]
    project, policy = isolation.working_tree(root), isolation.operator(root)
    refusal = isolation.Invalid(
        f"{option} is not an option of Queuekeeper's own, and what this command names may need isolation, which is "
        f"decided before the plugin that could add the option loads. Run it without {option}. Nothing ran")
    if args.action == "run" or (args.action == "remote" and args.operation == "run"):
        lanes = project.get("lanes", {}) if isinstance(project.get("lanes"), dict) else {}
        named = [word for word in dict.fromkeys([args.lane, *words]) if word in lanes or word in policy]
        if args.isolation or isolation.requirements(project, named, policy): raise refusal
        return
    from . import merge_queue
    projects = [project]
    if args.action in ("land", "queue"):
        # A pull request's commit is not here yet, so nothing can be read of it.
        if getattr(args, "pr", None) is not None: raise refusal
        target = merge_queue.repository(root, args.repo) if getattr(args, "repo", None) else root
        policy = policy or isolation.operator(target)
        for revision in dict.fromkeys([merge_queue.MAIN, args.reference or "HEAD", *words]):
            try: projects.append(merge_queue.isolation_data(target, revision))
            except (RuntimeError, ValueError): continue  # Not a commit, so not what is landed.
    if policy or any(isolation.declared(each) for each in projects): raise refusal
