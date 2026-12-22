"""Mac desktop fixture: registers the Mac desktop plugin, without Apple or Unity."""
import host_isolation
from host_isolation import ROOT, os
from queuekeeper.checkout import activate
activate()
import queuekeeper_mac_desktop as mac_desktop
from queuekeeper_mac_desktop import crash_alerts, keychain, notification_center, opened_apps

# What importing this registers. host_isolation.GUARDS has replaced what reaches the screen or quits an app before
# this registers anything.
REGISTERS = ("queuekeeper_mac_desktop",)
mac_desktop.register()

os.environ["QUEUEKEEPER_CRASH_DIALOG_RECORD"] = str(ROOT / "crash-dialog.json")
# A child process a test starts reads no running app either (vocaro/queuekeeper#104).
os.environ[opened_apps.SWITCH] = "off"

for name in ("mac_desktop", "crash_alerts", "keychain", "notification_center", "opened_apps"):
    setattr(host_isolation, name, globals()[name])
