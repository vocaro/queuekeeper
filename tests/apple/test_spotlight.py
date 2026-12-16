import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
from queuekeeper_apple.simulators import host_processes, spotlight
import host_isolation  # noqa: F401 -- keeps this process away from the Mac's own state
from host_isolation import stretched

UDID = "0C1F2E3D-4B5A-6978-8796-A5B4C3D2E1F0"
OTHER = "1C1F2E3D-4B5A-6978-8796-A5B4C3D2E1F0"
RUNTIME = "/Library/Developer/CoreSimulator/Volumes/iOS_24B8117/Library/Developer/CoreSimulator/Profiles/Runtimes/" \
    "iOS 27.2.simruntime/Contents/Resources/RuntimeRoot"
PROXY = f"{RUNTIME}/usr/libexec/xpcproxy_sim"
PROGRAM = f"{RUNTIME}/Applications/Spotlight.app/Spotlight"
JOB = b"xpcproxy\0UIKitApplication:com.apple.Spotlight[489e][rb-legacy]\0TMPDIR=/Devices/X/data/tmp\0"


def launcher(udid):
    return "/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Resources/bin/launchd_sim", \
        f"launchd_sim\0/Users/someone/Library/Developer/CoreSimulator/Devices/{udid}/data/var/run/launchd_bootstrap.plist\0".encode()


def spawn_in_role(role, *command):
    """A child started in a Darwin role, as launchd_sim starts a job."""
    libc = ctypes.CDLL(None)
    attributes, pid = ctypes.c_void_p(), ctypes.c_int()
    if libc.posix_spawnattr_init(ctypes.byref(attributes)): raise OSError("posix_spawnattr_init")
    try:
        if libc.posix_spawnattr_set_darwin_role_np(ctypes.byref(attributes), ctypes.c_uint64(role)):
            raise OSError("posix_spawnattr_set_darwin_role_np")
        # As a UIKitApplication job is spawned (<sys/spawn_internal.h>'s POSIX_SPAWN_PROC_TYPE_APP_DEFAULT). A child
        # given no type has its parent's, and where that has none either, as over ssh, the kernel answers ENOTSUP.
        if libc.posix_spawnattr_setprocesstype_np(ctypes.byref(attributes), 0x100):
            raise OSError("posix_spawnattr_setprocesstype_np")
        arguments = (ctypes.c_char_p * (len(command) + 1))(*map(os.fsencode, command), None)
        error = libc.posix_spawn(ctypes.byref(pid), os.fsencode(command[0]), None, ctypes.byref(attributes), arguments,
                                 (ctypes.c_char_p * 1)(None))
        if error: raise OSError(error, os.strerror(error))
    finally: libc.posix_spawnattr_destroy(ctypes.byref(attributes))
    return pid.value


class Fake:
    """A Mac's processes: pid to [parent, path, arguments, role]. refuse is the error every set_role gives."""

    def __init__(self, table, refuse=None):
        self.table, self.refuse, self.set = table, refuse, []

    def own(self): return list(self.table)
    def children(self, pid): return [child for child, entry in self.table.items() if entry[0] == pid]
    def path(self, pid): return self.table[pid][1] if pid in self.table else ""
    def arguments(self, pid): return self.table[pid][2] if pid in self.table else b""
    def role(self, pid): return self.table[pid][3] if pid in self.table else None

    def set_role(self, pid, role):
        if self.refuse: return self.refuse
        self.set.append(pid)
        self.table[pid][3] = role


class LiftTests(unittest.TestCase):
    def watch(self, processes):
        """A Lift whose looks the test takes by hand, on a clock it moves."""
        self.now = 0.0
        lift = spotlight.Lift(UDID, self.fail, processes=processes, clock=lambda: self.now)
        lift.began = 0.0
        return lift

    def looks(self, lift, seconds):
        for _ in range(int(seconds / 0.25)):
            if (outcome := lift._look()) is not None: return lift._said(outcome)
            self.now += 0.25
        return None

    def test_it_lifts_both_stages_of_a_launch_and_ends_once_the_role_is_kept(self):
        processes = Fake({10: [1, *launcher(UDID), 0], 20: [10, PROXY, JOB, 6]})
        lift = self.watch(processes)
        self.assertIsNone(self.looks(lift, 1))
        self.assertEqual(processes.table[20][3], 3)
        # The exec into Spotlight is given the job's role again.
        processes.table[20][1], processes.table[20][3] = PROGRAM, 6
        lift.booted()
        said = self.looks(lift, 30)
        self.assertEqual(said, "was in the background role and was given its normal one, as xpcproxy_sim 0.0 s, "
                               "Spotlight 1.0 s after the boot began; it kept it")
        self.assertEqual((processes.set, processes.table[20][3]), ([20, 20], 3))

    def test_a_launch_in_its_normal_role_is_left_alone_and_the_system_may_background_it_later(self):
        processes = Fake({10: [1, *launcher(UDID), 0], 20: [10, PROGRAM, JOB, 3]})
        self.assertIn("started in its normal role", self.looks(self.watch(processes), 30))
        self.assertEqual(processes.set, [])

    def test_only_the_members_own_spotlight_is_touched(self):
        table = {10: [1, *launcher(UDID), 0],
                 11: [1, *launcher(OTHER), 0],
                 21: [11, PROXY, JOB, 6],  # another member's
                 22: [11, PROGRAM, JOB, 6],
                 23: [1, "/System/Library/CoreServices/Spotlight.app/Contents/MacOS/Spotlight", b"Spotlight\0", 6],
                 24: [10, PROXY, b"xpcproxy\0UIKitApplication:com.apple.SpotlightUI[1]\0", 6],
                 25: [10, PROXY, b"xpcproxy\0UIKitApplication:com.apple.mobilesafari[1]\0", 6],
                 26: [10, f"{RUNTIME}/usr/libexec/searchd", b"searchd\0", 6]}
        processes = Fake(table)
        lift = self.watch(processes)
        lift.booted()
        self.assertEqual(self.looks(lift, 400), "its launch was not seen to finish within 300 s of the boot's end")
        self.assertEqual(processes.set, [])

    def test_a_launcher_is_not_taken_for_its_fork(self):
        # Between a fork of launchd_sim and its exec, the child has the parent's path and arguments.
        processes = Fake({9: [10, *launcher(UDID), 0], 10: [1, *launcher(UDID), 0], 20: [10, PROGRAM, JOB, 6]})
        self.looks(self.watch(processes), 1)
        self.assertEqual(processes.set, [20])

    def test_every_other_end_is_said(self):
        def ended(table, refuse=None, booted=True):
            lift = self.watch(Fake(table, refuse))
            if booted: lift.booted()
            return self.looks(lift, 2000)
        self.assertEqual(ended({}), "no launchd_sim of the member was found")
        self.assertEqual(ended({}, booted=False), "its launch was not seen to finish within 1200 s")
        member = {10: [1, *launcher(UDID), 0]}
        self.assertIn("within 300 s of the boot's end", ended(dict(member)))
        self.assertEqual(ended({**member, 21: [10, "/x/watchOS 27.2.simruntime/y/backboardd", b"", 4]}),
                         "a watchOS simulator starts none")
        refused = ended({**member, 20: [10, PROGRAM, JOB, 6]}, refuse="Operation not permitted")
        self.assertIn("(the last error: Spotlight: Operation not permitted)", refused)

    def test_a_role_that_is_put_back_each_time_is_left_alone(self):
        class Stubborn(Fake):
            def set_role(self, pid, role): self.set.append(pid)
        processes = Stubborn({10: [1, *launcher(UDID), 0], 20: [10, PROGRAM, JOB, 6]})
        self.assertIn("it was put back each time, so it was left after 8", self.looks(self.watch(processes), 30))
        self.assertEqual(len(processes.set), spotlight.MOST_LIFTS)

    def test_a_member_that_goes_ends_the_watch(self):
        processes = Fake({10: [1, *launcher(UDID), 0]})
        lift = self.watch(processes)
        lift.booted()
        self.assertIsNone(self.looks(lift, 2))
        processes.table.clear()
        self.assertEqual(self.looks(lift, 2), "the member was shut down")

    def test_a_failing_watch_or_report_raises_nothing(self):
        class Broken(Fake):
            def own(self): raise ValueError("no table")
        said = []
        lift = spotlight.Lift(UDID, said.append, processes=Broken({})).start()
        self.assertTrue(lift.wait(stretched(10)))
        self.assertEqual(said, ["the watch failed: no table"])
        def unsayable(words): raise OSError("closed")
        self.assertTrue(spotlight.Lift(UDID, unsayable, processes=Broken({})).start().wait(stretched(10)))

    def test_a_stop_before_the_boot_ended_says_nothing_and_one_after_it_says_so(self):
        said = []
        lift = spotlight.Lift(UDID, said.append, processes=Fake({}), poll=60).start()
        self.assertTrue(lift.stop())
        self.assertEqual(said, [])
        lift = spotlight.Lift(UDID, said.append, processes=Fake({10: [1, *launcher(UDID), 0]}), poll=60).start()
        lift.booted()
        self.assertTrue(lift.stop())
        self.assertEqual(said, ["the watch was stopped before its launch had finished"])


class ProcessesTests(unittest.TestCase):
    """The kernel's own answers, with no simulator."""

    def setUp(self):
        self.processes = host_processes.Processes()

    def background(self):
        pid = spawn_in_role(spotlight.BACKGROUND, "/bin/sleep", "600")
        def end():
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.addCleanup(end)
        return pid

    def test_a_process_spawned_in_the_background_role_is_given_its_normal_one(self):
        pid = self.background()
        self.assertEqual(self.processes.role(pid), spotlight.BACKGROUND)
        self.assertIsNone(self.processes.set_role(pid, spotlight.NORMAL))
        self.assertEqual(self.processes.role(pid), spotlight.NORMAL)

    @unittest.skipIf(os.geteuid() == 0, "root may set launchd's role")
    def test_a_refused_role_is_given_as_the_kernels_error(self):
        # launchd is another account's process, so the answer does not depend on how this test was started.
        self.assertEqual(self.processes.set_role(1, spotlight.NORMAL), "Operation not permitted")

    def test_a_watch_on_its_thread_lifts_a_real_process(self):
        pid = self.background()
        real = self.processes
        class Member(Fake):
            role, set_role = staticmethod(real.role), staticmethod(real.set_role)
        said, told = [], threading.Event()
        processes = Member({10: [1, *launcher(UDID), 0], pid: [10, PROGRAM, JOB, None]})
        def say(words):
            said.append(words)
            told.set()
        lift = spotlight.Lift(UDID, say, processes=processes, poll=0.01, kept=0.05).start()
        self.assertTrue(told.wait(stretched(30)))
        self.assertTrue(lift.wait(stretched(10)))
        self.assertRegex(said[0], r"^was in the background role and was given its normal one, as Spotlight \d+\.\d s "
                                  r"after the boot began; it kept it$")
        self.assertEqual(real.role(pid), spotlight.NORMAL)

    def test_a_processs_parent_path_arguments_and_environment_are_read(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(600)", UDID],
                                 stdout=subprocess.PIPE, env={**os.environ, "TMPDIR_OF_THE_TEST": OTHER})
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        self.assertIn(child.pid, self.processes.children(os.getpid()))
        self.assertIn(child.pid, self.processes.own())
        self.assertTrue(os.path.isabs(self.processes.path(child.pid)))
        held = self.processes.arguments(child.pid)
        self.assertIn(f"\0{UDID}\0".encode(), held)
        self.assertIn(f"TMPDIR_OF_THE_TEST={OTHER}".encode(), held)

    def test_a_process_that_has_gone_reads_as_nothing_and_takes_no_role(self):
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        self.assertEqual((self.processes.path(gone.pid), self.processes.arguments(gone.pid),
                          self.processes.role(gone.pid), self.processes.children(gone.pid)), ("", b"", None, []))
        self.assertEqual(self.processes.set_role(gone.pid, spotlight.NORMAL), "No such process")


if __name__ == "__main__":
    unittest.main()
