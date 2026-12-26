"""The toolkit's own environment providers: which one serves a lane kind, where its code is and how it is started.

Isolated work and operator commands need them before a project's plugins load, so they are found here and are never
registered through plugins.py. Everything that names a provider's file or module is in this module. It takes no
project, path or setting: what it finds depends only on where the running Queuekeeper is. A checkout uses the folder
its workspace manifest names, and an installed Queuekeeper only a package installed beside the core, so a package
that a project, the current directory or PYTHONPATH puts on the import path is refused rather than run.

Importing this module loads no provider: the mapping is data, which placement, doctor, views, receipts and recovery
read too.
"""
import json
from pathlib import Path
import sys

from . import checkout

# The provider that serves each lane isolation kind (isolation.KINDS). offload_host.py stands alone and holds its own.
BY_KIND = {"clean-user": "users", "clean-vm": "tart"}

PACKAGE = "queuekeeper_mac_desktop"
# Each provider's lifecycle adapter, a module of PACKAGE with available().
ADAPTERS = {"users": "clean_users", "tart": "tart_attempt"}
TART_SETUP_PROGRAM = "tart_host.py"
READINESS_PROGRAM = "readiness.py"
VM_SETUP = "farm_vm"
TART_BASELINE = PACKAGE + ".tart_baseline"
KEYCHAIN_CHECK = (f"from {PACKAGE}.keychain import restart_check; import json; "
                  "print(json.dumps(restart_check()))")

# Where the running Queuekeeper is: its checkout, and the folder that holds its own package.
TOOLKIT = checkout.ROOT
CORE = Path(__file__).resolve().parents[1]


def installation():
    """The folder of the toolkit's own provider package. Raises ModuleNotFoundError when this Queuekeeper has none,
    including when the only one that can be imported is not its own."""
    root = checkout.package_root(PACKAGE, TOOLKIT)
    manifest = checkout.components(TOOLKIT)
    if manifest:
        own = PACKAGE in manifest and root == (TOOLKIT / manifest[PACKAGE]["source"]).resolve()
    else:
        own = root == CORE
    if not own or not (root / PACKAGE).is_dir():
        raise ModuleNotFoundError(f"Queuekeeper has no {PACKAGE} of its own; the one at {root} is not used"
                                  + ("" if manifest else "; install both into one environment"), name=PACKAGE)
    return root / PACKAGE


def adapter(provider):
    """provider's lifecycle adapter, or None: an unknown provider, none installed, or one that declines this Mac.

    Only a checkout runs lifecycle adapters. An installed Queuekeeper has no workspace manifest and offers none."""
    name = ADAPTERS.get(provider) if isinstance(provider, str) else None
    if name is None or PACKAGE not in checkout.components(TOOLKIT): return None
    try: path = installation() / f"{name}.py"
    except ModuleNotFoundError: return None
    if not path.is_file(): return None
    module = _load(name, path, standalone=provider == "users")
    return None if module is None else module.available()


def _load(name, path, *, standalone):
    """The module in path: executed from the file when standalone, else imported as a member of the package, and then
    only when the import path gives that same file. None when it would give another."""
    import importlib.util
    if standalone:
        spec = importlib.util.spec_from_file_location("_qk_" + name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def same(found, expected):
        return bool(found and found.origin) and Path(found.origin).resolve() == expected.resolve()
    # The package first, so that no other one runs while the module is looked for.
    if not same(importlib.util.find_spec(PACKAGE), path.parent / "__init__.py"): return None
    full = f"{PACKAGE}.{name}"
    if not same(importlib.util.find_spec(full), path): return None
    module = importlib.import_module(full)
    return module if Path(module.__file__).resolve() == path.resolve() else None


def tart_setup_program():
    """The standalone Tart setup program, which also runs over SSH, or None when the provider package lacks it.
    Raises ModuleNotFoundError when there is no provider package."""
    path = installation() / TART_SETUP_PROGRAM
    return path if path.is_file() else None


def vm_setup():
    """The module that adds and runs `qk farm vm setup` and `license`, executed from the toolkit's own file, or None
    when this Queuekeeper has none: the two commands are then not there."""
    try: path = installation() / f"{VM_SETUP}.py"
    except ModuleNotFoundError: return None
    return _load(VM_SETUP, path, standalone=True) if path.is_file() else None


def readiness_program():
    """The standalone probe that alone judges a Mac's foreground observations, which also runs over SSH, or None when
    this Queuekeeper has no provider package to hold it."""
    try: path = installation() / READINESS_PROGRAM
    except ModuleNotFoundError: return None
    return path if path.is_file() else None


def child_path():
    """PYTHONPATH for a separate process that runs a provider module: the toolkit's own folders alone. Start it with a
    working folder of "/", since Python puts that folder first for -m and -c. Raises ModuleNotFoundError."""
    installation()
    return checkout.python_path(PACKAGE, root=TOOLKIT)


def tart_baseline_command(request):
    """The words that hand request to the Tart guest setup program, run with child_path()."""
    return [sys.executable, "-m", TART_BASELINE, json.dumps(request)]


def keychain_check_command():
    """The words that report the login keychain's state before a Mac returns to work, run with child_path()."""
    return [sys.executable, "-c", KEYCHAIN_CHECK]
