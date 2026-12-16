"""This account's own processes as the kernel gives them, through libproc and sysctl, without starting a command.

Reads for a poller that must stay cheap on a busy host: each is a few system calls, where a `ps` is a
process to start and every process's arguments to read.
"""
import ctypes
import os

# <sys/proc_info.h>'s PROC_UID_ONLY and PROC_PPID_ONLY, and PROC_PIDPATHINFO_MAXSIZE.
UID_ONLY, PPID_ONLY, PATH_BYTES = 4, 6, 4096
# <sys/sysctl.h>'s CTL_KERN, KERN_ARGMAX and KERN_PROCARGS2.
CTL_KERN, KERN_ARGMAX, KERN_PROCARGS2 = 1, 8, 49
# setpriority(2)'s PRIO_DARWIN_ROLE, which no public header names: `who` is a pid and the value a task role.
PRIO_DARWIN_ROLE = 6


class Processes:
    """Every read gives nothing for a process that has gone or is not this account's; none raises for one."""

    def __init__(self):
        self.proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.path_buffer = ctypes.create_string_buffer(PATH_BYTES)
        most, size = ctypes.c_int(), ctypes.c_size_t(4)
        names = (ctypes.c_int * 2)(CTL_KERN, KERN_ARGMAX)
        if self.libc.sysctl(names, 2, ctypes.byref(most), ctypes.byref(size), None, 0) != 0:
            most.value = 1 << 20
        self.arguments_buffer = ctypes.create_string_buffer(most.value)

    def _pids(self, kind, value):
        # A list that fills the buffer may have been cut, so it is read again with twice the room.
        room = 1024
        while True:
            found = (ctypes.c_int * room)()
            filled = self.proc.proc_listpids(kind, ctypes.c_uint32(value), found, ctypes.sizeof(found))
            if filled < ctypes.sizeof(found):
                return [pid for pid in found[:max(filled, 0) // ctypes.sizeof(ctypes.c_int)] if pid > 0]
            room *= 2

    def own(self):
        return self._pids(UID_ONLY, os.getuid())

    def children(self, pid):
        return self._pids(PPID_ONLY, pid)

    def path(self, pid):
        length = self.proc.proc_pidpath(pid, self.path_buffer, PATH_BYTES)
        return os.fsdecode(self.path_buffer.raw[:length]) if length > 0 else ""

    def arguments(self, pid):
        """The bytes of its executable's path, arguments and environment, as KERN_PROCARGS2 gives them."""
        size = ctypes.c_size_t(len(self.arguments_buffer))
        names = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
        if self.libc.sysctl(names, 3, self.arguments_buffer, ctypes.byref(size), None, 0) != 0: return b""
        return ctypes.string_at(self.arguments_buffer, size.value)

    def role(self, pid):
        """Its Darwin task role, or None where it cannot be read."""
        ctypes.set_errno(0)
        role = self.libc.getpriority(PRIO_DARWIN_ROLE, pid)
        return None if role == -1 and ctypes.get_errno() else role

    def set_role(self, pid, role):
        """None once the kernel took the role, else its error."""
        ctypes.set_errno(0)
        if self.libc.setpriority(PRIO_DARWIN_ROLE, pid, role) == 0: return None
        return os.strerror(ctypes.get_errno())
