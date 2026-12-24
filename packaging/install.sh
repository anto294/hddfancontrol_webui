#!/bin/sh
# Install, update or remove hddfancontrol-webui on a Linux host with systemd.
#
#   sudo ./install.sh              install or update, then start the service
#   sudo ./install.sh --no-start   install or update without starting it
#   sudo ./install.sh --uninstall  remove the program, keep settings, history and the user
#   sudo ./install.sh --purge      remove everything, settings, history and the user too
#
# Run it from the extracted release tarball.
set -eu

PREFIX=/opt/hddfancontrol-webui
ETC=/etc/hddfancontrol-webui
DATA=/var/lib/hddfancontrol-webui
UNIT=/etc/systemd/system/hddfancontrol-webui.service
HERE=$(cd "$(dirname "$0")" && pwd)

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo $0 $*)"
command -v systemctl >/dev/null 2>&1 || die "systemd is needed"

uninstall() {
    systemctl disable --now hddfancontrol-webui.service 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    rm -rf "$PREFIX"
    say "Removed $PREFIX and the service."
}

case "${1:-}" in
    --uninstall)
        uninstall
        # The user stays with the files it owns ($DATA/web): removed, they would belong
        # to an orphan UID that a system account made later could receive.
        say "Settings and history are kept in $ETC and $DATA, with the user hddfancontrol-webui."
        exit 0
        ;;
    --purge)
        uninstall
        rm -rf "$ETC" "$DATA"
        userdel hddfancontrol-webui 2>/dev/null || true
        say "Removed $ETC, $DATA and the user hddfancontrol-webui."
        exit 0
        ;;
    "" | --no-start) ;;
    *) die "unknown option: $1" ;;
esac

# Python 3.11 or later, with venv (python3-venv on Debian and Ubuntu).
command -v python3 >/dev/null 2>&1 || die "python3 is needed"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or later is needed"
python3 -c 'import venv, ensurepip' 2>/dev/null || die "the venv module is needed (Debian/Ubuntu: apt install python3-venv)"

missing=""
for program in smartctl hdparm; do
    command -v "$program" >/dev/null 2>&1 || missing="$missing $program"
done
if [ -n "$missing" ]; then
    say "warning: missing:$missing"
    say "  Debian/Ubuntu: apt install smartmontools hdparm lm-sensors"
    say "  Arch:          pacman -S smartmontools hdparm lm_sensors"
    say "  Fedora:        dnf install smartmontools hdparm lm_sensors"
fi

wheel=$(find "$HERE" -maxdepth 1 -name "hddfancontrol_webui-*.whl" | head -n 1)
[ -n "$wheel" ] || die "no wheel next to install.sh: run it from the extracted release"
if [ ! -f "$HERE/requirements.txt" ] || [ ! -d "$HERE/wheels" ]; then
    die "no requirements.txt and wheels/ next to install.sh: run it from the extracted release"
fi

# The gateway (the part the network reaches) runs as this user, not root.
if ! getent passwd hddfancontrol-webui >/dev/null; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin hddfancontrol-webui \
        || die "cannot create the user hddfancontrol-webui, which the web server runs as"
fi
running=false
systemctl is-active --quiet hddfancontrol-webui.service && running=true
$running && systemctl stop hddfancontrol-webui.service

install -d -m 0755 "$PREFIX/bin"
install -m 0755 "$HERE"/bin/hddfancontrol "$HERE"/bin/hd-idle "$HERE"/bin/sdparm "$PREFIX/bin/"
# A new venv each time, so an update never mixes old and new packages.
rm -rf "$PREFIX/venv"
python3 -m venv "$PREFIX/venv"
# Only what the tarball holds, nothing from PyPI: the dependencies at the versions and
# hashes of requirements.txt (pure Python wheels, nothing is built as root), then the
# program itself.
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check --no-index \
    --find-links "$HERE/wheels" --require-hashes -r "$HERE/requirements.txt"
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check --no-index --no-deps "$wheel"

install -d -m 0755 "$ETC"
[ -f "$ETC/env" ] || install -m 0600 "$HERE/env.example" "$ETC/env"
install -m 0644 "$HERE/hddfancontrol-webui.service" "$UNIT"
systemctl daemon-reload
systemctl enable hddfancontrol-webui.service >/dev/null

if [ "${1:-}" = "--no-start" ]; then
    say "Installed. Start it with: systemctl start hddfancontrol-webui"
else
    systemctl restart hddfancontrol-webui.service
    port=$(sed -n 's/^WEBUI_PORT=//p' "$ETC/env" | tail -n 1)
    # HTTPS is on unless ENABLE_TLS turns it off.
    case $(sed -n 's/^ENABLE_TLS=//p' "$ETC/env" | tail -n 1 | tr '[:upper:]' '[:lower:]') in
        "" | 1 | true | yes | on) scheme=https ;;
        *) scheme=http ;;
    esac
    say "Installed and started: $scheme://$(uname -n):${port:-28462}"
fi
say "Settings: $ETC/env   Data: $DATA   Logs: journalctl -u hddfancontrol-webui"
