"""A second reading of quiet, recorded beside the one that decides and never acted on (vocaro/queuekeeper#596).

The monitor starts a quiet interval again after any sample it could not take. This reading pauses it instead: the time
that nobody observed counts for nothing, and the next readable sample is compared with the last one. A lane that reads
the same at both keeps the quiet time it had. Its record says when it would have reached the lane's bound and whether
the lane made progress afterwards, so that real runs can show whether the rule would stop a healthy lane.
"""

# The same three missed cadences after which the monitor calls a sample late, for a cadence of one second.
LATE = 3.0
# The longest stretch without a readable sample that is bridged by comparing its two ends.
LONGEST_GAP = 600.0
# How long the lane must have been seen quiet without a break, after the last gap, to reach the bound, or the bound
# itself where that is shorter.
UNBROKEN = 30.0
# The longest window a supervisor's polling share covers across a gap: over a longer one it would hide work of its own.
SUPERVISOR_WINDOW = 10.0


class Paused:
    """The paused reading of one monitor's lane."""
    def __init__(self, threshold, began, share):
        """share(supervised) is the part of a core that a supervisor of that many commands may use without it counting."""
        self.threshold, self.began, self.share = threshold, began, share
        self.clocks = None
        self.quiet, self.maximum, self.resumed, self.reached = 0.0, 0.0, 0, 0
        self.first_reach, self.progressed_after_reach = None, None
        self.restart()

    def restart(self):
        """Forget what was seen: nothing observed later is compared with it."""
        self.previous, self.missed, self.quiet, self.unbroken, self.inside = None, False, 0.0, 0.0, False

    def progressed(self, wall):
        """The lane was seen to move."""
        if self.first_reach is not None and self.progressed_after_reach is None: self.progressed_after_reach = wall
        self.quiet, self.unbroken, self.inside = 0.0, 0.0, False

    def sample(self, now, wall, state, readings, supervisors, today):
        """Take one of the monitor's samples. state is what it compares (the readings as counted and the output), None
        when the sample could not be read; readings are the CPU readings before supervisors' polling was held back; and
        today is the monitor's own quiet seconds, None where it has none."""
        last, self.clocks = self.clocks, (now, wall)
        if last is not None:
            monotonic, clock = now - last[0], wall - last[1]
            # A host that slept moves the wall clock on without the monotonic one.
            if monotonic < 0 or clock < 0 or abs(clock - monotonic) > LATE: self.restart()
            elif monotonic > LATE: self.missed = True
        if state is None:
            self.missed = True
            return
        previous, missed = self.previous, self.missed
        self.previous, self.missed = (now, state, readings), False
        if previous is None: return
        then, before, raw = previous
        if not missed:
            if state == before:
                self.quiet += now - then
                self.unbroken += now - then
            else: self.progressed(wall)
        elif now - then > LONGEST_GAP:
            self.quiet, self.unbroken, self.inside = 0.0, 0.0, False
        elif state[1] == before[1] and self.unchanged(raw, readings, supervisors, now - then):
            self.resumed += 1
            self.unbroken = 0.0
        else:
            self.progressed(wall)
        self.maximum = max(self.maximum, self.quiet)
        if not self.inside and self.quiet >= self.threshold and self.unbroken >= min(UNBROKEN, self.threshold):
            self.inside = True
            self.reached += 1
            if self.first_reach is None:
                self.first_reach = {"at": wall, "afterSeconds": wall - self.began, "todayQuietSeconds": today}

    def unchanged(self, before, after, supervisors, gap):
        """Whether the two ends of a gap show the same processes, none of which did more than the polling its own."""
        if before.keys() != after.keys(): return False
        for pid, (start, seconds) in after.items():
            then_start, then_seconds = before[pid]
            if start != then_start: return False
            if pid in supervisors:
                if seconds - then_seconds > self.share(supervisors[pid]) * min(max(gap, 1.0), SUPERVISOR_WINDOW):
                    return False
            elif seconds != then_seconds: return False
        return True

    def record(self):
        first = self.first_reach or {}
        return {"rules": 1, "quietSeconds": self.quiet, "maximumQuietSeconds": self.maximum,
                "resumedGaps": self.resumed, "reached": self.reached, "firstReachedAt": first.get("at"),
                "firstReachedAfterSeconds": first.get("afterSeconds"),
                "todayQuietSecondsAtFirstReach": first.get("todayQuietSeconds"),
                "progressedAfterReachAt": self.progressed_after_reach}
