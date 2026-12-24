"""A time zone for a test: TZ and time.tzset in this process, which ps and every child inherit."""
import contextlib
import os
import time

USES = ()
WEST, EAST = "Pacific/Honolulu", "America/New_York"
# Both ways round: the zone a record is written in, then the one it is read in.
CHANGES = [("America/Los_Angeles", WEST), (WEST, "America/Los_Angeles"), ("UTC", "Asia/Kathmandu"), (EAST, "UTC")]


@contextlib.contextmanager
def zone(name):
    saved = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try: yield
    finally:
        if saved is None: os.environ.pop("TZ", None)
        else: os.environ["TZ"] = saved
        time.tzset()
