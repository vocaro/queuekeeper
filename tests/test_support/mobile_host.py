"""Mobile fixture: registers the mobile plugin on its declared desktop dependency, with a platform of the tests'
own."""
from test_support import desktop_host
import queuekeeper_mobile as mobile

# What importing this registers, with the fixtures it builds on.
REGISTERS = (*desktop_host.REGISTERS, "queuekeeper_mobile")
mobile.register()
