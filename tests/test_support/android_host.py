"""Android fixture: registers Android on its declared desktop and mobile dependencies."""
from test_support import desktop_host
import host_isolation
import queuekeeper_android as android
import queuekeeper_mobile as mobile
from queuekeeper_android import android_platform

# What importing this registers, with the fixtures it builds on.
REGISTERS = (*desktop_host.REGISTERS, "queuekeeper_mobile", "queuekeeper_android")
mobile.register()
android.register()

for name in ("android", "android_platform"):
    setattr(host_isolation, name, globals()[name])
