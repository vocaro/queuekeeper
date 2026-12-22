"""Apple fixture: registers Apple on its declared desktop and mobile dependencies."""
from test_support import desktop_host
import host_isolation
from host_isolation import os
import queuekeeper_apple as apple
import queuekeeper_mobile as mobile
from queuekeeper_apple import app_registrations, device_notifications
from queuekeeper_mobile import device_pass, devices

# What importing this registers, with the fixtures it builds on. host_isolation.GUARDS has replaced what reaches a
# device before this registers anything.
REGISTERS = (*desktop_host.REGISTERS, "queuekeeper_mobile", "queuekeeper_apple")
mobile.register()
apple.register()

# Nor does any run a test makes, in this process or a child, relay a device's log: its watch starts no relay and
# says so. A test of the watch sets its own relay.
os.environ[device_notifications.WATCH] = "off"


for name in ("apple", "app_registrations", "device_notifications", "device_pass", "devices"):
    setattr(host_isolation, name, globals()[name])
