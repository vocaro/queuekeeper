"""A run's pin set: one commit for each folder beside the project that its plugins load from.

A project's queuekeeper.json may load a plugin from a folder beside it, `../NAME/...`, and that folder's own
queuekeeper.json may name, under "siblings", further folders its code loads from, each with the environment variable
it finds the folder by (config.sibling_variables).
Queuekeeper itself is held still for a run by QUEUEKEEPER_ROOT; those folders were not, so a landing in one while a
run of hours went on reached the run's later lanes and the qk commands nested in them, which then loaded an adapter
that no longer matched the Queuekeeper they ran (vocaro-engineering#497).

What runs lanes pins them: the merge queue's worker for each round, `qk run`, and a caller that runs lanes one after
another, such as the toolkit's `eng checkpoint`. Each folder is pinned at its origin/main, as this Mac's own checkout of
it names that, or at the exact commit the project declares. `qk run --sibling NAME=WHERE` can choose another
commit or checkout. The set travels in
QUEUEKEEPER_SIBLINGS, {NAME: {"commit", "root"}} as JSON, and every qk command that finds it set loads the project's
plugins from each root in place of the folder (config.plugins_of), sets each folder's variable, where it has
one, to its root for itself and what it starts (exported), and makes no set of its own. A root is the Mac's one
checkout of that folder at that commit (offload_host.pinned_checkout), which nothing moves.

Nothing is sent to another Mac but the commits: it takes each from its own checkout of the folder
(offload_host.place_siblings). A commit its origin lacks, one chosen with --sibling that is not pushed, therefore
runs on this Mac only.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess

from . import git_state, offload_host

VARIABLE = offload_host.PIN_VARIABLE
MAIN = "refs/remotes/origin/main"


class Unpinned(RuntimeError):
    """A pin set that cannot be made or used. Raised while Queuekeeper starts, it ends the command as one that could
    not start (cli.could_not_start): nothing ran, and it says nothing of the project's commits."""


class FetchUnavailable(Unpinned):
    """The requested sibling revision could not be checked because its fetch failed."""


def held(variables=None):
    """The pin set this process runs under, {NAME: {"commit", "root"}}, or None when it runs under none."""
    text = (os.environ if variables is None else variables).get(VARIABLE)
    if not text: return None
    try:
        pins = json.loads(text)
        if not isinstance(pins, dict) or not all(isinstance(pin, dict) and isinstance(pin.get("commit"), str)
                                                 and isinstance(pin.get("root"), str) for pin in pins.values()):
            raise ValueError("it names no commit and root for each folder")
    except ValueError as error:
        raise Unpinned(f"{VARIABLE} holds no pin set: {error}")
    return pins


def verify(pins):
    """Refuse a pin set whose checkouts are not what it says: a folder the Mac that made it could not take (its
    "error"), a root that is no longer there, as when the set outlived its run, or one at another commit. Reading a
    checkout's HEAD runs no Git, since every qk command under a pinned run does this."""
    for name, pin in (pins or {}).items():
        at = f"{name} pinned at {pin['commit'][:12]} for this run"
        if pin.get("error"): raise Unpinned(f"{at} could not be had on this Mac: {pin['error']}")
        found = offload_host.pin_head(pin["root"])
        if found is None: raise Unpinned(f"{at} has no checkout at {pin['root']}, which {VARIABLE} names")
        if found != pin["commit"]:
            raise Unpinned(f"{at} is at {found[:12]} in {pin['root']}, which {VARIABLE} names")


def folder(path, pins):
    """Where a plugin's folder `../NAME/REST` is under pins: REST in NAME's pinned root, or None for a path
    that names no pinned folder, which is then found beside the project as ever."""
    parts = Path(path).parts
    if not pins or len(parts) < 2 or parts[0] != ".." or parts[1] not in pins: return None
    return str(Path(pins[parts[1]]["root"]).joinpath(*parts[2:]))


def clone(root, name):
    """This Mac's own checkout of name, a folder beside the project at root: beside its main checkout."""
    return (git_state.main_checkout(root) or Path(root)).resolve().parent / name


def git(directory, *arguments):
    try: return offload_host.pin_git(directory, *arguments)
    except (RuntimeError, OSError) as error:
        if Path(directory).is_dir() and not (Path(directory) / ".git").exists():
            raise Unpinned(f"{error}; {offload_host.bare_folder_advice(directory)}")
        raise Unpinned(str(error))


def fetch_main(checkout):
    """Fetch checkout's origin/main: None, or why it could not be fetched."""
    try: git(checkout, "fetch", "--no-tags", "--quiet", "origin", f"refs/heads/main:{MAIN}")
    except Unpinned as error: return str(error)
    return None


def main_commit(checkout):
    """The commit checkout's origin/main names, as last fetched."""
    return git(checkout, "rev-parse", "--verify", "--quiet", f"{MAIN}^{{commit}}")


def pushed(checkout, commit):
    """Whether a branch of checkout's origin holds commit, as its remote-tracking refs say, so that another Mac
    can fetch it."""
    try: return bool(git(checkout, "for-each-ref", "--count=1", "--contains", commit, "refs/remotes"))
    except Unpinned: return False


def chosen(root, names, given):
    """What `--sibling NAME=WHERE`, each of given, chooses: {NAME: (checkout to take it from, commit, WHERE)}.
    WHERE is a commit of this Mac's checkout of NAME, or a checkout's path, whose working tree it then is: HEAD, or
    a snapshot commit of its changes, which no branch holds (remote.snapshot). A ValueError says what is wrong with
    one."""
    choices = {}
    for entry in given:
        name, _, where = entry.partition("=")
        if not name or not where: raise ValueError(f"--sibling {entry} names no folder and commit: --sibling NAME=WHERE")
        if name not in names:
            raise ValueError(f"--sibling names {name}, which is no folder the project's plugins load from"
                             + (f": they load from {', '.join(names)}" if names else ", as they load from none"))
        if name in choices: raise ValueError(f"--sibling names {name} twice")
        path = Path(where).expanduser()
        if path.is_dir():
            from . import remote  # which imports config, which imports this module
            try: commit = remote.snapshot(path.resolve())[0]
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                raise ValueError(f"--sibling {entry}: no commit holds {path}'s working tree: {error}")
            choices[name] = (path.resolve(), commit, where)
            continue
        own = clone(root, name)
        try: commit = git(own, "rev-parse", "--verify", "--quiet", f"{where}^{{commit}}")
        except Unpinned: raise ValueError(f"--sibling {entry}: {where} is no directory and no commit of {own}")
        choices[name] = (own, commit, where)
    return choices


def make(root, names, choices=None, fetch=False, say=None, reuse=None):
    """Make a run's pin set from its sibling declarations (config.siblings_in). An explicit choice
    wins over an exact revision, which wins over origin/main. Reuse carries floating pins into
    another tree the same queue round evaluates. Read each selected sibling's dependencies from
    that checkout. A floating folder can load as it stands when there is no origin/main to pin.

    Fetch is True to fetch each floating folder first, or a function of its checkout that does so and raises for
    itself. With True, a fetch that fails pins the origin/main already held, and says so: an Unpinned here would
    be read as the fault of the tree that declares the folder (Worker.batch_stops_start), though the failed fetch
    says nothing of it (vocaro/queuekeeper#450)."""
    from . import config  # which imports this module
    if isinstance(names, dict):
        wanted = dict(names)
    else:
        # Callers such as eng checkpoint pass a list of folders. Keep any exact declarations
        # for those folders before handing the set to nested qk commands.
        wanted = dict.fromkeys(names)
        try: declared = config.sibling_revisions(config.project_siblings(root))
        except (OSError, ValueError, AttributeError): declared = {}
        wanted.update({name: declared[name] for name in wanted if name in declared})
    pins, waiting = {}, list(wanted)

    def discover(checkout):
        try: further = config.further_siblings(checkout)
        except ValueError as error: raise Unpinned(f"{checkout / config.FILE}: {error}") from error
        for more, entry in further.items():
            if more not in wanted: waiting.append(more)
            if not wanted.get(more): wanted[more] = entry

    while waiting:
        name = waiting.pop(0)
        declaration = wanted[name]
        revision = declaration["revision"] if isinstance(declaration, dict) else None
        own, commit, where = (choices or {}).get(name) or (clone(root, name), revision, None)
        if revision and where is None and own.is_dir() and not (own / ".git").exists():
            raise Unpinned(f"{name} declared at {revision}: " + offload_host.bare_folder_advice(own))
        if revision and where is None and not (own / ".git").exists():
            raise Unpinned(f"{name} declared at {revision}: this Mac has no Git checkout at {own}; clone it there")
        if not own.is_dir() and declaration:
            # Found by a variable, by code that does without it where the Mac has none.
            if say: say(f"no {name}: this Mac has no {own}")
            continue
        if not own.is_dir():
            raise Unpinned(f"this Mac has no {own}, which the project's plugin loads from: clone it there")
        earlier = (reuse or {}).get(name)
        source = "its origin/main"
        if commit is None and earlier and "revision" not in earlier:
            commit, source = earlier["commit"], "as the round pinned it"
        if commit is None and (own / ".git").exists():
            unfetched = None
            if callable(fetch): fetch(own)
            elif fetch: unfetched = fetch_main(own)
            if unfetched: source = f"the origin/main this Mac already held, as fetching it failed ({unfetched})"
            try: commit = main_commit(own)
            except Unpinned:
                if say: say(f"{name} as {own} stands: it names no origin/main to pin it at"
                            + (f", and fetching one failed: {unfetched}" if unfetched else ""))
        if commit is None:
            discover(own)
            continue
        exact = revision if where is None else None
        try: checkout = offload_host.pinned_checkout(own, name, commit, fetch=exact is not None)
        except offload_host.PinFetchUnavailable as error:
            raise FetchUnavailable(f"{name} could not be pinned at {commit}: {error}") from error
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            raise Unpinned(f"{name} could not be pinned at {commit}: {error}") from error
        discover(checkout)
        pins[name] = {"commit": commit, "root": str(checkout)}
        if where: pins[name]["chosen"] = where
        if exact: pins[name]["revision"] = exact
        # Only a hand-picked or floating commit is known to be local from the tracking refs.
        # A declared commit can be fetched by ID on the receiving Mac.
        if not exact and not pushed(own, commit): pins[name]["local"] = True
        if say:
            if where: source = f"chosen with --sibling {name}={where}"
            elif exact: source = "declared revision"
            say(f"{name} at {commit[:12]}, {source}, from {checkout}")
    for name, pin in pins.items():
        entry = wanted[name]
        if isinstance(entry, dict) and not pin.get("chosen") and pin["commit"] != entry["revision"]:
            raise Unpinned(f"{name} was selected at {pin['commit']} before another sibling declared {entry['revision']}; "
                           f"declare its revision directly in the project")
        variable = config.sibling_variable(entry)
        if variable: pin["variable"] = variable
    return pins


def exported(pins):
    """What a command under pins sets in its environment, for itself and all it starts: each folder's variable, the
    one its code finds the folder by, as the root the run pinned. So the toolkit, loaded from its pinned checkout,
    loads apple-engineering and AXVerify from theirs, and so does every eng command of the lane."""
    return {pin["variable"]: pin["root"] for pin in (pins or {}).values()
            if isinstance(pin.get("variable"), str) and not pin.get("error")}


def place_links(checkout, links, pins, root=None, say=None):
    """Before a lane, make each folder of links, {NAME: FOLDER} (config.sibling_links), beside checkout a link to
    the run's pinned checkout of NAME, for a build that reads the sibling by a relative path such as "../NAME"
    rather than by its variable (vocaro/queuekeeper#355). Queuekeeper replaces only what is its own to replace:
    nothing there, a link whose target is gone, as one to a pinned checkout `qk disk --prune-pins` removed, or a link
    into this Mac's pinned checkouts (offload_host.pins_root), as an earlier run made, which may name another commit.
    A folder, a file or a link a person made stays as it is, said, except this Mac's own checkout of NAME beside the
    project (clone), which is where a main checkout finds its siblings anyway.

    A link is swapped in whole (os.replace), so that a lane reading it never finds it missing. Every checkout in
    the same folder shares it: the merge queue's worker and the checkout beside it for a bisect's newer half
    (queuekeeper-workers/NAME/), or a session's worktrees side by side, where a run at another commit of NAME
    points it at that commit. Returns {FOLDER: what it links to} for those it made."""
    checkout, made = Path(checkout), {}
    store = offload_host.pins_root()
    owned = [store, store.resolve()] if store.exists() else [store]
    for name, folder in (links or {}).items():
        path = checkout.parent / folder
        pin = (pins or {}).get(name)
        if not pin or pin.get("error") or not Path(pin["root"]).is_dir():
            if say: say(f"{path} not linked: this run has no pinned checkout of {name} to link it to")
            continue
        target = Path(pin["root"])
        if path.is_symlink():
            current = Path(os.readlink(path))
            current = current if current.is_absolute() else path.parent / current
            if path.exists() and path.resolve() == target.resolve(): continue
            ours = any(Path(os.path.normpath(current)).is_relative_to(base) for base in owned)
            if path.exists() and not ours:
                if say: say(f"{path} left as it is: a link to {current} that Queuekeeper did not make, not to {name} "
                            f"at {pin['commit'][:12]}; remove it for Queuekeeper to link {name} there")
                continue
        elif path.exists():
            if root is None or path.resolve() != clone(root, name).resolve():
                if say: say(f"{path} left as it is: it is no link, so it is not {name} at {pin['commit'][:12]}; "
                            f"move it away for Queuekeeper to link {name} there")
            continue
        swap = path.with_name(f".{folder}.queuekeeper-{os.getpid()}")
        try:
            if swap.is_symlink(): swap.unlink()
            swap.symlink_to(target, target_is_directory=True)
            os.replace(swap, path)
        except OSError as error:
            if say: say(f"{path} not linked to {target}: {error}")
            with contextlib.suppress(OSError): swap.unlink()
            continue
        made[folder] = str(target)
        if say: say(f"{path} links {name} at {pin['commit'][:12]}, {target}")
    return made


def encoded(pins):
    return json.dumps(pins, sort_keys=True)


def local(pins):
    """The folders of pins that another Mac cannot take, each a commit no branch of its origin holds."""
    return sorted(name for name, pin in (pins or {}).items() if pin.get("local"))


def dispatched(root, names):
    """What a dispatch asks another Mac to place for the project at root, for each folder of the run's pin set and
    each sibling declaration in names (config.sibling_declarations), that the set lacks: {"name", "commit"}, the
    commit the set holds, and for work that runs under none, such as `qk admit`, the folder's origin/main as this
    Mac's checkout of it names that, which is where another Mac's own checkout of it stood for such work before;
    and "variable", where the folder has one. A folder with no commit to name, as one that is no Git checkout here,
    has none, and another Mac loads its own as it stands."""
    from . import config  # which imports this module
    pins, wanted = held() or {}, []
    names = dict(names) if isinstance(names, dict) else dict.fromkeys(names)
    for name in [*pins, *(name for name in names if name not in pins)]:
        entry = names.get(name)
        try:
            if name in pins: commit = pins[name]["commit"]
            elif isinstance(entry, dict): commit = entry["revision"]
            else: commit = main_commit(clone(root, name))
        except Unpinned: commit = None
        variable = pins[name].get("variable") if name in pins else config.sibling_variable(entry)
        wanted.append({"name": name, **({"commit": commit} if commit else {}), **({"variable": variable} if variable else {})})
    return wanted


def recorded(pins):
    """A pin set as a receipt holds it: each folder's commit, its root, and how it was chosen when by hand."""
    return {name: {key: pin[key] for key in ("commit", "root", "chosen", "local", "variable") if key in pin}
            for name, pin in (pins or {}).items()}
