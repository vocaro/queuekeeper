#!/bin/bash
# Double-click only from Finder inside the dedicated, disconnected guest.
set -euo pipefail
media='/Volumes/My Shared Files/bootstrap'
installer="$media/install-cli.sh"
if [[ $# != 0 || $0 != "$media/Install Queuekeeper CLI.command" ||
      $(/usr/bin/id -u) == 0 || $(/usr/bin/id -un) != qk-admin ||
      $(/usr/sbin/sysctl -n hw.model) != VirtualMac* ||
      ! -f "$installer" || -L "$installer" ]]; then
    echo 'Refused: open the approved launcher as qk-admin inside the disposable guest.' >&2
    exit 2
fi
cd "$media"
/usr/bin/shasum -a 256 -c <<'CHECKSUM'
@@INSTALLER_SHA256@@  install-cli.sh
CHECKSUM
# Tell the setup window, which opened this by typing blind, that it can stop.
status='/Volumes/My Shared Files/status'
if [[ -d $status && ! -L $status ]]; then printf '%s\n' "$$.$RANDOM" > "$status/launched" || true; fi
# The setup password is disposable, public and replaced by the installer. If it
# no longer works, sudo below asks as usual.
printf '%s\n' '@@SETUP_PASSWORD@@' | /usr/bin/sudo -S -p '' -v 2>/dev/null || true
exec /usr/bin/sudo /bin/bash "$installer"
