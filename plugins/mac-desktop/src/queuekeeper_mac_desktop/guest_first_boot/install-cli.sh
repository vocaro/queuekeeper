#!/bin/bash
# Run only inside the freshly provisioned, disconnected guest.
set -euo pipefail
umask 077
media='/Volumes/My Shared Files/bootstrap'
desktop_setup=@@DESKTOP_SETUP@@
autologin_setup=@@AUTO_LOGIN@@
license_accepted=@@LICENSE_ACCEPTED@@
# The setup window reads these names, never their contents, to say aloud when
# the guest needs its operator. A guest without the folder works the same.
status='/Volumes/My Shared Files/status'
note() { if [[ -d $status && ! -L $status ]]; then printf '%s\n' "$$.$RANDOM" > "$status/$1" || true; fi; }
refuse() { note refused; echo "Refused: $1" >&2; exit 2; }
mode=${1:-start}
[[ $# == 0 || ( $# == 1 && ( $mode == --resume || $mode == --resume-standard-account ) ) ]] || refuse 'unknown setup option'
[[ $(/usr/bin/id -u) == 0 && ${SUDO_USER:-} == qk-admin && $0 == "$media/install-cli.sh" &&
   $(/usr/sbin/sysctl -n hw.model) == VirtualMac* && -f "$media/install-cli.sh" && ! -L "$media/install-cli.sh" ]] ||
    refuse 'run the reviewed installer with sudo inside the dedicated virtual guest administrator account'
cd "$media"
/usr/bin/shasum -a 256 -c <<'CHECKSUMS'
@@CHECKSUMS@@
CHECKSUMS
# Native first boot may have enabled automatic login for this guest only.
# Query the documented system tool and accept only its affirmative OFF result.
automatic_login_off() {
    local status
    status=$(LC_ALL=C /usr/sbin/sysadminctl -autologin status 2>&1) || return 1
    [[ $status != *$'\n'* ]] && /usr/bin/grep -Exq '@@AUTO_LOGIN_STATUS@@' <<< "$status"
}
# A desktop guest later signs in its standard test account by itself, because
# each disposable clone starts at the login window with nobody there.
automatic_login_test() {
    local status
    status=$(LC_ALL=C /usr/sbin/sysadminctl -autologin status 2>&1) || return 1
    [[ $status != *$'\n'* ]] && /usr/bin/grep -Exq '@@DESKTOP_LOGIN_STATUS@@' <<< "$status"
}
login_expected() { if [[ $desktop_setup == 1 ]]; then automatic_login_test; else automatic_login_off; fi; }
if [[ $autologin_setup == 1 ]]; then
    if ! automatic_login_off; then
        LC_ALL=C /usr/sbin/sysadminctl -autologin off </dev/null >/dev/null 2>&1 ||
            refuse 'turn automatic login Off in guest Users & Groups, then reopen the installer'
    fi
    automatic_login_off || refuse 'automatic login Off could not be verified; review guest Users & Groups'
fi
# Root-owned, guest-local continuity only. A new installer or guest cannot use
# a checkpoint from a different setup, and a pre-existing account cannot enroll.
journal=/var/db/queuekeeper-cli-bootstrap
vm=$(/usr/sbin/ioreg -rd1 -c IOPlatformExpertDevice | /usr/bin/awk -F\" '/IOPlatformUUID/ {print $4; exit}')
admin=$(/usr/bin/dscl . -read /Users/qk-admin GeneratedUID | /usr/bin/awk '{print $2}')
admin_uid=$(/usr/bin/id -u qk-admin)
admin_groups=$(/usr/bin/id -Gn qk-admin)
[[ $admin_uid =~ ^[0-9]+$ && $admin_uid -gt 0 && ${SUDO_UID:-} == "$admin_uid" && " $admin_groups " == *" admin "* ]] || refuse 'guest administrator identity cannot be established'
installer_digest=$(/usr/bin/shasum -a 256 "$media/install-cli.sh" | /usr/bin/awk '{print $1}')
uuid_pattern='^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$'
[[ $vm =~ $uuid_pattern && $admin =~ $uuid_pattern && $installer_digest =~ ^[[:xdigit:]]{64}$ ]] || refuse 'guest continuity cannot be established'
identity=$(printf '%s\n' qk-cli-bootstrap-1 "$vm" "$admin" "$installer_digest")
private_file() { [[ -f $1 && ! -L $1 && $(/usr/bin/stat -f '%u:%Lp:%l' "$1") == 0:600:1 ]]; }
checkpoint() {
    local temporary
    temporary=$(/usr/bin/mktemp "$journal/state.XXXXXXXX")
    printf '%s\n' "$1" > "$temporary"
    /bin/mv -f "$temporary" "$journal/state"
}
account_absent() {
    local records
    records=$(/usr/bin/dscl . -list /Users) || return 1
    ! /usr/bin/grep -Fxq qk-test <<< "$records" && ! /usr/bin/id qk-test >/dev/null 2>&1 && [[ ! -e /Users/qk-test && ! -L /Users/qk-test ]]
}
stage=''
# Present once this installer, having proved qk-test absent, starts creating it.
# Only such an account may be given its password again.
account_started=$journal/account-started
lock_setup() {
    /bin/mkdir -m 0700 "$journal/active" || refuse 'another guest installer is active or its interruption needs operator review'
    trap 'if [[ $? != 0 ]]; then note refused; fi; if [[ -n $stage ]]; then /bin/rm -rf "$stage"; fi; /bin/rmdir "$journal/active"' EXIT
}
agent='/Library/Application Support/Queuekeeper/tart-guest-agent'
daemon=/Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist
verify_checkpoint() {
    [[ -d $journal && ! -L $journal && $(/usr/bin/stat -f '%u:%Lp' "$journal") == 0:700 ]] || refuse 'no trusted guest resume checkpoint; restore a new candidate'
    private_file "$journal/identity" && private_file "$journal/state" || refuse 'invalid guest resume checkpoint'
    [[ $(/bin/cat "$journal/identity") == "$identity" ]] || refuse 'guest or reviewed installer changed since setup started'
    lock_setup
}
if [[ $mode == start && ( -e $journal || -L $journal ) ]]; then
    # The same Finder launcher can be opened again. No guessed continuation,
    # additional command, clipboard or guest automation is required.
    verify_checkpoint
    case $(/bin/cat "$journal/state") in
        license-ready)
            echo 'Python and the reviewed Xcode archive installation are complete. Licensing or first launch did not finish.'
            echo '1: retry Xcode licensing and first launch. 2: cancel.'
            continuation=--resume
            ;;
        tools-ready)
            if [[ -e $account_started || -L $account_started ]]; then
                echo 'Python and Xcode are complete. Continuing the standard account that this installer started.'
                continuation=''
                mode=--resume
            elif account_absent; then
                echo 'Python and Xcode are complete. No local qk-test account is present.'
                echo '1: retry secure standard-account creation. 2: cancel and create Standard qk-test in guest Users & Groups, then reopen this launcher.'
                continuation=--resume
            else
                echo 'Python and Xcode are complete. A qk-test account or home is present.'
                echo 'Review the local Standard qk-test in guest Users & Groups and set its known test-only password if needed.'
                echo '1: continue with the reviewed standard account and authenticate. 2: cancel to inspect or repair the account.'
                continuation=--resume-standard-account
            fi
            ;;
        account-ready)
            echo 'The standard account was authenticated. Python and Xcode are complete.'
            echo '1: continue the remaining reviewed RPC installation. 2: cancel.'
            continuation=--resume
            ;;
        rotating-admin) refuse 'administrator password rotation may have started; restore a new candidate rather than guessing credentials' ;;
        completed) refuse 'setup already completed; shut down the guest normally' ;;
        *) refuse 'toolchain did not complete its checkpoint; inspect the failure or restore a new candidate' ;;
    esac
    if [[ -n $continuation ]]; then
        printf 'Select 1 to continue or 2 to cancel, then press Return: '
        IFS= read -r choice </dev/tty || refuse 'no attended continuation selected'
        [[ $choice == 1 ]] || refuse 'continuation cancelled; no completed step was reset'
        mode=$continuation
    fi
elif [[ $mode == start ]]; then
    account_absent && [[ ! -e /Applications/Xcode.app && ! -L /Applications/Xcode.app && ! -e $agent && ! -L $agent && ! -e $daemon && ! -L $daemon ]] ||
        refuse 'the disposable guest already contains bootstrap state'
    if /bin/launchctl print system/org.queuekeeper.tart-guest-rpc >/dev/null 2>&1; then
        refuse 'guest RPC label is already loaded'
    fi
    /bin/mkdir -m 0700 "$journal"
    lock_setup
    printf '%s\n' "$identity" > "$journal/identity"
    checkpoint installing-tools
    /usr/sbin/pkgutil --check-signature "$media/python.pkg" | /usr/bin/grep -F 'Python Software Foundation' >/dev/null
    /usr/sbin/installer -pkg "$media/python.pkg" -target /
    python=/usr/local/bin/python3
    "$python" -I -B -c 'import sys; assert sys.version_info >= (3, 14)'
    stage=$(/usr/bin/mktemp -d /private/tmp/qk-cli-xcode.XXXXXXXX)
    cd "$stage"
    "$python" -I -B - "$media/Xcode.xip" <<'QK_XIP_PY'
import os
import signal
import subprocess
import sys
import time

def interrupt(signum, frame):
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, interrupt)
signal.signal(signal.SIGHUP, interrupt)
started = time.monotonic()
print("Extracting Xcode. This can take a while; progress reports elapsed time only.", flush=True)
with subprocess.Popen(["/usr/bin/xip", "--expand", sys.argv[1]], start_new_session=True) as child:
    try:
        while True:
            try:
                status = child.wait(timeout=20)
                break
            except subprocess.TimeoutExpired:
                print(f"Xcode extraction is still running ({int(time.monotonic() - started)} s elapsed).", flush=True)
    except KeyboardInterrupt:
        # Ignore repeated interrupts during cleanup of our own extraction group.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        print("Xcode extraction interrupted.", flush=True)
        sys.exit(130)
    status = status if status >= 0 else 128 - status
    print(f"Xcode extraction {'completed' if status == 0 else 'failed'} (exit status {status}, {int(time.monotonic() - started)} s elapsed).", flush=True)
    sys.exit(status)
QK_XIP_PY
    [[ -d Xcode.app && ! -L Xcode.app && ! -e /Applications/Xcode.app ]]
    /bin/mv Xcode.app /Applications/Xcode.app
    cd /
    /bin/rm -rf "$stage"
    stage=''
    checkpoint license-ready
else
    verify_checkpoint
fi
phase=$(/bin/cat "$journal/state")
python=/usr/local/bin/python3
xcode_app=/Applications/Xcode.app
xcode="$xcode_app/Contents/Developer/usr/bin/xcodebuild"
if [[ $phase == license-ready && $mode != --resume-standard-account ]]; then
    account_absent && [[ -d $xcode_app && ! -L $xcode_app && -f $xcode && ! -L $xcode &&
                         ! -e $agent && ! -L $agent && ! -e $daemon && ! -L $daemon ]] ||
        refuse 'the reviewed toolchain checkpoint has incompatible guest state'
    "$python" -I -B -c 'import sys; assert sys.version_info >= (3, 14)' ||
        refuse 'the checkpointed Python installation is unavailable'
    /usr/bin/codesign --verify --strict --deep -R '=anchor apple and identifier "com.apple.dt.Xcode"' "$xcode_app" ||
        refuse 'the checkpointed Xcode app does not have its expected valid Apple signature'
    "$xcode" -version || refuse 'the checkpointed Xcode executable is unavailable'
    if [[ $license_accepted == 1 ]]; then
        echo 'Accepting the Xcode license, which the owner accepted for this exact Xcode archive.'
        "$xcode" -license accept </dev/null ||
            refuse 'the owner-accepted Xcode license could not be applied; reopen this launcher to retry the reviewed license phase'
    else
        echo 'Review and accept Xcode license terms yourself if you agree: type agree at the end of the license.'
        license_attempt=1
        until "$xcode" -license </dev/tty; do
            [[ $license_attempt -lt 3 ]] ||
                refuse 'Xcode licensing did not finish; reopen this launcher to retry the reviewed license phase'
            license_attempt=$((license_attempt + 1))
            printf 'The license was not accepted. Select 1 to see it again or 2 to cancel, then press Return: '
            IFS= read -r choice </dev/tty && [[ $choice == 1 ]] ||
                refuse 'Xcode licensing did not finish; reopen this launcher to retry the reviewed license phase'
        done
    fi
    "$xcode" -runFirstLaunch ||
        refuse 'Xcode first launch did not finish; reopen this launcher to retry the reviewed license phase'
    "$xcode" -checkFirstLaunchStatus ||
        refuse 'Xcode first launch is incomplete; reopen this launcher to retry the reviewed license phase'
    checkpoint tools-ready
    phase=tools-ready
fi
[[ $phase == tools-ready || $phase == account-ready ]] || refuse 'toolchain installation did not complete its checkpoint; restore a new candidate'
"$python" -I -B -c 'import sys; assert sys.version_info >= (3, 14)'
"$xcode" -checkFirstLaunchStatus || refuse 'Xcode first launch is incomplete; inspect it before continuing'
account_facts() {
    local uid groups home guid gid local_uid local_gid shell group
    uid=$( /usr/bin/id -u qk-test) || return 1
    gid=$( /usr/bin/id -g qk-test) || return 1
    groups=$( /usr/bin/id -Gn qk-test) || return 1
    home=$( /usr/bin/dscl . -read /Users/qk-test NFSHomeDirectory) || return 1
    guid=$( /usr/bin/dscl . -read /Users/qk-test GeneratedUID | /usr/bin/awk '{print $2; exit}') || return 1
    local_uid=$( /usr/bin/dscl . -read /Users/qk-test UniqueID) || return 1
    local_gid=$( /usr/bin/dscl . -read /Users/qk-test PrimaryGroupID) || return 1
    shell=$( /usr/bin/dscl . -read /Users/qk-test UserShell) || return 1
    [[ $local_uid == "UniqueID: $uid" && $local_gid == "PrimaryGroupID: $gid" ]] || return 1
    case "$shell" in 'UserShell: /bin/zsh'|'UserShell: /bin/bash'|'UserShell: /bin/sh') ;; *) return 1 ;; esac
    [[ $uid =~ ^[0-9]+$ && $uid -gt 501 && $gid == 20 && $guid =~ $uuid_pattern &&
       " $groups " == *" staff "* && " $groups " != *" admin "* && " $groups " != *" wheel "* &&
       " $groups " != *" _developer "* && " $groups " != *" sudo "* && $home == 'NFSHomeDirectory: /Users/qk-test' ]] || return 1
    for group in $groups; do
        case "$group" in
            staff|everyone|localaccounts|_appstore|_lpoperator|_analyticsusers|com.apple.sharepoint.group.*) ;;
            *) return 1 ;;
        esac
    done
    printf '%s:%s\n' "$uid" "$guid"
}
# sysadminctl documents '-' as the interactive password input. Give this own
# one-time standard account a generated secret through its no-echo terminal,
# never as argv, an environment variable, a file or printed output.
account_step() {
QK_ACCOUNT_STEP=$1 "$python" -I -B - <<'PY'
import errno
import os
import pty
import re
import secrets
import select
import signal
import subprocess
import sys
import termios
import time

class TimedOut(RuntimeError):
    pass

def secure_prompt(command, password, maximum, category, timeout=300):
    pid, terminal = pty.fork()
    if pid == 0:
        os.execv(command[0], command)
        os._exit(127)
    deadline = time.monotonic() + timeout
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
            # Only exact known no-echo password prompts. Never relay raw
            # PTY output or accept an authorization prompt programmatically.
            if (sent < maximum and not termios.tcgetattr(terminal)[3] & termios.ECHO
                    and re.search(rb'(?:^|[\r\n])(?:enter |retype |repeat |verify |confirm )?(?:new )?'
                                  rb'(?:user )?password(?: for (?:user )?qk-test| for new user)?:\s*$', pending, re.I)):
                os.write(terminal, password + b'\n')
                pending = b''
                sent += 1
            ended, result = os.waitpid(pid, os.WNOHANG)
            if ended:
                status = result
                break
        if status is None:
            while time.monotonic() < deadline:
                ended, result = os.waitpid(pid, os.WNOHANG)
                if ended:
                    status = result
                    break
                time.sleep(0.05)
        if status is None:
            raise TimedOut(category + ': timed out waiting for the guest permission prompt')
        if not sent:
            raise RuntimeError(category + ': no recognized no-echo password prompt; use manual recovery')
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status):
            raise RuntimeError(category + ': command failed; inspect the guest standard account before resuming')
    except OSError:
        raise RuntimeError(category + ': guest terminal interaction failed; use manual recovery') from None
    finally:
        if status is None:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
        os.close(terminal)

def desktop_password():
    # Queuekeeper generated it for this guest alone and keeps a copy on the
    # parent Mac, where the owner reads it for the attended desktop login.
    # Never print it, and never quote the file in an error.
    try:
        with open("/Volumes/My Shared Files/bootstrap/qk-test-password", encoding="ascii") as stream:
            value = stream.read(64)
    except (OSError, ValueError):
        value = ""
    if not re.fullmatch("[a-z]{4}(-[a-z]{4}){1,3}\\n", value):
        raise RuntimeError("The generated guest-only qk-test password is unavailable; restore a new candidate")
    return value.strip().encode()

def automatic_login(password):
    # sysadminctl fails at the login window (SACSetAutoLoginPassword error 22)
    # and still exits 0. Write what macOS keeps for automatic login itself: the
    # password under Apple's fixed key, padded with zeros, for root alone.
    key = bytes.fromhex("7d895223d2bcddeaa3b91f")
    plain = password + bytes(12 - len(password) % 12)
    path = "/etc/kcpassword"
    temporary = path + ".qk"
    try:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(bytes(byte ^ key[index % len(key)] for index, byte in enumerate(plain)))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        subprocess.run(["/usr/bin/defaults", "write", "/Library/Preferences/com.apple.loginwindow",
                        "autoLoginUser", "qk-test"], check=True, timeout=60, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Automatic sign-in of the standard guest account: its settings could not be written") from None

# Begin account creation only after the guest checkpoint and pristine check.
# The desktop pilot needs an attended standard-account login on fresh boots.
try:
    password = desktop_password() if "@@DESKTOP_SETUP@@" == "1" else secrets.token_urlsafe(24).encode()
    if os.environ.get('QK_ACCOUNT_STEP') == 'autologin':
        automatic_login(password)
        sys.exit(0)
    if os.environ.get('QK_ACCOUNT_STEP') == 'create':
        secure_prompt(['/usr/sbin/sysadminctl', '-addUser', 'qk-test', '-fullName', 'Queuekeeper Test',
                       '-password', '-', '-home', '/Users/qk-test'], password, 2, 'Standard guest account creation', 900)
    else:
        secure_prompt(['/usr/bin/passwd', 'qk-test'], password, 2, 'Standard guest account password', 900)
    secure_prompt(['/usr/bin/sudo', '-u', 'qk-admin', '/usr/bin/su', 'qk-test', '-c', '/usr/bin/true'],
                  password, 1, 'Standard guest account authentication')
except TimedOut as error:
    print(error, file=sys.stderr)
    sys.exit(3)
except RuntimeError as error:
    print(error, file=sys.stderr)
    sys.exit(1)
PY
}
if [[ $phase == tools-ready && $mode != --resume-standard-account ]]; then
    if [[ -e $account_started || -L $account_started ]]; then
        private_file "$account_started" || refuse 'the standard account checkpoint changed; restore a new candidate'
    else
        account_absent || refuse 'qk-test may have been partially created; review or reset its password in guest Users & Groups, then reopen the launcher or use --resume-standard-account'
        printf '%s\n' started > "$account_started"
    fi
    created=0
    attempt=1
    while account_absent; do
        echo 'Creating the standard guest account. If macOS asks whether guest Terminal can administer this computer, click Allow.'
        echo 'The installer waits up to 15 minutes for that answer; it never grants consent.'
        note consent
        outcome=0
        account_step create || outcome=$?
        if [[ $outcome == 0 ]]; then created=1; break; fi
        account_absent || break
        [[ $outcome == 3 && $attempt -lt 3 ]] || refuse 'the standard account was not created; reopen this launcher to try again'
        attempt=$((attempt + 1))
        echo 'The permission prompt was not answered. Asking again.'
    done
    if [[ $created == 0 ]]; then
        # Interrupted between creating the record and setting its password. The
        # account began here from a proved absence, so its secret can be set again.
        account_facts >/dev/null || refuse 'the partly created qk-test is not the expected local standard account'
        echo 'The standard account was only partly created. Setting its generated password and continuing.'
        account_step password ||
            refuse 'the partly created account could not be finished; reopen this launcher to try again, or set its password and use --resume-standard-account'
    fi
    note working
elif [[ $phase == tools-ready ]]; then
    echo 'Confirm the dedicated qk-test account is Standard in guest Users & Groups. Enter its known password when prompted.'
fi
facts=$(account_facts) || refuse 'qk-test is not the expected local standard account'
if [[ $phase == tools-ready ]]; then
    # A partially created account may have no home yet. Creating only its
    # positively identified standard home does not establish authentication.
    if [[ ! -e /Users/qk-test && ! -L /Users/qk-test ]]; then /usr/sbin/createhomedir -c -u qk-test; fi
    [[ -d /Users/qk-test && ! -L /Users/qk-test && $(/usr/bin/stat -f %u /Users/qk-test) == $(/usr/bin/id -u qk-test) ]] || refuse 'standard account home is not the expected owned directory'
    if [[ $mode == --resume-standard-account ]]; then
        # Run su as the non-root administrator, never as root. Require the
        # operator to authenticate as the dedicated standard guest account.
        /usr/bin/sudo -u qk-admin /usr/bin/su qk-test -c /usr/bin/true || refuse 'standard account authentication failed; review its guest-only password'
    fi
    if [[ -e $journal/account || -L $journal/account ]]; then
        private_file "$journal/account" && [[ $(/bin/cat "$journal/account") == "$facts" ]] || refuse 'partial guest account checkpoint changed'
    else
        printf '%s\n' "$facts" > "$journal/account"
    fi
    checkpoint account-ready
else
    private_file "$journal/account" && [[ $(/bin/cat "$journal/account") == "$facts" ]] || refuse 'previously verified guest account identity changed'
    [[ -d /Users/qk-test && ! -L /Users/qk-test && $(/usr/bin/stat -f %u /Users/qk-test) == $(/usr/bin/id -u qk-test) ]] || refuse 'standard account home changed'
fi
# Compile before installing the protected service or marking rotation as
# started. The approved Xcode may target a different macOS release than the
# guest; use its own SDK and a private module cache.
stage=$(/usr/bin/mktemp -d /private/tmp/qk-cli-rotation.XXXXXXXX)
swiftc=/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc
sdk=/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk
[[ -d $sdk ]] || refuse 'the reviewed Xcode macOS SDK is unavailable'
/bin/mkdir -m 0700 "$stage/module-cache"
"$swiftc" -sdk "$sdk" -module-cache-path "$stage/module-cache" "$media/rotate-admin.swift" -o "$stage/rotate-admin" ||
    refuse 'administrator rotation helper could not compile; reopen this launcher to retry before rotation'
/usr/bin/codesign --verify --strict "$media/tart-guest-agent"
install_checked() {
    local source=$1 dest=$2 permission=$3
    if [[ -e $dest || -L $dest ]]; then
        [[ -f $dest && ! -L $dest && $(/usr/bin/stat -f '%u:%g:%Lp:%l' "$dest") == "0:0:$permission:1" ]] &&
            /usr/bin/cmp -s "$source" "$dest" || refuse 'existing RPC material differs from the reviewed artifact'
    else
        /usr/bin/install -o root -g wheel -m "$permission" "$source" "$dest"
    fi
}
agent_directory='/Library/Application Support/Queuekeeper'
if [[ -e $agent_directory || -L $agent_directory ]]; then
    [[ -d $agent_directory && ! -L $agent_directory && $(/usr/bin/stat -f '%u:%g:%Lp' "$agent_directory") == 0:0:755 ]] || refuse 'guest RPC installation directory differs from the approved owner or mode'
else
    /usr/bin/install -d -o root -g wheel -m 0755 "$agent_directory"
fi
install_checked "$media/tart-guest-agent" "$agent" 755
install_checked "$media/org.queuekeeper.tart-guest-rpc.plist" "$daemon" 644
if ! /bin/launchctl print system/org.queuekeeper.tart-guest-rpc >/dev/null 2>&1; then
    /bin/launchctl bootstrap system "$daemon"
fi
/bin/launchctl print system/org.queuekeeper.tart-guest-rpc >/dev/null
if [[ $desktop_setup == 1 ]]; then
    # Everything that can be tried again comes before the service, which installs once.
    admin_password="$media/qk-admin-password"
    [[ -f $admin_password && ! -L $admin_password ]] || refuse 'the generated guest administrator password is unavailable; restore a new candidate'
    account_step autologin && automatic_login_test ||
        refuse 'automatic sign-in of qk-test could not be set; reopen this launcher to try again'
    # The payload and installer were already verified against their reviewed
    # hashes. Read only the specific interpreter and dedicated account facts;
    # the embedded broker authentication key must stay inside the payload.
    desktop_python=$("$python" -I -B - "$media/desktop-service.json" "${facts%%:*}" <<'DESKTOP_PY'
import base64
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

def repair_python_framework(python, digest, root=Path('/'), root_uid=0):
    framework = root / 'Library/Frameworks/Python.framework'
    if not python.is_relative_to(framework):
        return
    parts = python.relative_to(framework).parts
    if (len(parts) != 4 or parts[0] != 'Versions' or
            not re.fullmatch(r'[0-9]+\.[0-9]+', parts[1]) or parts[2] != 'bin' or
            parts[3] != 'python' + parts[1]):
        return
    # The python.org package installs its files group-writable, and the
    # protected service refuses to start while any of them is. Only the
    # framework's own directories and what the approved package put in this
    # version may have group/other write bits removed. Open the complete path
    # without following links, and check every entry and the interpreter's
    # digest before any change.
    versions = framework / 'Versions'
    version = versions / parts[1]
    repairable = (versions, version, version / 'bin')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        def opened(path, flags, parent=None):
            descriptor = os.open(path, flags, dir_fd=parent)
            stack.callback(os.close, descriptor)
            return descriptor

        changes = []
        descriptor = opened(root, flags)
        directory = root
        for component in (*python.relative_to(root).parts[:-1], None):
            info = os.fstat(descriptor)
            assert stat.S_ISDIR(info.st_mode) and info.st_uid == root_uid
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o022:
                assert directory in repairable
                changes.append((descriptor, mode & ~0o022))
            if component is not None:
                descriptor = opened(component, flags, descriptor)
                directory /= component
        executable = opened(python.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, descriptor)
        info = os.fstat(executable)
        assert stat.S_ISREG(info.st_mode) and info.st_uid == root_uid and info.st_nlink == 1
        with os.fdopen(executable, 'rb', closefd=False) as stream:
            assert hashlib.file_digest(stream, 'sha256').hexdigest() == digest
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o022:
            changes.append((executable, mode & ~0o022))
        def writable():
            for directory, names, files, parent in os.fwalk(version, follow_symlinks=False):
                for name in names + files:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    assert info.st_uid == root_uid
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    assert stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
                    mode = stat.S_IMODE(info.st_mode)
                    if mode & 0o022:
                        yield name, parent, mode & ~0o022

        for _ in writable():
            pass
        for descriptor, mode in changes:
            os.fchmod(descriptor, mode)
            assert stat.S_IMODE(os.fstat(descriptor).st_mode) == mode
        for name, parent, mode in writable():
            os.chmod(name, mode, dir_fd=parent, follow_symlinks=False)
        assert not any(writable())


payload = json.loads(Path(sys.argv[1]).read_bytes())
config = json.loads(base64.b64decode(payload["config.json"], validate=True))
assert config["policy"]["uid"] == int(sys.argv[2])
assert config["policy"]["mode"] in ("ui", "books", "picker")
python = Path(config["python"]["path"])
assert python.is_absolute() and python.resolve(strict=True) == python
repair_python_framework(python, config["python"]["sha256"])
for directory in python.parents:
    info = directory.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
info = python.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1 and not info.st_mode & 0o022
with python.open("rb") as stream:
    assert hashlib.file_digest(stream, "sha256").hexdigest() == config["python"]["sha256"]
print(python)
DESKTOP_PY
    ) || refuse 'the desktop payload does not match the dedicated standard account or reviewed interpreter'
    desktop_digest=$(/usr/bin/shasum -a 256 "$media/desktop-service.json" | /usr/bin/awk '{print $1}')
    echo 'Installing the reviewed protected desktop service. No privacy permissions are granted.'
    "$desktop_python" -I -S "$media/install-desktop.py" install "$media/desktop-service.json" "$desktop_digest" ||
        refuse 'protected desktop installation refused; inspect this disposable candidate before retrying'
fi
# Rotate only after every other reviewed phase succeeds. A partial rotation
# cannot be resumed using the known password. Never store the replacement.
generation=$(/bin/cat "$media/qk-admin-setup-generation")
[[ $generation =~ ^[[:xdigit:]]{64}$ ]] || refuse 'invalid reviewed setup generation'
receipt="$agent_directory/qk-admin-rotation-v1"
[[ ! -e $receipt && ! -L $receipt ]] || refuse 'unexpected existing administrator rotation proof'
if [[ $autologin_setup == 1 ]]; then
    login_expected || refuse 'the reviewed automatic login setting could not be verified before administrator rotation'
fi
checkpoint rotating-admin
echo 'Rotating and verifying the disposable guest administrator password.'
# A desktop guest takes the password its owner's Mac generated and keeps.
if [[ $desktop_setup == 1 ]]; then
    rotation=$("$stage/rotate-admin" "$admin" kept < "$admin_password")
else
    rotation=$("$stage/rotate-admin" "$admin")
fi || refuse 'administrator password rotation or verification refused; restore a new candidate'
[[ $rotation == qk-admin-rotation-verified-v1 ]] || refuse 'administrator password rotation did not produce verified success; restore a new candidate'
temporary=$(/usr/bin/mktemp "$agent_directory/rotation.XXXXXXXX")
printf '%s\n' "$rotation" "$installer_digest" "$admin" "$generation" > "$temporary"
if [[ $autologin_setup == 1 ]]; then
    login_expected || refuse 'the reviewed automatic login setting could not be verified after administrator rotation'
    printf '%s\n' qk-admin-autologin-off-v1 >> "$temporary"
fi
/bin/chmod 0444 "$temporary"
/bin/ln "$temporary" "$receipt"
/bin/rm "$temporary"
[[ ! -L $receipt && $(/usr/bin/stat -f '%u:%g:%Lp:%l' "$receipt") == 0:0:444:1 ]] || refuse 'administrator rotation proof could not be protected'
checkpoint completed
note finished
echo 'Offline preparation completed; shutting down the disposable guest.'
/sbin/shutdown -h now
