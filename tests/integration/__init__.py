"""integration suite, without implicit platform plugins: a module that needs one imports its fixture from
test_support (developer guide, "Test fixtures and plugins")."""
import host_isolation  # noqa: F401 -- protect host services before test imports
from queuekeeper.checkout import activate
activate()
