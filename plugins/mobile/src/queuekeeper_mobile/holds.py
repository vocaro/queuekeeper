"""What the simulator pool and the emulator pool share about how long a taken member is held: the expected release
of a reservation, a take's extension of it, and the log of each take, extension and release (offload_host.HOLD_LOG).

A pool class mixes Holds in, and has these attributes: name, owner, record (the device record), hold (how long a
reservation is expected to last), clock (a callable giving the time) and hold_log (the log's directory, or None for
the reap log's)."""
from datetime import datetime, timedelta, timezone

from queuekeeper import offload_host

# How long a take's reservation is expected to last, and what `extend` moves it to unless told otherwise.
TAKE_HOLD = timedelta(hours=1)


class Holds:
    hold_log = None

    def _release_by(self, hold=None):
        """The expected release of a reservation made now, hold from now (by default this pool's own)."""
        return (datetime.now(timezone.utc) + (self.hold if hold is None else hold)).isoformat()

    def log_hold(self, event, key, entry, *, after, ended=None, **more):
        """Log one event of a member's take hold, entry its record entry before the event (offload_host.hold_line);
        a log that cannot be written is warned about and changes nothing else."""
        return offload_host.log_hold({**offload_host.hold_line(event, key, entry, self.clock(), after=after,
                                                               ended=ended, **more), "pool": self.name},
                                     self.hold_log)

    def extend_hold(self, key, revision, hold=TAKE_HOLD, **more):
        """Move the expected release of this owner's reservation of key, at revision, to hold from now, and log
        it; the new expected release. The caller has checked that the reservation is this owner's and live."""
        until = self._release_by(hold)
        before = self.record.entry(key) or {}
        self.record.update(key, owner=self.owner, revision=revision, expectedReleaseBy=until)
        self.log_hold("extend", key, before, after=until, **more)
        return until
