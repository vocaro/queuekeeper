"""Bounded, read-only evidence of possible blockers outside a quiet command's current tree.

Sharing a pipe or group is evidence to report, never authority to signal a process. The ordinary
supervisor alone decides which observed processes it owns and can stop.
"""
import os
import re
import subprocess

from . import processes

LIMIT = 2


def pipe_holders(output):
    """lsof -FpcftDn: each PID's command and pipe endpoints. Darwin gives PIPE addresses in
    device and name fields (the peer follows ->); FIFO inode names are not anonymous pipes.
    Both endpoint addresses identify the same connected pair, regardless of which end is listed.
    """
    found, pid, kind, endpoints = {}, None, None, set()

    def finish():
        if pid is not None and kind == "PIPE": found[pid][1].update(endpoints)

    for line in output.splitlines():
        tag, value = line[:1], line[1:]
        if tag in ("p", "f"):
            finish()
            kind, endpoints = None, set()
        if tag == "p":
            try: pid = int(value)
            except ValueError: pid = None
            if pid is not None: found[pid] = ["unknown", set()]
        elif tag == "c" and pid is not None: found[pid][0] = value
        elif tag == "t": kind = value
        elif tag in ("D", "n"):
            endpoints.update(address.lower() for address in re.findall(r"0x[0-9a-fA-F]+", value)
                             if int(address, 16))
    finish()
    return found


def waiting_on(identities, root):
    """Name identity-checked processes outside the current parent tree but in its group or pipes.
    A missing/slow lsof loses only pipe evidence; a changed root identity loses all evidence.
    """
    try:
        before = processes.snapshot()
        if root not in identities or root not in before or \
                " ".join(before[root][2].split()) != " ".join(identities[root].split()):
            return "unknown (command identity unavailable)"
        tree = {root, *processes.descendants(before, {root})}
        pipes, unavailable = {}, None
        try:
            listed = subprocess.run(["lsof", "-nPw", "-a", "-u", str(os.getuid()), "-FpcftDn"],
                                    capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=LIMIT)
            if listed.returncode == 0: pipes = pipe_holders(listed.stdout)
            else: unavailable = "pipe listing unavailable"
        except (OSError, subprocess.TimeoutExpired): unavailable = "pipe listing unavailable"
        endpoints = set().union(*(pipes.get(pid, (None, set()))[1] for pid in tree))
        groups = {before[pid][1] for pid, start in identities.items() if pid in before
                  and " ".join(before[pid][2].split()) == " ".join(start.split())}
        after = processes.snapshot()
        if after.get(root) != before[root]: return "unknown (command identity changed)"
        found = []
        for pid, row in sorted(before.items()):
            if pid in tree or after.get(pid) != row: continue
            command, held = pipes.get(pid, ("unknown", set()))
            relationships = []
            if row[1] in groups: relationships.append(f"in lane process group {row[1]}")
            if endpoints & held: relationships.append("holding a lane pipe")
            if relationships:
                found.append(f"PID {pid} ({command}, parent {row[0]}, start {' '.join(row[2].split())}), "
                             + " and ".join(relationships))
        detail = "possible blockers outside the current tree: " + "; ".join(found) if found else \
                 "unknown (no outside process found in the lane's groups or pipes)"
        return detail + (f"; {unavailable}" if unavailable else "")
    except (OSError, subprocess.TimeoutExpired):
        return "unknown (process listing unavailable)"
