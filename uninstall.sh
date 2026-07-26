#!/usr/bin/env bash
#
# Reverses install.sh (design §13).  Idempotent: safe to run twice, safe to
# run when only part of the install succeeded.
#
# Captures and the histogram are NOT deleted by default -- they are the whole
# point of the exercise.  Pass --purge-data to remove them too.
set -euo pipefail

BIN=/usr/local/bin/mouse_trap
LIBDIR=/usr/local/lib/mouse_trap
DOCDIR=/usr/local/share/mouse_trap
CONF=/etc/mouse_trap.conf
UNIT=/etc/systemd/system/mouse_trap.service
LOGDIR=/var/log/mouse_trap

PURGE=0
[[ "${1:-}" == "--purge-data" ]] && PURGE=1

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '  %s\n' "$*"; }
step()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
    red "uninstall.sh must run as root:  sudo $0"
    exit 1
fi

DESKTOP_USER="${SUDO_USER:-}"
if [[ -z "$DESKTOP_USER" || "$DESKTOP_USER" == "root" ]]; then
    DESKTOP_USER="$(getent passwd 1000 | cut -d: -f1 || true)"
fi
DESKTOP_HOME="$(getent passwd "$DESKTOP_USER" | cut -d: -f6 || true)"

step "1/5  Stopping and disabling the service"
systemctl disable --now mouse_trap.service 2>/dev/null || true
rm -f "$UNIT"
systemctl daemon-reload
rm -rf /run/mouse_trap
info "service stopped and unit removed"

step "2/5  Restoring the Pause binding"
if [[ -n "$DESKTOP_HOME" ]]; then
    SHORTCUTS="$DESKTOP_HOME/.config/kglobalshortcutsrc"
    BACKUP="$(ls -1t "$SHORTCUTS".mouse_trap-backup.* 2>/dev/null | head -n1 || true)"
    if [[ -n "$BACKUP" ]]; then
        cp -a "$BACKUP" "$SHORTCUTS"
        info "restored $SHORTCUTS from $BACKUP"
    elif [[ -f "$SHORTCUTS" ]]; then
        # No backup (the file did not exist before): strip our section only.
        python3 - "$SHORTCUTS" <<'PY'
import sys
path = sys.argv[1]
with open(path) as handle:
    lines = handle.readlines()
out, skipping = [], False
for line in lines:
    if line.startswith("[services][mouse_trap-trigger.desktop]"):
        skipping = True
        continue
    if skipping:
        if line.startswith("["):
            skipping = False
        else:
            continue
    out.append(line)
with open(path, "w") as handle:
    handle.writelines(out)
PY
        info "removed the mouse_trap section from $SHORTCUTS"
    fi
    rm -f "$DESKTOP_HOME/.local/share/applications/mouse_trap-trigger.desktop"
    info "removed the trigger .desktop entry"
fi

step "3/5  Removing the program"
rm -f "$BIN"
rm -rf "$LIBDIR" "$DOCDIR"
info "removed $BIN, $LIBDIR, $DOCDIR"

step "4/5  Removing the config"
rm -f "$CONF" "$CONF.new"
info "removed $CONF"

step "5/5  Data"
if [[ $PURGE -eq 1 ]]; then
    rm -rf "$LOGDIR"
    info "removed $LOGDIR (captures and histogram)"
else
    info "kept $LOGDIR -- captures and histogram.json are the diagnostic"
    info "output.  Run '$0 --purge-data' to delete them."
fi

green "
mouse_trap removed.  Log out and back in (or restart kglobalaccel) for the
Pause key to be released."
