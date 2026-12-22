"""The explicit platform composition used by cross-component integration tests."""
from test_support import apple_host, desktop_host  # noqa: F401

# What importing this registers, with the fixtures it builds on.
REGISTERS = apple_host.REGISTERS
