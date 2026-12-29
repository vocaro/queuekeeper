"""Admitted, foreground-only check of Finder's creation/destruction accessibility events.

Run with this checkout's `qk admit --foreground -- python3 tools/probes/finder-window-probe.py`.
Only windows made by this script are closed; no window titles or user content are logged.
"""
import ctypes as C
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import checkout
checkout.activate()
from queuekeeper_mac_desktop import reservations
import os

reservations.require_foreground(os.environ.get(reservations.OWNER))
cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
ax = C.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
P = C.c_void_p

def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn

string = bind(cf, "CFStringCreateWithCString", P, P, C.c_char_p, C.c_uint32)
release = bind(cf, "CFRelease", None, P)
retain = bind(cf, "CFRetain", P, P)
equal = bind(cf, "CFEqual", C.c_bool, P, P)
getstr = bind(cf, "CFStringGetCString", C.c_bool, P, P, C.c_long, C.c_uint32)
copy = bind(ax, "AXUIElementCopyAttributeValue", C.c_int, P, P, C.POINTER(P))
count = bind(cf, "CFArrayGetCount", C.c_long, P)
at = bind(cf, "CFArrayGetValueAtIndex", P, P, C.c_long)
app = bind(ax, "AXUIElementCreateApplication", P, C.c_int)
callback_type = C.CFUNCTYPE(None, P, P, P, P)
observe = bind(ax, "AXObserverCreate", C.c_int, C.c_int, callback_type, C.POINTER(P))
add = bind(ax, "AXObserverAddNotification", C.c_int, P, P, P, P)
source = bind(ax, "AXObserverGetRunLoopSource", P, P)
loop = bind(cf, "CFRunLoopGetCurrent", P)
attach = bind(cf, "CFRunLoopAddSource", None, P, P, P)
runloop = bind(cf, "CFRunLoopRunInMode", C.c_int, P, C.c_double, C.c_bool)
mode = P.in_dll(cf, "kCFRunLoopDefaultMode")

def text(ref):
    buf = C.create_string_buffer(8192)
    return buf.value.decode() if getstr(ref, buf, len(buf), 0x08000100) else None

def attr(ref, name):
    key, value = string(None, name.encode(), 0x08000100), P()
    try: code = copy(ref, key, C.byref(value))
    finally: release(key)
    return code, value.value

def pump(seconds=.3):
    end = time.monotonic() + seconds
    while time.monotonic() < end: runloop(mode, min(.05, end-time.monotonic()), False)

pid = int(subprocess.check_output(["pgrep", "-u", str(os.getuid()), "-x", "Finder"], text=True).strip())
root = app(pid)
events, created = [], []

@callback_type
def callback(_observer, element, notification, _context):
    name = text(notification)
    events.append(name)
    if name == "AXWindowCreated": created.append(retain(element))

observer = P()
assert observe(pid, callback, C.byref(observer)) == 0
key = string(None, b"AXWindowCreated", 0x08000100)
assert add(observer, root, key, None) == 0
release(key)
attach(loop(), source(observer), mode)

def make(path):
    reservations.require_foreground(os.environ.get(reservations.OWNER))
    script = ('on run argv\n tell application "Finder"\n'
              'set w to make new Finder window to (POSIX file (item 1 of argv))\n'
              'return id of w\n end tell\nend run')
    return int(subprocess.check_output(["osascript", "-e", script, str(path)], text=True).strip())

def close(number):
    reservations.require_foreground(os.environ.get(reservations.OWNER))
    subprocess.run(["osascript", "-e", f'tell application "Finder" to close Finder window id {number}'],
                   check=True, capture_output=True, text=True)
    pump()

with tempfile.TemporaryDirectory(prefix="qk-99-") as directory:
    path = Path(directory)
    first = make(path)
    pump(1)
    print(json.dumps({"host": os.uname().nodename, "finderPID": pid,
                      "createdEvents": len(created), "events": events}), flush=True)
    assert len(created) == 1, "creation did not produce one unambiguous AX window"
    window = created[0]
    code, title = attr(window, "AXTitle")
    assert code == 0 and text(title) == path.name
    release(title)
    destroyed = string(None, b"AXUIElementDestroyed", 0x08000100)
    registered = add(observer, window, destroyed, None)
    release(destroyed)
    print(json.dumps({"destructionRegistration": registered}), flush=True)
    assert registered == 0
    close(first)
    code, value = attr(window, "AXRole")
    if value: release(value)
    second = make(path)
    pump(1)
    code2, value = attr(window, "AXRole")
    if value: release(value)
    print(json.dumps({"events": events, "oldRoleAfterClose": code,
                      "oldRoleAfterReplacement": code2,
                      "sameFinderID": first == second,
                      "sameAXReference": equal(window, created[-1])}), flush=True)
    close(second)
    assert "AXUIElementDestroyed" in events
    assert code != 0 and code2 != 0
print("Finder observer live probe passed", flush=True)
