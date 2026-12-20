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
exec /usr/bin/sudo /bin/bash "$installer"
