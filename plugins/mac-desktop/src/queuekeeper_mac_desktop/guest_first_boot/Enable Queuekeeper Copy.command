#!/bin/bash
# This optional companion is local to the attended guest and runs unprivileged.
set -euo pipefail
media='/Volumes/My Shared Files/bootstrap'
copy="$media/qk-guest-copy"
if [[ $# != 0 || $0 != "$media/Enable Queuekeeper Copy.command" ||
      $(/usr/bin/id -u) == 0 || $(/usr/bin/id -un) != qk-admin ||
      $(/usr/sbin/sysctl -n hw.model) != VirtualMac* || ! -f "$copy" || -L "$copy" ]]; then
    echo 'Refused: open the approved copy companion in the disposable guest administrator account.' >&2
    exit 2
fi
cd "$media"
/usr/bin/shasum -a 256 -c <<'CHECKSUM'
@@COPY_SHA256@@  qk-guest-copy
CHECKSUM
/usr/bin/codesign --verify --strict "$copy"
exec "$copy"
