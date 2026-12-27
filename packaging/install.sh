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
# The gateway is not root, and has to read the program: with the strict umask of a hardened host
# (027, 077) it could not. What is private has a mode of its own below.
umask 022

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

# Python 3.11 or later, with venv (python3-venv on Debian and Ubuntu). Where python3 is older, as on
# RHEL 9 and its rebuilds or on Ubuntu 22.04, one that is installed next to it will do.
python=""
for name in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
    if "$name" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        python=$name
        break
    fi
done
if [ -z "$python" ]; then
    die "Python 3.11 or later is needed (RHEL 9, Rocky, Alma: dnf install python3.12; Ubuntu 22.04: apt install python3.11-venv)"
fi
"$python" -c 'import venv, ensurepip' 2>/dev/null || die "the venv module is needed (Debian/Ubuntu: apt install $python-venv)"

missing=""
for program in smartctl hdparm; do
    command -v "$program" >/dev/null 2>&1 || missing="$missing $program"
done
if [ -n "$missing" ]; then
    say "warning: missing:$missing"
    say "  Debian/Ubuntu: apt install smartmontools hdparm lm-sensors"
    say "  Arch:          pacman -S smartmontools hdparm lm_sensors"
    say "  Fedora, RHEL:  dnf install smartmontools hdparm lm_sensors"
    say "  openSUSE:      zypper install smartmontools hdparm sensors"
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
# New folders each time, so an update never mixes old and new packages. The venv only keeps the
# Python packages of the distribution out. Ours are not in it but in lib: a venv has a folder of
# the Python it was made with, and after an upgrade of the distribution to a newer one the service
# would not start any more. They are all pure Python, so any version can use them.
rm -rf "$PREFIX/venv" "${PREFIX:?}/lib"
"$python" -m venv "$PREFIX/venv"
# Only what the tarball holds, nothing from PyPI: the dependencies at the versions and
# hashes of requirements.txt (pure Python wheels, nothing is built as root), then the
# program itself.
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check --no-index --target "$PREFIX/lib" \
    --find-links "$HERE/wheels" --require-hashes -r "$HERE/requirements.txt"
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check --no-index --target "$PREFIX/lib" \
    --no-deps --upgrade "$wheel"
# The commands of the packages, which would not find them from here. The service needs none: it
# starts the program by its name. (Two of them have one: without --upgrade pip warns about it.)
rm -rf "$PREFIX/lib/bin"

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
    if [ ! -f "$DATA/web/auth.json" ] && ! grep -q '^WEBUI_PASSWORD=.' "$ETC/env"; then
        say "The first visit asks for a setup code: journalctl -u hddfancontrol-webui | grep 'FIRST SETUP' | tail -n 1"
    fi
    # firewalld, on by default in Fedora Server, RHEL and openSUSE, keeps the other hosts out of a new port.
    if firewall-cmd --state >/dev/null 2>&1 && ! firewall-cmd --query-port="${port:-28462}/tcp" >/dev/null 2>&1; then
        say "The firewall of this host lets nobody else in. To open the page from another one:"
        say "  firewall-cmd --permanent --add-port=${port:-28462}/tcp && firewall-cmd --reload"
    fi
fi
# Two programs that write the same fans undo the work of each other: these are the ones that come as a service.
for other in fancontrol hddfancontrol coolercontrold fan2go thinkfan; do
    if systemctl is-active --quiet "$other.service"; then
        say "warning: the service $other is running, and it drives fans too. Only one program can drive a fan."
        say "  If the web UI is to drive them, turn it off: systemctl disable --now $other"
    fi
done
say "Settings: $ETC/env   Data: $DATA   Logs: journalctl -u hddfancontrol-webui"
