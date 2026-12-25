"""The user-level Claude pane installation, with a receipt for only the changes we own.

This is separate from project setup/removal: removing one project's hooks must not uninstall a
pane other projects use. Claude's CLI owns its settings; we never edit its plugin registries.
"""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess

from . import checkout, copies, git_state, packaged

PLUGIN = "queuekeeper@queuekeeper"
MARKET = "queuekeeper"
RELATIVE = Path("plugins/visibility-dashboard/claude-pane")
LIMIT = 30


def source(*, prepare=False):
    """The moving link to the newest copy, or a release checkout, never an in-progress linked worktree."""
    if chosen := copies.chosen():
        return copies.link_of(chosen) / RELATIVE
    root = git_state.main_checkout(checkout.ROOT) or checkout.ROOT
    if copies.follows(root) or packaged.is_store(root):
        if prepare and copies.newest(root) is None:
            raise ValueError("no usable pinned copy; run the installed qk once, then try again")
        return copies.link(root) / RELATIVE
    return root / RELATIVE


def directory():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def command(*words):
    done = subprocess.run(["claude", "plugin", *words], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=LIMIT, cwd=directory() if directory().is_dir() else Path.home())
    if done.returncode:
        raise ValueError(f"claude plugin {' '.join(words)}: {(done.stderr or done.stdout).strip() or f'exit {done.returncode}'}")
    return done.stdout


def inventory():
    installed = json.loads(command("list", "--json"))
    markets = json.loads(command("marketplace", "list", "--json"))
    if (not isinstance(installed, list) or not isinstance(markets, list)
            or any(not isinstance(one, dict) for one in [*installed, *markets])):
        raise ValueError("Claude's plugin inventory is not a JSON list")
    plugin = next((one for one in installed if one.get("id") == PLUGIN and one.get("scope") == "user"), None)
    market = next((one for one in markets if one.get("name") == MARKET), None)
    return plugin, market, installed


def market_path(market):
    return market.get("path") if market and market.get("source") == "directory" else None


def same(left, right):
    # Keep the current link's spelling: resolving it would pin the marketplace to yesterday's copy.
    return bool(left and right and os.path.abspath(os.path.expanduser(left)) == os.path.abspath(str(right)))


def report():
    if not shutil.which("claude"):
        print("Claude pane: claude is absent; nothing changed")
        return 0
    plugin, market, _ = inventory()
    wanted = source()
    path = (plugin or {}).get("readFromFolder") or market_path(market)
    print(f"Claude pane: {'installed' if plugin else 'not installed'}"
          + (f", {'enabled' if plugin.get('enabled') else 'disabled'}" if plugin else "")
          + f"; reads {path or 'no local marketplace'}")
    ready = plugin and plugin.get("enabled") and same(market_path(market), wanted) and same(path, wanted)
    if not ready:
        print(f"run `qk agents pane setup` to install the pane from {wanted}")
    return 0 if ready else 1


def save(path, receipt):
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(receipt, indent=2) + "\n")
    os.replace(staged, path)


def change(path, receipt, operation, words, *, before=None, removing=False):
    """Own only a confirmed CLI mutation; keep ambiguous failures for review instead of guessing."""
    receipt["pending"] = {"operation": operation, "before": before, "removing": removing}
    save(path, receipt)
    command(*words)
    receipt.setdefault("completed", {})[operation] = not removing
    receipt.pop("pending")
    save(path, receipt)


def retry(receipt, plugin, market):
    pending = receipt.get("pending")
    if not pending: return
    operation = pending["operation"]
    unchanged = (market_path(market) == pending["before"] if operation == "marketplace"
                 else plugin is None if operation == "install"
                 else plugin is not None and not plugin.get("enabled"))
    if pending.get("removing") or not unchanged:
        raise ValueError("a previous pane command has unconfirmed ownership; nothing changed; review "
                         "queuekeeper-pane.json and Claude's inventory before retrying")
    # The intended setup step is still absent, so retry it without claiming an independent addition.
    receipt.pop("pending")


def setup(path):
    wanted = source(prepare=True)
    if not (wanted / ".claude-plugin/marketplace.json").is_file():
        raise ValueError(f"the Claude pane is absent from {wanted}")
    plugin, market, _ = inventory()
    if plugin and not market:
        raise ValueError("the installed plugin has no readable marketplace; left unchanged")
    if market and not market_path(market):
        raise ValueError("the queuekeeper marketplace is not a local directory; left unchanged")
    if path.exists():
        receipt = json.loads(path.read_text())
        retry(receipt, plugin, market)
        if market and not (same(market_path(market), receipt["source"])
                           or same(market_path(market), receipt["marketBefore"])):
            raise ValueError("the marketplace changed since pane setup; left unchanged; review pane removal first")
    else:
        receipt = {"schemaVersion": 1, "source": str(wanted), "marketBefore": market_path(market),
                   "completed": {}}
    # Record intent before any CLI mutation, so a partial install can be undone.
    receipt["source"] = str(wanted)
    save(path, receipt)
    if not same(market_path(market), wanted):
        change(path, receipt, "marketplace", ("marketplace", "add", str(wanted), "--scope", "user"),
               before=market_path(market))
    if not plugin:
        change(path, receipt, "install", ("install", PLUGIN, "--scope", "user"))
    elif not plugin.get("enabled"):
        change(path, receipt, "enable", ("enable", PLUGIN, "--scope", "user"))
    print(f"Claude pane: installed from {wanted}; new Claude sessions can open /queue")
    return report()


def remove(path):
    if not path.exists():
        print("Claude pane: no setup receipt; nothing removed")
        return 0
    receipt = json.loads(path.read_text())
    if receipt.get("pending"):
        raise ValueError("a previous pane command has unconfirmed ownership; nothing removed; review "
                         "queuekeeper-pane.json and Claude's inventory")
    owned = receipt["completed"]
    plugin, market, installed = inventory()
    if market and not (same(market_path(market), receipt["source"])
                       or same(market_path(market), receipt["marketBefore"])):
        raise ValueError("the marketplace changed since pane setup; left unchanged")
    if plugin and plugin.get("readFromFolder") and not (same(plugin["readFromFolder"], receipt["source"])
            or same(plugin["readFromFolder"], receipt["marketBefore"])):
        raise ValueError("the plugin's source changed since pane setup; left unchanged")
    # Removing a marketplace removes all its plugins. Never remove someone else's later additions.
    if owned.get("marketplace") and not receipt["marketBefore"] and any(one.get("id", "").endswith("@" + MARKET)
                                          and (one.get("id") != PLUGIN or one.get("scope") != "user")
                                          for one in installed):
        raise ValueError("other plugins now use the marketplace; left unchanged")
    if plugin and owned.get("install"):
        change(path, receipt, "install", ("uninstall", PLUGIN, "--scope", "user", "--keep-data"), removing=True)
    elif plugin and owned.get("enable") and plugin.get("enabled"):
        change(path, receipt, "enable", ("disable", PLUGIN, "--scope", "user"), removing=True)
    if market and owned.get("marketplace"):
        if receipt["marketBefore"]:
            if not same(market_path(market), receipt["marketBefore"]):
                change(path, receipt, "marketplace", ("marketplace", "add", receipt["marketBefore"],
                       "--scope", "user"), removing=True)
        else:
            change(path, receipt, "marketplace", ("marketplace", "remove", MARKET, "--scope", "user"), removing=True)
    path.unlink()
    print("Claude pane: undid only the changes recorded by pane setup")
    return 0


def main(action):
    if not shutil.which("claude"):
        print("Claude pane: claude is absent; nothing changed")
        return 0
    try:
        if action == "check": return report()
        folder = directory()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "queuekeeper-pane.json"
        with (folder / "queuekeeper-pane.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return {"setup": setup, "remove": remove}[action](path)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Claude pane: {error}")
        return 1
