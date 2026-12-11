"""Finder's resident accessibility observer. Loaded only by an explicit window creator.

References never leave the observer's thread. A destruction event retires a reference permanently,
including its close button; numeric Finder IDs are used only while creating/configuring a new window.
"""
import ctypes as C
import os
from pathlib import Path
import subprocess
import tempfile
import time


class Unavailable(RuntimeError):
    pass


class UnverifiedClose(Unavailable):
    restored = False


def finder_pid():
    """Fast user switching can leave another user's Finder running on the same Mac."""
    try:
        found = subprocess.check_output(["pgrep", "-u", str(os.getuid()), "-x", "Finder"],
                                        text=True, timeout=10).split()
    except subprocess.CalledProcessError as error:
        raise Unavailable("the current user has no running Finder") from error
    if len(found) != 1:
        raise Unavailable("the current user's Finder process is ambiguous")
    return int(found[0])


class Observer:
    def __init__(self):
        self.cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.ax = C.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        pointer = C.c_void_p

        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
            return fn

        self.string = bind(self.cf, "CFStringCreateWithCString", pointer, pointer, C.c_char_p, C.c_uint32)
        self.release = bind(self.cf, "CFRelease", None, pointer)
        self.retain = bind(self.cf, "CFRetain", pointer, pointer)
        self.equal = bind(self.cf, "CFEqual", C.c_bool, pointer, pointer)
        self.getstr = bind(self.cf, "CFStringGetCString", C.c_bool, pointer, pointer, C.c_long, C.c_uint32)
        self.count = bind(self.cf, "CFArrayGetCount", C.c_long, pointer)
        self.at = bind(self.cf, "CFArrayGetValueAtIndex", pointer, pointer, C.c_long)
        self.boolean = bind(self.cf, "CFBooleanGetValue", C.c_bool, pointer)
        self.copy = bind(self.ax, "AXUIElementCopyAttributeValue", C.c_int, pointer, pointer, C.POINTER(pointer))
        application = bind(self.ax, "AXUIElementCreateApplication", pointer, C.c_int)
        self.callback_type = C.CFUNCTYPE(None, pointer, pointer, pointer, pointer)
        observe = bind(self.ax, "AXObserverCreate", C.c_int, C.c_int, self.callback_type, C.POINTER(pointer))
        self.add = bind(self.ax, "AXObserverAddNotification", C.c_int, pointer, pointer, pointer, pointer)
        self.remove = bind(self.ax, "AXObserverRemoveNotification", C.c_int, pointer, pointer, pointer)
        self.action = bind(self.ax, "AXUIElementPerformAction", C.c_int, pointer, pointer)
        source = bind(self.ax, "AXObserverGetRunLoopSource", pointer, pointer)
        loop = bind(self.cf, "CFRunLoopGetCurrent", pointer)
        attach = bind(self.cf, "CFRunLoopAddSource", None, pointer, pointer, pointer)
        self.detach = bind(self.cf, "CFRunLoopRemoveSource", None, pointer, pointer, pointer)
        self.runloop = bind(self.cf, "CFRunLoopRunInMode", C.c_int, pointer, C.c_double, C.c_bool)
        self.valid_source = bind(self.cf, "CFRunLoopSourceIsValid", C.c_bool, pointer)
        self.invalidate_source = bind(self.cf, "CFRunLoopSourceInvalidate", None, pointer)
        trusted = bind(self.ax, "AXIsProcessTrusted", C.c_bool)
        if not trusted(): raise Unavailable("the window creator lacks Accessibility permission")
        self.pid = finder_pid()
        self.root = application(self.pid)
        self.created, self.dead, self.retained = [], [], []
        self.numbers = {}
        self.problem = None

        @self.callback_type
        def callback(_observer, element, notification, _context):
            try:
                name = self.text(notification)
                if name == "AXWindowCreated":
                    ref = self.retain(element)
                    self.retained.append(ref)
                    self.created.append(ref)
                    # Subscribe as soon as creation is delivered, before matching it to a request.
                    if not self.subscribe(ref, "AXUIElementDestroyed", allow_destroyed=True):
                        # An unrelated short-lived window can end before its creation event is
                        # delivered. Retire it; it must neither be adopted nor disable other windows.
                        self.dead.append(ref)
                elif name == "AXUIElementDestroyed":
                    ref = self.retain(element)
                    self.retained.append(ref)
                    self.dead.append(ref)
            except Exception:
                self.problem = "the Finder observer could not process an event"

        self.callback = callback  # ctypes callbacks must stay alive for the observer's whole lifetime.
        observer = pointer()
        self.checked(observe(self.pid, callback, C.byref(observer)), "create Finder observer")
        self.observer = observer.value
        self.mode = pointer.in_dll(self.cf, "kCFRunLoopDefaultMode")
        self.loop, self.source = loop(), source(self.observer)
        self.subscribe(self.root, "AXWindowCreated")
        self.subscribe(self.root, "AXUIElementDestroyed")
        attach(self.loop, self.source, self.mode)

    @staticmethod
    def checked(code, action):
        if code != 0: raise Unavailable(f"could not {action} (AX error {code})")

    def key(self, name):
        return self.string(None, name.encode(), 0x08000100)

    def text(self, ref):
        buf = C.create_string_buffer(32768)
        if not self.getstr(ref, buf, len(buf), 0x08000100): raise Unavailable("unreadable AX string")
        return buf.value.decode()

    def attr(self, ref, name):
        key, value = self.key(name), C.c_void_p()
        try: code = self.copy(ref, key, C.byref(value))
        finally: self.release(key)
        return code, value.value

    def subscribe(self, ref, name, *, allow_destroyed=False):
        key = self.key(name)
        try:
            code = self.add(self.observer, ref, key, None)
            if allow_destroyed and code == -25202: return False
            if code != -25209: self.checked(code, f"observe {name}")
            return True
        finally: self.release(key)

    def pump(self, seconds=.1):
        if not self.valid_source(self.source): raise Unavailable("the Finder observer's event source was lost")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.runloop(self.mode, max(0, min(.02, end - time.monotonic())), False)
        if self.problem: raise Unavailable(self.problem)
        if self.destroyed(self.root): raise Unavailable("Finder's observed application was destroyed")

    def destroyed(self, ref):
        return any(self.equal(ref, dead) for dead in self.dead)

    def script(self, body, *arguments):
        program = 'on run argv\n tell application "Finder"\n' + body + '\n end tell\nend run'
        done = subprocess.run(["osascript", "-e", program, *map(str, arguments)],
                              capture_output=True, text=True, timeout=20)
        if done.returncode: raise Unavailable("Finder did not complete the window creation request")
        return done.stdout.strip()

    def create(self, path, check):
        """Use a private staging folder to correlate the creator's result with one creation event.

        No title or folder from a user's window is recorded. An ambiguous/missing event is never adopted.
        The final target is set before returning the created window to its driver.
        """
        with tempfile.TemporaryDirectory(prefix="qk-finder-") as directory:
            check()
            self.pump()
            offset = len(self.created)
            number = int(self.script('set w to make new Finder window to (POSIX file (item 1 of argv))\n'
                                     'return id of w', directory))
            self.pump(.5)
            candidates = []
            for ref in self.created[offset:]:
                code, value = self.attr(ref, "AXTitle")
                if code == 0:
                    try:
                        if self.text(value) == Path(directory).name: candidates.append(ref)
                    finally: self.release(value)
            if len(candidates) != 1:
                raise Unavailable("Finder creation had no unambiguous observed window; no window was adopted")
            ref = candidates[0]
            self.pump()
            if self.destroyed(ref): raise Unavailable("the new Finder window was already destroyed")
            self.numbers[ref] = number
            check()
            try:
                self.standalone(ref)
                self.script('set target of Finder window id (item 1 of argv as integer) to '
                            '(POSIX file (item 2 of argv))', number, path)
                self.pump()
                if self.destroyed(ref): raise Unavailable("the new Finder window ended before it could be returned")
            except Exception:
                # Configuration failed after ownership was established. Settle this creation, too.
                self.close(ref, check)
                raise
            return ref, number

    def listed(self, ref):
        """An inactive tab retains a window reference but is absent from Finder's listed children."""
        code, children = self.attr(self.root, "AXChildren")
        self.checked(code, "read Finder's listed windows")
        if not children: raise Unavailable("Finder's listed windows are unreadable")
        try:
            size = self.count(children)
            if size > 128: raise Unavailable("Finder has too many listed children to verify the created window")
            if not any(self.equal(ref, self.at(children, index)) for index in range(size)):
                raise Unavailable("the created Finder window is no longer listed; it was left alone")
        finally: self.release(children)

    def standalone(self, ref):
        """A window's red close button can close other tabs. Never act on a tab group.

        Inspect only window chrome, not folder contents or tab titles. Full-screen chrome can
        live outside the window's AX tree, so that state is deliberately unsupported.
        """
        self.listed(ref)
        code, value = self.attr(ref, "AXFullScreen")
        self.checked(code, "read the created window's full-screen state")
        if not value: raise Unavailable("the created window's full-screen state is unreadable")
        try:
            if self.boolean(value): raise Unavailable("a full-screen Finder window was left alone")
        finally: self.release(value)
        budget = 128

        def visit(element, depth):
            nonlocal budget
            budget -= 1
            if budget < 0 or depth > 8:
                raise Unavailable("Finder window chrome could not be completely checked; it was left alone")
            code, role = self.attr(element, "AXRole")
            self.checked(code, "read Finder window chrome")
            if not role: raise Unavailable("Finder window chrome is unreadable")
            try: name = self.text(role)
            finally: self.release(role)
            if name == "AXTabGroup":
                raise Unavailable("a Finder window with a tab bar was left alone to protect its other tabs")
            if name not in ("AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea"): return
            code, children = self.attr(element, "AXChildren")
            self.checked(code, "read Finder window chrome children")
            if not children: raise Unavailable("Finder window chrome children are unreadable")
            try:
                size = self.count(children)
                if size > budget:
                    raise Unavailable("Finder window chrome is too large to check; it was left alone")
                for index in range(size): visit(self.at(children, index), depth + 1)
            finally: self.release(children)

        visit(ref, 0)

    def gone(self, ref, check):
        # AX destruction retires the reference even when a window is merely hidden. A read-only
        # scripting check distinguishes that from a window that actually ceased to exist. A reused
        # number is deliberately inconclusive: it is never used as a close target here.
        check()
        present = self.script("return exists Finder window id (item 1 of argv as integer)", self.numbers[ref])
        if present not in ("true", "false"): raise Unavailable("Finder's window existence could not be read")
        return present == "false"

    def retired(self, ref, check):
        return ("already closed" if self.gone(ref, check) else
                "retired; a window with that numeric ID remains and was left alone")

    def close(self, ref, check):
        self.pump()
        check()
        if self.destroyed(ref): return self.retired(ref, check)
        code, button = self.attr(ref, "AXCloseButton")
        self.checked(code, "read the created window's close button")
        if not button: raise Unavailable("the created window has no close button")
        try:
            # Read replies can deliver queued destruction events. Never use a replacement's button.
            self.pump()
            check()
            if self.destroyed(ref): return self.retired(ref, check)
            self.standalone(ref)
            self.pump()
            check()
            if self.destroyed(ref): return self.retired(ref, check)
            key = self.key("AXPress")
            try:
                code = self.action(button, key)
                # A failed AX reply can still mean the action was dispatched. Verification, not
                # that reply, decides whether the foreground may be released.
                if code not in (0, -25204):
                    raise UnverifiedClose(f"Finder close returned AX error {code}; its outcome is unverified")
            finally: self.release(key)
        finally: self.release(button)
        end = time.monotonic() + 5
        try:
            while time.monotonic() < end:
                self.pump()
                check()
                if self.destroyed(ref):
                    if not self.gone(ref, check):
                        raise UnverifiedClose("Finder retired the reference but its numeric window ID remains; "
                                              "the dispatched close is unverified")
                    return "closed and verified"
        except Exception as error:
            raise UnverifiedClose(f"Finder close verification was interrupted: {error}") from error
        raise UnverifiedClose("Finder did not confirm destruction of the created window")

    def stop(self):
        self.detach(self.loop, self.source, self.mode)
        self.release(self.observer)
        for ref in self.retained: self.release(ref)
        self.release(self.root)
