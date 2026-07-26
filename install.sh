#!/usr/bin/env bash
#
# mouse_trap installer -- the single batched privileged step (design §13).
#
# Nothing in the build or test process needs sudo; everything that does is
# here.  Idempotent and re-runnable: it never overwrites an existing config,
# always backs up kglobalshortcutsrc, and verifies P7 (the control-socket
# group) loudly because a mismatch makes the Pause key silently do nothing.
#
# Usage:  sudo ./install.sh            (as the desktop user: sudo -E, or let
#                                       it read SUDO_USER, which it does)
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --update refreshes ONLY the program and restarts the service.  Use it when
# iterating on the code: it never touches the config, the systemd unit, or the
# global shortcut, so there is nothing to re-verify afterwards.
UPDATE_ONLY=0
case "${1:-}" in
    --update) UPDATE_ONLY=1 ;;
    "") ;;
    *) echo "usage: $0 [--update]"; exit 2 ;;
esac

BIN=/usr/local/bin/mouse_trap
LIBDIR=/usr/local/lib/mouse_trap
DOCDIR=/usr/local/share/mouse_trap
CONF=/etc/mouse_trap.conf
UNIT=/etc/systemd/system/mouse_trap.service
LOGDIR=/var/log/mouse_trap

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
info()  { printf '  %s\n' "$*"; }
step()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
    red "install.sh must run as root:  sudo $0"
    exit 1
fi

# The desktop user owns the .desktop file and the shortcut, not root.
DESKTOP_USER="${SUDO_USER:-}"
if [[ -z "$DESKTOP_USER" || "$DESKTOP_USER" == "root" ]]; then
    DESKTOP_USER="$(getent passwd 1000 | cut -d: -f1 || true)"
fi
if [[ -z "$DESKTOP_USER" ]]; then
    red "cannot determine the desktop user (set SUDO_USER or create uid 1000)"
    exit 1
fi
DESKTOP_HOME="$(getent passwd "$DESKTOP_USER" | cut -d: -f6)"
DESKTOP_GROUP="$(id -gn "$DESKTOP_USER")"
info "desktop user: $DESKTOP_USER (group $DESKTOP_GROUP, home $DESKTOP_HOME)"

# ---------------------------------------------------------------------------
# An existing /etc/mouse_trap.conf is never overwritten, which means sections
# added by later versions would otherwise never appear in it -- leaving new
# features with nowhere to be configured and no sign that anything is missing.
# Append any whole section the shipped config has and the installed one lacks.
# Existing keys and values are never touched.
sync_config_sections() {
    local shipped="$1" installed="$2"
    python3 - "$shipped" "$installed" <<'PY'
import re, sys

shipped, installed = sys.argv[1], sys.argv[2]
text = open(shipped).read()
current = open(installed).read()

blocks, name, buf = {}, None, []
for line in text.splitlines(keepends=True):
    header = re.match(r"^\[([^\]]+)\]", line)
    if header:
        if name:
            blocks[name] = "".join(buf)
        name, buf = header.group(1), [line]
    elif name:
        buf.append(line)
if name:
    blocks[name] = "".join(buf)

missing = [n for n in blocks if not re.search(r"^\[%s\]" % re.escape(n),
                                              current, re.M)]
if not missing:
    sys.exit(0)
with open(installed, "a") as handle:
    for n in missing:
        handle.write("\n" + blocks[n].rstrip() + "\n")
print(" ".join(missing))
PY
}

# ---------------------------------------------------------------------------
install_package() {
    install -d -m 0755 "$LIBDIR" "$DOCDIR"
    rm -rf "${LIBDIR:?}/mouse_trap"
    cp -r "$SRC_DIR/src/mouse_trap" "$LIBDIR/mouse_trap"
    find "$LIBDIR/mouse_trap" -type d -exec chmod 0755 {} +
    find "$LIBDIR/mouse_trap" -type f -exec chmod 0644 {} +
    find "$LIBDIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
    install -m 0755 "$SRC_DIR/packaging/mouse_trap" "$BIN"
    for doc in README.md DOCUMENTATION.md PLACEHOLDERS.md; do
        [[ -f "$SRC_DIR/$doc" ]] && install -m 0644 "$SRC_DIR/$doc" "$DOCDIR/"
    done
    return 0
}

if [[ $UPDATE_ONLY -eq 1 ]]; then
    step "Updating the program only"
    OLD_VERSION="$("$BIN" --version 2>/dev/null || echo "not installed")"
    install_package
    info "was: $OLD_VERSION"
    info "now: $("$BIN" --version)"
    if [[ -f "$CONF" ]]; then
        SHIPPED="$(mktemp)"; trap 'rm -f "$SHIPPED"' EXIT
        sed "s/@DESKTOP_GROUP@/$(id -gn "$DESKTOP_USER")/" \
            "$SRC_DIR/packaging/mouse_trap.conf" > "$SHIPPED"
        ADDED="$(sync_config_sections "$SHIPPED" "$CONF")"
        if [[ -n "$ADDED" ]]; then
            green "  added new config section(s) to $CONF: $ADDED"
            info  "  (defaults only -- nothing existing was changed)"
        fi
    fi
    if systemctl is-enabled --quiet mouse_trap.service 2>/dev/null; then
        systemctl restart mouse_trap.service
        info "restarted mouse_trap.service"
    else
        info "mouse_trap.service is not enabled; run '$0' without --update first"
    fi
    green "
Done.  Config, systemd unit and the Pause binding were not touched."
    exit 0
fi

step "1/9  Installing the package and launcher"
install_package
info "installed $BIN and $LIBDIR/mouse_trap"
info "version: $("$BIN" --version)"

# ---------------------------------------------------------------------------
step "2/9  Installing the config (never overwriting an existing one)"
NEWCONF="$(mktemp)"
trap 'rm -f "$NEWCONF"' EXIT
sed "s/@DESKTOP_GROUP@/$DESKTOP_GROUP/" "$SRC_DIR/packaging/mouse_trap.conf" > "$NEWCONF"
if [[ -f "$CONF" ]]; then
    if diff -q "$CONF" "$NEWCONF" >/dev/null 2>&1; then
        info "$CONF is already current"
    else
        install -m 0644 "$NEWCONF" "$CONF.new"
        red   "  $CONF exists and differs -- wrote $CONF.new instead."
        info  "  Differences (existing -> shipped):"
        diff -u "$CONF" "$CONF.new" | sed 's/^/    /' || true
    fi
else
    install -m 0644 "$NEWCONF" "$CONF"
    info "installed $CONF"
fi

# ---------------------------------------------------------------------------
step "3/9  Creating output directories"
install -d -m 0755 "$LOGDIR" "$LOGDIR/captures"
info "$LOGDIR and $LOGDIR/captures ready"

# ---------------------------------------------------------------------------
step "4/9  Installing the systemd unit"
install -m 0644 "$SRC_DIR/packaging/mouse_trap.service" "$UNIT"
info "installed $UNIT (Type=simple, Nice=0, Restart=always)"

# ---------------------------------------------------------------------------
step "5/9  Installing the trigger .desktop entry (owned by $DESKTOP_USER)"
APPS_DIR="$DESKTOP_HOME/.local/share/applications"
install -d -o "$DESKTOP_USER" -g "$DESKTOP_GROUP" -m 0755 "$APPS_DIR"
install -o "$DESKTOP_USER" -g "$DESKTOP_GROUP" -m 0644 \
        "$SRC_DIR/packaging/mouse_trap-trigger.desktop" \
        "$APPS_DIR/mouse_trap-trigger.desktop"
info "installed $APPS_DIR/mouse_trap-trigger.desktop"

# ---------------------------------------------------------------------------
step "6/9  Binding Pause/Break to the trigger (D12)"
SHORTCUTS="$DESKTOP_HOME/.config/kglobalshortcutsrc"
if [[ -f "$SHORTCUTS" ]]; then
    BACKUP="$SHORTCUTS.mouse_trap-backup.$(date +%Y%m%d-%H%M%S)"
    cp -a "$SHORTCUTS" "$BACKUP"
    info "backed up $SHORTCUTS -> $BACKUP"
else
    install -o "$DESKTOP_USER" -g "$DESKTOP_GROUP" -m 0644 /dev/null "$SHORTCUTS"
    info "created $SHORTCUTS"
fi

if grep -q '^\[services\]\[mouse_trap-trigger\.desktop\]' "$SHORTCUTS"; then
    info "Pause binding already present, leaving it alone"
else
    cat >> "$SHORTCUTS" <<'SHORTCUT'

[services][mouse_trap-trigger.desktop]
_k_friendly_name=mouse_trap trigger
_launch=Pause,none,mouse_trap trigger
SHORTCUT
    chown "$DESKTOP_USER:$DESKTOP_GROUP" "$SHORTCUTS"
    info "added [services][mouse_trap-trigger.desktop] with _launch=Pause"
    info ""
    info "IMPORTANT -- this does NOT take effect until you act (P8):"
    info "  On Plasma 6 Wayland the global-shortcut server lives inside KWin,"
    info "  and KWin reads kglobalshortcutsrc only at startup.  There is no"
    info "  safe way to reload it live, so either:"
    info "    (a) log out and back in, or"
    info "    (b) bind it by hand, which works immediately:"
    info "        System Settings -> Keyboard -> Shortcuts -> Add Command"
    info "        Command: /usr/local/bin/mouse_trap trigger"
    info "        Shortcut: Pause"
    info "  Verify either way with:  mouse_trap check"
fi

# ---------------------------------------------------------------------------
step "7/9  Verifying P7: control socket group"
CONF_GROUP="$(sed -n 's/^[[:space:]]*socket_group[[:space:]]*=[[:space:]]*\([^;#[:space:]]*\).*/\1/p' \
              "$CONF" | tail -n1)"
CONF_GROUP="${CONF_GROUP:-$DESKTOP_GROUP}"
if [[ "$CONF_GROUP" == "@DESKTOP_GROUP@" ]]; then
    red "  $CONF still contains the @DESKTOP_GROUP@ placeholder -- it was"
    red "  copied by hand rather than installed.  Replace it with:"
    red "      socket_group = $DESKTOP_GROUP"
    exit 1
fi
if [[ "$CONF_GROUP" != "$DESKTOP_GROUP" ]]; then
    red "  MISMATCH: $CONF has socket_group = '$CONF_GROUP' but $DESKTOP_USER's"
    red "            primary group is '$DESKTOP_GROUP'."
    red "            The Pause key would silently do nothing (P7)."
    red "            Fix $CONF, then re-run this script."
    exit 1
fi
if ! getent group "$CONF_GROUP" >/dev/null; then
    red "  Group '$CONF_GROUP' does not exist.  Fix $CONF and re-run."
    exit 1
fi
green "  socket_group = $CONF_GROUP matches $DESKTOP_USER's primary group"

# ---------------------------------------------------------------------------
step "8/9  Checking the evdev device"
DEV_PATH="$(sed -n 's/^[[:space:]]*path[[:space:]]*=[[:space:]]*\([^;#[:space:]]*\).*/\1/p' \
            "$CONF" | head -n1)"
DEV_PATH="${DEV_PATH:-/dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse}"
if [[ -e "$DEV_PATH" ]]; then
    green "  $DEV_PATH -> $(readlink -f "$DEV_PATH")"
else
    red "  $DEV_PATH is absent right now."
    info "  The daemon starts anyway and waits for it (§6.9), but check that"
    info "  the receiver is plugged in and the path in $CONF is correct."
fi

# ---------------------------------------------------------------------------
step "9/9  Enabling the service"
systemctl daemon-reload
systemctl enable --now mouse_trap.service
sleep 1
systemctl --no-pager --lines=0 status mouse_trap.service || true

# ---------------------------------------------------------------------------
cat <<EOF

$(green "mouse_trap is installed and running.")

$(green "HOW TO USE IT -- there is no waiting period:")

    1. When the cursor jumps, press Pause/Break.
    2. Run:  mouse_trap check

That prints a verdict -- whether the kernel actually received the jump --
plus the path to a small JSON digest you can paste into an LLM.  It needs no
calibration: each capture is compared against the ordinary motion recorded in
that same capture, seconds earlier.

Check it works now, without waiting for a real jump:

    mouse_trap trigger "test capture"    # should print OK <capture-id>
    sleep 3
    mouse_trap check                     # should report NO DATA or SOFTWARE
                                         # (nothing jumped -- that is correct)

If \`mouse_trap trigger\` works but the Pause key does not, the shortcut has
not been picked up yet.  As $DESKTOP_USER (not root):

    systemctl --user restart plasma-kglobalaccel.service

or log out and back in.

Other useful commands:

    mouse_trap show          # the same capture in full detail, with a timeline
    mouse_trap list          # every capture, newest first
    mouse_trap status        # state, coverage %, counters
    systemctl status mouse_trap.service

Worth doing once:

    sudo mouse_trap calibrate             # resolves PLACEHOLDER P1
    sudo mouse_trap scan                  # during a game: validates P2

Optional, later: if you also want jumps caught when you do not react in time,
leave it running for a few days, then \`mouse_trap report\` prints a
[threshold] block to paste into $CONF (also set [capture] mode = watch, then
\`mouse_trap reload\`).  Everything above works without this.

Independent of this tool (design §2.3): move the Lightspeed receiver out of
the dock into a direct motherboard USB2 port.  If the jumps stop, the RF
hypothesis is confirmed.

To remove everything:  sudo ./uninstall.sh
EOF
