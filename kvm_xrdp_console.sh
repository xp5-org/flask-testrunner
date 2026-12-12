#!/bin/bash
# kvm_xrdp_console.sh -- make RDP logins on a KVM runner guest take over the
# EXISTING console desktop (lightdm autologin on :0, where the autostarted
# testrunner and its emulator windows live) instead of xrdp-sesman spawning
# a brand-new, independent Xorg session per client.
#
# Why this is needed on KVM but not in docker: in the docker image the only
# desktop IS an xrdp-sesman session (created by entrypoint.sh's priming
# login), so a later RDP login just reconnects to it. On a KVM guest the
# desktop is lightdm's real-VT session on :0 (visible over SPICE), which
# sesman did not create and cannot attach to -- every RDP login got its own
# fresh session instead (seen on xp5kvm13, 2026-11-06).
#
# How: x11vnc shares :0 on 127.0.0.1:5900 only (started from the session's
# own XFCE autostart, so it has the right DISPLAY/XAUTHORITY), and xrdp.ini
# gets a [Console] libvnc section listed FIRST plus autorun=Console, so the
# default RDP login lands on the live desktop. The stock [Xorg] entry stays
# in the login dropdown for anyone who wants a separate session.
# The VNC password is the guest login password (VNC truncates to 8 chars;
# xrdp truncates what you type the same way, so it still matches).
#
# Trade-offs of a VNC-backed RDP session: the view is the console's own
# resolution (no resize-to-client), and RDP audio redirection does not work
# on it (pipewire-module-xrdp only attaches to xorgxrdp sessions).
#
# Idempotent. Called by kvm_deploy_runners.py during template build; to fix
# an already-deployed clone, run on that guest:
#   sudo bash /testrunnerapp/kvm_xrdp_console.sh <user> '<guest password>'
# then log out of / reboot the console session once (or just start
# /usr/local/bin/console-vnc.sh from inside it) so x11vnc is running.
set -euo pipefail

GUSER="${1:?usage: $0 <user> <vnc/login password>}"
GPASS="${2:?usage: $0 <user> <vnc/login password>}"
GHOME="$(getent passwd "$GUSER" | cut -d: -f6)"
[ -n "$GHOME" ] || { echo "no such user: $GUSER" >&2; exit 1; }

if ! command -v x11vnc >/dev/null 2>&1; then
    apt-get install -y x11vnc
fi

# --- VNC password file (owned by the user, read by x11vnc as the user) ---
install -d -m 700 -o "$GUSER" -g "$GUSER" "$GHOME/.vnc"
x11vnc -storepasswd "$GPASS" "$GHOME/.vnc/passwd" >/dev/null
chown "$GUSER:$GUSER" "$GHOME/.vnc/passwd"
chmod 600 "$GHOME/.vnc/passwd"

# --- x11vnc launcher, only for the console display ---
# The same XFCE autostart dir is also read by an [Xorg] xrdp session (:10+),
# so bail out anywhere but :0 -- otherwise that session would try to grab
# port 5900 too. Respawn loop: x11vnc exits if :0 hiccups; RDP must not
# silently lose the console until the next reboot.
cat <<'VNCEOF' > /usr/local/bin/console-vnc.sh
#!/bin/bash
[ "${DISPLAY%.*}" = ":0" ] || exit 0
pgrep -u "$(id -u)" -f 'x11vnc .*-rfbport 5900' >/dev/null && exit 0
while true; do
    x11vnc -display :0 -localhost -rfbport 5900 -rfbauth "$HOME/.vnc/passwd" \
        -forever -shared -noxdamage -repeat -nowf -o "$HOME/.x11vnc.log"
    sleep 2
done
VNCEOF
chmod 755 /usr/local/bin/console-vnc.sh

install -d -o "$GUSER" -g "$GUSER" "$GHOME/.config" "$GHOME/.config/autostart"
cat <<'DESKEOF' > "$GHOME/.config/autostart/console-vnc.desktop"
[Desktop Entry]
Type=Application
Name=Console VNC (xrdp takeover)
Exec=/usr/local/bin/console-vnc.sh
X-GNOME-Autostart-enabled=true
DESKEOF
chown "$GUSER:$GUSER" "$GHOME/.config/autostart/console-vnc.desktop"

# --- xrdp.ini: [Console] first + autorun ---
python3 - /etc/xrdp/xrdp.ini <<'PYEOF'
import re, sys
path = sys.argv[1]
text = open(path).read()
console = (
    "[Console]\n"
    "name=Console (take over running desktop)\n"
    "lib=libvnc.so\n"
    "username=na\n"
    "password=ask\n"
    "ip=127.0.0.1\n"
    "port=5900\n"
    "\n"
)
# drop any previous copy so re-runs stay idempotent
text = re.sub(r"(?ms)^\[Console\]\n.*?(?=^\[|\Z)", "", text)
# insert before the first session section ([Xorg] in the packaged file)
m = re.search(r"(?m)^\[(?!Globals\]|Logging\]|LoggingPerLogger\]|Channels\])[^\]]+\]", text)
if not m:
    sys.exit("xrdp.ini: no session section found to insert [Console] before")
text = text[:m.start()] + console + text[m.start():]
# autorun=Console in [Globals]: clients that send credentials skip the
# login screen and land straight on the console
g = re.search(r"(?ms)^\[Globals\]\n(.*?)(?=^\[|\Z)", text)
body = re.sub(r"(?m)^autorun=.*\n?", "", g.group(1))
body = "autorun=Console\n" + body
text = text[:g.start(1)] + body + text[g.end(1):]
open(path, "w").write(text)
PYEOF

# restart xrdp only if it's already up (template build runs before first boot)
if systemctl is-active --quiet xrdp; then
    systemctl restart xrdp
fi
echo "kvm_xrdp_console: RDP default session -> console :0 via x11vnc on 127.0.0.1:5900"
