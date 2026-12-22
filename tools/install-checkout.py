#!/usr/bin/env python3
"""Set this checkout up for the Python that runs this script. Put the `qk` command on the PATH and make the
core and plugins importable by project scripts that use this Python's user site. Installing also gives this
Mac its CPU limit.

    python3 tools/install-checkout.py              install both, and set this Mac's CPU limit if it has none
    python3 tools/install-checkout.py --check      exit 0 when both name this checkout, 1 otherwise
    python3 tools/install-checkout.py --remove     remove both; the CPU limit stays
    python3 tools/install-checkout.py --bin DIR    put the command in DIR instead; with --check and --remove too
    python3 tools/install-checkout.py --imports-only
        install just this Python's import paths, or check or remove just those with --check or --remove

The command is a short script, `qk`, that runs this checkout with the interpreter that ran this script, whatever
`python3` a shell finds first. While the checkout is on main, it runs the newest landed commit from a copy
(queuekeeper.copies), so that no running command keeps the checkout from moving. It goes in the first folder of BIN
that is on the PATH and can be written, or in ~/.local/bin when none is, which the script then says to add to the
PATH. A `qk` that this script did not write is left alone and reported.

On main, the interpreter's user-site registration chooses a landed copy on the first Queuekeeper import
and holds it for the interpreter's lifetime. A release or development worktree registers its own source folders.
If a project uses another Python, run this script with that Python and --imports-only to leave the command
and CPU limit alone. Explicit import paths take precedence.

The CPU limit is `busyLimit` in this Mac's admission limits file.
The script takes the Mac it runs on to be its owner's workstation and writes 70 there, below the default of 90 that
a Mac added to the farm with `qk farm add` keeps, so that this Mac is loaded less than the Macs that only take work.
A file that sets `busyLimit` already is left as it is, and so is one admission cannot read, which the script
reports. Run on a Mac that only takes work, the script writes 70 there too: set `busyLimit` in that Mac's file to
what it should be, before or after."""
import os
from pathlib import Path
import shlex
import site
import sys

if sys.version_info < (3, 14):
    print(f"queuekeeper: needs Python 3.14 or newer, and {sys.executable} is {sys.version.split()[0]}", file=sys.stderr)
    raise SystemExit(2)

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "src/python"))
from queuekeeper import copies, git_state, resources
from queuekeeper.checkout import source_paths

# Run from a copy of a landed commit (copies), as to update a command whose checkout cannot move yet, the script
# installs the checkout the copy is of.
CHECKOUT = (git_state.main_checkout(HERE) if copies.is_copy(HERE) else None) or HERE
COMMAND = "qk"
# Where the command may go, in order of preference: each is a folder shells commonly have on the PATH.
BIN = ("~/.local/bin", "~/bin", "/opt/homebrew/bin", "/usr/local/bin")
# The line that marks a command as this script's, which alone it replaces or removes.
MARK = "# Queuekeeper's command, written by tools/install-checkout.py"
IMPORT_HELPER = "_queuekeeper_checkout_imports.py"


def update_advice(checkout=CHECKOUT):
    """How this checkout is updated: to the next release when it is at a release tag, as the install steps leave it,
    or along main otherwise (vocaro/queuekeeper#351)."""
    tag = git_state.release(checkout)
    if tag:
        return (f"It is the release {tag}, which each project's merge queue runs too; to update, run `git fetch --tags` "
                "in it and check out the newer release's tag.")
    return ("It is no release, so each project's merge queue follows Queuekeeper's unreleased origin/main; "
            "`git pull --ff-only` in it updates it, and checking out the latest release's tag keeps it on releases.")


def on_path():
    return [Path(folder).expanduser() for folder in os.environ.get("PATH", "").split(os.pathsep) if folder]


def command_folder(given=None):
    """(the folder the command goes in, whether a shell finds it there): the one given, or the first of BIN that is
    on the PATH and can be written, or ~/.local/bin, which may have to be added to the PATH."""
    found = on_path()
    if given: return Path(given).expanduser().resolve(), Path(given).expanduser().resolve() in [f.resolve() for f in found]
    for folder in (Path(name).expanduser() for name in BIN):
        if folder in found and folder.is_dir() and os.access(folder, os.W_OK): return folder, True
    return Path(BIN[0]).expanduser(), Path(BIN[0]).expanduser() in found


def wanted():
    """The command: while the checkout is on main, it starts in the newest copy of a landed commit, which hands over to
    a newer one (copies), so that no command keeps the checkout from moving; otherwise it runs the checkout. The copy
    is entered by its own path, not the link's, so that what runs from it is seen to."""
    checkout, link = shlex.quote(str(CHECKOUT)), shlex.quote(str(copies.link(CHECKOUT)))
    return (f"#!/bin/sh\n{MARK}: it runs this checkout\n# with the Python that installed it.\n"
            f"home={checkout}\n"
            "head=\n"
            "[ -f \"$home/.git/HEAD\" ] && read -r head < \"$home/.git/HEAD\"\n"
            "if [ \"$head\" = \"ref: refs/heads/main\" ]; then\n"
            f"  copy=$(cd -P {link} 2>/dev/null && pwd -P)\n"
            "  [ -n \"$copy\" ] && [ -f \"$copy/bin/qk\" ] && home=$copy\n"
            "  export QUEUEKEEPER_INSTALLED=1\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$home/bin/{COMMAND}\" \"$@\"\n")


def ours(path):
    """Whether path is a command this script wrote, for this checkout or another."""
    try: return not path.is_symlink() and MARK in path.read_text(errors="replace")
    except OSError: return False


def limit_set():
    """Give this Mac its CPU limit (resources.setup_limits) and say what was done, in words for someone who has not
    used Queuekeeper: (what to say, None), or (what to say, the error) when its limits file could not be read or
    written, which leaves the file as it is."""
    path = resources.limits_path()
    default = resources.LIMIT_KEYS["busyLimit"][2](1, 1)[0]
    try:
        wrote, limit = resources.setup_limits(path)
    except (ValueError, OSError) as error:
        # A file admission cannot read stops all its work on this Mac; one that cannot be written stops nothing.
        stops = (f" Queuekeeper runs nothing on this Mac until that file is fixed, or removed to use the default of "
                 f"{default:g}%." if isinstance(error, ValueError) else "")
        return f"CPU limit: not set, since {path} cannot be read or written.{stops} Then run this script again.", error
    if not wrote:
        return (f"CPU limit: left at {limit:g}%, which busyLimit in {path} sets already. To change it, edit it "
                f"there."), None
    return (f"CPU limit: Queuekeeper now runs one build or test at a time on this Mac once its CPU is {limit:g}% busy, "
            f"leaving room for your own work. A Mac you add later with `qk farm add` uses {default:g}%. To change it, "
            f"set busyLimit in {path}."), None


def limit_line():
    """This Mac's CPU limit in force and where it comes from, for --check, which it does not decide."""
    try:
        limit, source = resources.limits()["busyLimit"]
    except ValueError as error:
        return str(error)
    return f"{resources.limits_path()}: this Mac's CPU limit is {limit:g}% ({resources.limit_source(source, resources.limits_path())})"


def registration(package):
    """The user-site files that register this checkout, in the order to install them."""
    if not copies.follows(CHECKOUT):
        return {package: "".join(f"{path}\n" for path in source_paths(CHECKOUT))}
    source = (HERE / "tools/checkout-imports.py").read_text()
    source += f"\n\ndef register():\n    install({str(CHECKOUT)!r}, {str(copies.link(CHECKOUT))!r})\n"
    # Python 3.15 and newer use .start entry points in preference to executable .pth lines. Python
    # 3.14 ignores the .start file and uses the same registration through its .pth file.
    return {package.with_name(IMPORT_HELPER): source,
            package: "import _queuekeeper_checkout_imports; _queuekeeper_checkout_imports.register()\n",
            package.with_suffix(".start"): "_queuekeeper_checkout_imports:register\n"}


def write_registration(path, text):
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(text)
    os.replace(staged, path)


def check_imports(package):
    """Check the paths registered for this Python. The installer itself puts its core on sys.path."""
    imported = package.read_text(errors="replace").strip() if package.is_file() else None
    print(f"Python {sys.version.split()[0]} ({sys.executable})")
    print(f"{package}: {imported or 'missing'}")
    if not site.ENABLE_USER_SITE:
        print("The user site is disabled. Use a Python with the user site enabled.")
        return False
    expected = registration(package)
    correct = all(path.is_file() and path.read_text(errors="replace") == content for path, content in expected.items())
    if copies.follows(CHECKOUT):
        for path, content in expected.items():
            if path == package: continue
            valid = path.is_file() and path.read_text(errors="replace") == content
            print(f"{path}: {'current' if valid else 'missing or out of date'}")
        correct = correct and copies.linked(CHECKOUT) is not None
    else:
        correct = correct and not package.with_suffix(".start").exists() and not package.with_name(IMPORT_HELPER).exists()
    if not correct:
        repair = shlex.join([sys.executable, str(Path(__file__).resolve()), "--imports-only"])
        print(f"To set up imports from {CHECKOUT} for this Python, run `{repair}`.")
        return False
    return True


def change_imports(package, remove):
    """A Python with its user site disabled can name another interpreter's active site. Leave it alone."""
    if not site.ENABLE_USER_SITE:
        return (f"Python package: the user site is disabled for {sys.executable}. Left {package} alone. "
                "Use a Python with the user site enabled."), False
    managed = (package, package.with_name(IMPORT_HELPER), package.with_suffix(".start"))
    if remove:
        for path in managed: path.unlink(missing_ok=True)
        return f"removed {package}", True
    if copies.follows(CHECKOUT) and copies.newest(CHECKOUT, lambda words: print(f"queuekeeper: {words}", file=sys.stderr)) is None:
        return (f"Python package: no validated landed copy of {CHECKOUT}. Run this script again after a landed copy "
                "is available."), False
    package.parent.mkdir(parents=True, exist_ok=True)
    expected = registration(package)
    for path, content in expected.items(): write_registration(path, content)
    for path in set(managed) - expected.keys(): path.unlink(missing_ok=True)
    if copies.follows(CHECKOUT):
        return (f"Python package: {sys.executable} selects a validated landed copy on the first Queuekeeper import. "
                f"{package} registers the selector."), True
    return (f"Python package: {sys.executable} now imports the queuekeeper package from this checkout "
            f"({CHECKOUT}) for projects whose own scripts use it. {package} names the folders."), True


def main(arguments):
    imports_only = "--imports-only" in arguments
    if imports_only:
        at = arguments.index("--imports-only")
        arguments = arguments[:at] + arguments[at + 1:]
    folder = None
    if "--bin" in arguments:
        at = arguments.index("--bin")
        if imports_only or at + 1 >= len(arguments): return usage()
        folder, arguments = arguments[at + 1], arguments[:at] + arguments[at + 2:]
    if arguments not in ([], ["--check"], ["--remove"]): return usage()
    package = Path(site.getusersitepackages()) / "queuekeeper.pth"
    if not imports_only:
        folder, found = command_folder(folder)
        command = folder / COMMAND
    if arguments == ["--check"]:
        installed = check_imports(package)
        if imports_only: return 0 if installed else 1
        current = command.read_text(errors="replace") if command.is_file() and not command.is_symlink() else None
        right = current == wanted() and os.access(command, os.X_OK)
        print(f"{command}: {'runs this checkout' if right else 'missing' if current is None else 'runs something else'}"
              + ("" if found else f", and {folder} is not on the PATH"))
        print(limit_line())
        return 0 if installed and right and found else 1
    imports, changed = change_imports(package, remove=arguments == ["--remove"])
    if imports_only:
        print(imports, file=sys.stdout if changed else sys.stderr)
        return 0 if changed else 1
    if not changed and site.ENABLE_USER_SITE:
        print(f"queuekeeper: installing failed: {imports}", file=sys.stderr)
        return 1
    if arguments == ["--remove"]:
        print(imports)
        if ours(command):
            command.unlink()
            print(f"removed {command}")
        elif command.exists() or command.is_symlink():
            print(f"left {command}, which this script did not write")
        return 0
    # Every line about the install is said once it is done, so that its first line says whether it worked.
    limit, limit_error = limit_set()
    if (command.exists() or command.is_symlink()) and not ours(command):
        print(f"queuekeeper: installing failed: {command} is a command this script did not write, so it is left as it "
              f"is, and `{COMMAND}` does not run this checkout.\nRemove it, or name another folder for `{COMMAND}` "
              f"with --bin DIR, then run this script again.\n\nDone all the same:\n- {imports}\n- {limit}"
              + (f"\n\nqueuekeeper: this Mac's CPU limit is not set: {limit_error}" if limit_error else ""),
              file=sys.stderr)
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    # The first copy, so that the command starts in one at once; with none, it runs the checkout and makes it then.
    copies.newest(CHECKOUT, lambda words: print(f"queuekeeper: {words}", file=sys.stderr))
    staged = command.with_name(f".{COMMAND}.{os.getpid()}.tmp")
    staged.write_text(wanted())
    staged.chmod(0o755)
    os.replace(staged, command)
    runs = (f"`{COMMAND}` command: {command} now runs this checkout with {sys.executable}. Keep the checkout where it "
            f"is, since `{COMMAND}` runs from it. {update_advice()}")
    next_step = (f"Next: run `{COMMAND} --help` to see its commands, then set up a project as \"Configure a project\" "
                 f"in {CHECKOUT / 'doc/user_guide.md'} describes.")
    if not found:
        runs += f" {folder} is not on the PATH yet, so a shell does not find `{COMMAND}` by name."
        next_step = (f"Next: add {folder} to the PATH by adding this line to ~/.zshrc, then open a new shell:\n"
                     f"    export PATH=\"{folder}:$PATH\"\nThen " + next_step[len("Next: "):])
    report = f"\nWhat this did:\n- {runs}\n- {imports}\n- {limit}\n\n{next_step}"
    if limit_error:
        print(f"queuekeeper: installed from {CHECKOUT}, but this Mac's CPU limit is not set: {limit_error}\n{report}",
              file=sys.stderr)
        return 1
    print(f"Queuekeeper is installed from {CHECKOUT}.\n{report}")
    return 0


def usage():
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
