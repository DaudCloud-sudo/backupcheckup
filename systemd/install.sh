#!/usr/bin/env bash
# Install backupcheckup for scheduled drills (run as root, idempotent).
#   - system user/group 'backupcheckup' (no login)
#   - Python venv in /opt/backupcheckup
#   - systemd units backupcheckup@.service / .timer
#   - config directory /etc/backupcheckup (root:backupcheckup, 0750)
# Usage: sudo ./systemd/install.sh [PACKAGE]
#   PACKAGE defaults to the repository this script lives in; a wheel path or URL also works.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "install.sh: run as root (sudo)" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
package=${1:-"$here/.."}
prefix=/opt/backupcheckup
confdir=/etc/backupcheckup

command -v restic >/dev/null || echo "warning: restic not found on PATH; install it before running drills" >&2

if ! getent group backupcheckup >/dev/null; then
  groupadd --system backupcheckup
fi
if ! getent passwd backupcheckup >/dev/null; then
  useradd --system --gid backupcheckup --home-dir /var/lib/backupcheckup \
    --no-create-home --shell /sbin/nologin --comment "Recovery drills" backupcheckup
fi

[ -x "$prefix/bin/python" ] || python3 -m venv "$prefix"
"$prefix/bin/python" -m pip install --quiet --upgrade "$package"

install -d -m 0750 -o root -g backupcheckup "$confdir"
install -m 0644 "$here/backupcheckup@.service" "$here/backupcheckup@.timer" /etc/systemd/system/
[ -e "$confdir/example.env" ] || install -m 0640 -o root -g backupcheckup "$here/example.env" "$confdir/example.env"

if [ -d /run/systemd/system ]; then
  systemctl daemon-reload
fi

cat <<EOF
Installed $("$prefix/bin/backupcheckup" --version).

Next, for each system to protect (example name: app):
  1. $prefix/bin/backupcheckup create-manifest --source /srv/app \\
       --fixture-version \$(date +%F) -o $confdir/app.manifest.json <required files...>
  2. cp $confdir/example.env $confdir/app.env   # then edit; keep it 0640 root:backupcheckup
  3. chgrp backupcheckup $confdir/app.manifest.json <restic password file>
     chmod 0640 $confdir/app.manifest.json <restic password file>
     A local repository also needs group read access (chgrp -R backupcheckup + chmod -R g+rX)
     and every parent directory must be searchable: restic init creates its parent as 0700.
  4. systemctl start backupcheckup@app.service    # first drill now; check: journalctl -u backupcheckup@app
  5. systemctl enable --now backupcheckup@app.timer
EOF
