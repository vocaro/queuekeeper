#!/bin/bash
# Run only inside the freshly provisioned, disconnected guest.
set -euo pipefail
umask 077
media='/Volumes/My Shared Files/bootstrap'
if [[ $(/usr/bin/id -u) != 0 || ${SUDO_USER:-} != qk-admin ||
      $(/usr/sbin/sysctl -n hw.model) != VirtualMac* || ! -f "$media/install-cli.sh" ]]; then
    echo 'Refused: run this with sudo from the dedicated virtual guest administrator.' >&2
    exit 2
fi
if /usr/bin/id qk-test >/dev/null 2>&1 || [[ -e /Users/qk-test || -L /Users/qk-test ||
     -e /Applications/Xcode.app || -L /Applications/Xcode.app ||
     -e '/Library/Application Support/Queuekeeper/tart-guest-agent' ||
     -e /Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist ]]; then
    echo 'Refused: the disposable guest already contains bootstrap state; inspect the setup before proceeding.' >&2
    exit 2
fi
cd "$media"
/usr/bin/shasum -a 256 -c <<'CHECKSUMS'
@@CHECKSUMS@@
CHECKSUMS
/usr/sbin/pkgutil --check-signature "$media/python.pkg" | /usr/bin/grep -F 'Python Software Foundation' >/dev/null
/usr/sbin/installer -pkg "$media/python.pkg" -target /
python=/usr/local/bin/python3
"$python" -I -B -c 'import sys; assert sys.version_info >= (3, 14)'
stage=$(/usr/bin/mktemp -d /private/tmp/qk-cli-xcode.XXXXXXXX)
trap '/bin/rm -rf "$stage"' EXIT
cd "$stage"
# xip authenticates the Apple archive before producing an application.
/usr/bin/xip --expand "$media/Xcode.xip"
[[ -d Xcode.app && ! -L Xcode.app && ! -e /Applications/Xcode.app ]]
/bin/mv Xcode.app /Applications/Xcode.app
xcode=/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild
"$xcode" -version
echo 'Review and accept Xcode license terms yourself if you agree. A refusal stops setup.'
"$xcode" -license
"$xcode" -runFirstLaunch
# sysadminctl documents '-' as the interactive password input. Give this own
# one-time standard account a generated secret through its no-echo terminal,
# never as argv, an environment variable, a file or printed output.
"$python" -I -B - <<'PY'
import errno
import os
import pty
import re
import secrets
import select
import signal
import subprocess
import termios
import time

password = secrets.token_urlsafe(24).encode()
pid, terminal = pty.fork()
if pid == 0:
    os.execv('/usr/sbin/sysadminctl', ['sysadminctl', '-addUser', 'qk-test', '-fullName',
             'Queuekeeper Test', '-password', '-', '-home', '/Users/qk-test'])
deadline = time.monotonic() + 90
sent = 0
pending = b''
status = None
try:
    while time.monotonic() < deadline:
        ready, _, _ = select.select([terminal], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(terminal, 4096)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b''
            pending = (pending + chunk)[-2048:]
            if not chunk:
                break
        # Send only to the documented password prompt while the terminal has
        # disabled echo. Any other request needs the operator, never a guess.
        if (sent < 2 and not termios.tcgetattr(terminal)[3] & termios.ECHO
                and re.search(rb'(?:^|[\r\n])(?:enter |new |retype |repeat |verify |confirm )?'
                              rb'(?:user )?password(?: for (?:user )?qk-test)?:\s*$', pending, re.I)):
            os.write(terminal, password + b'\n')
            pending = b''
            sent += 1
        ended, result = os.waitpid(pid, os.WNOHANG)
        if ended:
            status = result
            break
    if status is None:
        # The terminal can close shortly before the exit status becomes visible.
        while time.monotonic() < deadline:
            ended, result = os.waitpid(pid, os.WNOHANG)
            if ended:
                status = result
                break
            time.sleep(0.05)
    if status is None or not os.WIFEXITED(status) or os.WEXITSTATUS(status) or not sent:
        raise RuntimeError('standard guest account could not be created securely')
finally:
    if status is None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    os.close(terminal)
uid = int(subprocess.check_output(['/usr/bin/id', '-u', 'qk-test'], text=True))
groups = subprocess.check_output(['/usr/bin/id', '-Gn', 'qk-test'], text=True).split()
home = subprocess.check_output(['/usr/bin/dscl', '.', '-read', '/Users/qk-test', 'NFSHomeDirectory'], text=True).strip()
if uid <= 501 or 'admin' in groups or 'staff' not in groups or home != 'NFSHomeDirectory: /Users/qk-test':
    raise RuntimeError('guest account is not the expected standard identity')
PY
/usr/sbin/createhomedir -c -u qk-test
[[ -d /Users/qk-test && ! -L /Users/qk-test && $(/usr/bin/stat -f %u /Users/qk-test) == $(/usr/bin/id -u qk-test) ]]
/usr/bin/codesign --verify --strict "$media/tart-guest-agent"
/usr/bin/install -d -o root -g wheel -m 0755 '/Library/Application Support/Queuekeeper'
/usr/bin/install -o root -g wheel -m 0755 "$media/tart-guest-agent" '/Library/Application Support/Queuekeeper/tart-guest-agent'
/usr/bin/install -o root -g wheel -m 0644 "$media/org.queuekeeper.tart-guest-rpc.plist" /Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist
/bin/launchctl bootstrap system /Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist
/bin/launchctl print system/org.queuekeeper.tart-guest-rpc >/dev/null
cd /
/bin/rm -rf "$stage"
trap - EXIT
echo 'Offline preparation completed; shutting down the disposable guest.'
/sbin/shutdown -h now
