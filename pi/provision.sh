#!/usr/bin/env bash
# Runs as root inside the Raspberry Pi OS image, under ARM emulation (see
# build-image.sh): installs the client and makes the Pi boot straight into it.
# In two phases, with the cross build (cross-build.sh) between them:
#   provision.sh packages   the packages the build and the client need, and the client's Python packages
#   provision.sh finish     the rest: ROM, kiosk setup, smoke test
set -euo pipefail

trap 'echo "provision.sh: failed at line $LINENO" >&2' ERR

phase=${1:-}
[ "$phase" = packages ] || [ "$phase" = finish ] || { echo "Usage: $0 packages|finish" >&2; exit 2; }

UV_VERSION=0.11.28
# Only for the build: the sysroot the cross-compiler compiles against (headers,
# libc6-dev), the preprocessor for mGBA's bindings and what makes the virtualenvs.
# The finish phase removes them again.
BUILD_PACKAGES="cpp libc6-dev python3-dev python3-venv libpng-dev zlib1g-dev libssl-dev"
INITRAMFS_BUILD_CONF=/etc/initramfs-tools/conf.d/zz-dpp-build
work=/tmp/work
export DEBIAN_FRONTEND=noninteractive

# This is not a running system: package installation must not start services.
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod +x /usr/sbin/policy-rc.d
trap 'rm -f /usr/sbin/policy-rc.d' EXIT

if [ "$phase" = packages ]; then
    echo "== Applying updates"
    # A kernel update rebuilds the initramfs. Raspberry Pi OS includes only the drivers of the root
    # filesystem's device (MODULES=dep), which mkinitramfs cannot work out here, where that device is the
    # build's loop device. Until the finish phase, take the common ones instead.
    echo "MODULES=most" > "$INITRAMFS_BUILD_CONF"
    apt-get update -qq
    # Keep the image's own version of a configuration file when an update brings a new one.
    apt-get full-upgrade -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
        > /tmp/upgrade.log 2>&1 || { tail -40 /tmp/upgrade.log; exit 1; }
    echo "== Installing packages"
    # btop: to see what the Pi is busy with, over SSH.
    apt-get install -y -qq --no-install-recommends \
        btop $BUILD_PACKAGES \
        xserver-xorg-core xserver-xorg-input-libinput xinit x11-xserver-utils xauth xvfb \
        libgl1 libgl1-mesa-dri libegl1 libgles2 \
        libx11-6 libxext6 libxrandr2 libxcursor1 libxi6 libxinerama1 libxss1 libxxf86vm1 libxkbcommon0 \
        >/dev/null

    echo "== Installing the client's Python packages"
    python3 -m venv /opt/uv
    /opt/uv/bin/pip install --quiet "uv==$UV_VERSION"
    cd /opt/dpp
    # Use the system's Python, whose headers python3-dev provides, for the mGBA bindings.
    UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR=/tmp/uv-cache UV_LINK_MODE=copy /opt/uv/bin/uv sync --frozen --quiet
    exit 0
fi

# mGBA and baresip are compiled in between, on the build machine (cross-build.sh).
cd /opt/dpp
rm -f "$INITRAMFS_BUILD_CONF"   # updates on the Pi itself use Raspberry Pi OS's own setting again
install -m 644 "$work/rom.gba" /opt/dpp/pokemon-firered.gba
.venv/bin/python -m compileall -q dpp

echo "== Setting up the kiosk"
# The game runs as its own unprivileged user, logged in automatically on the
# first console; the login starts X with the client as its only program.
useradd --create-home --shell /bin/bash --groups video,render,input,audio dpp
install -d -o dpp -g dpp /var/lib/dpp
if [ -f "$work/start.state.z" ]; then
    install -o dpp -g dpp -m 644 "$work/start.state.z" /var/lib/dpp/start.state.z
fi
install -d /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@tty1.service.d/dpp-autologin.conf <<'UNIT'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin dpp --noclear %I $TERM
# When the client exits, the login ends and this brings it back.
RestartSec=3
UNIT
cat > /home/dpp/.bash_profile <<'PROFILE'
# Start the game on the console this user is logged in on automatically.
# Its output goes to the journal: journalctl -t dpp-client
if [ -z "${DISPLAY:-}" ] && [ "$(tty)" = /dev/tty1 ]; then
    trap '' INT
    exec systemd-cat --identifier=dpp-client startx /opt/dpp/pi/run-client.sh -- -nocursor
fi
PROFILE
chown dpp:dpp /home/dpp/.bash_profile
# The Pi has separate graphics devices for 3D and for the display; X must use the display one.
install -d /etc/X11/xorg.conf.d
cat > /etc/X11/xorg.conf.d/99-vc4.conf <<'XORG'
Section "OutputClass"
    Identifier "vc4"
    MatchDriver "vc4"
    Driver "modesetting"
    Option "PrimaryGPU" "true"
EndSection
XORG

# Raspberry Pi OS would otherwise ask for a user name on the first boot. Masked,
# not disabled: on its first boot systemd enables every service that is not.
systemctl mask --quiet userconfig.service
systemctl enable --quiet getty@tty1.service

hostname=$(cat "$work/hostname")
echo "$hostname" > /etc/hostname
sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$hostname/" /etc/hosts
# cloud-init runs on the first boot and must leave the host name alone.
echo "preserve_hostname: true" > /etc/cloud/cloud.cfg.d/99_dpp.cfg

if [ -f "$work/authorized_keys" ]; then
    echo "== Enabling SSH for root with the given key"
    install -d -m 700 /root/.ssh
    install -m 600 "$work/authorized_keys" /root/.ssh/authorized_keys
    rm -f /etc/ssh/sshd_config.d/rename_user.conf
    printf 'PasswordAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/dpp.conf
    systemctl enable --quiet ssh.service
    echo "disable_root: false" >> /etc/cloud/cloud.cfg.d/99_dpp.cfg  # or cloud-init may block root's key
fi

echo "== Removing what only the build needed"
# Of mGBA and baresip, the client runs libmgba, its bindings and the baresip binary.
vendor=/opt/dpp/vendor
find $vendor -mindepth 1 -maxdepth 1 ! -name mgba-build ! -name baresip-build -exec rm -rf {} +
find $vendor/mgba-build -mindepth 1 -maxdepth 1 ! -name 'libmgba.so*' ! -name python -exec rm -rf {} +
find $vendor/mgba-build/python -mindepth 1 -maxdepth 1 ! -name lib -exec rm -rf {} +
find $vendor/baresip-build -mindepth 1 -maxdepth 1 ! -name baresip -exec rm -rf {} +
rm -rf /opt/uv
# The libraries the compiled parts link stay, although the -dev packages that brought them go.
owner() {  # the package a library file belongs to, if any; merged /usr means it may be listed under either path
    local file found
    for file in "$1" "$(realpath "$1")" "${1#/usr}" "/usr$1"; do
        if found=$(dpkg -S "$file" 2>/dev/null); then
            echo "${found%%:*}"
            return 0
        fi
    done
    return 0   # not from a package, e.g. one that a Python wheel brings along
}
libraries=$( { ldd $vendor/mgba-build/libmgba.so $vendor/mgba-build/python/lib/mgba/_pylib*.so $vendor/baresip-build/baresip
               find /opt/dpp/.venv -name '*.so*' -type f -exec ldd {} + 2>/dev/null || true; } |
             awk '$2 == "=>" && $3 ~ /^\// {print $3}' | sort -u)
runtime=$(for library in $libraries; do owner "$library"; done | sort -u)
apt-mark manual $runtime >/dev/null
echo "Kept for the client:" $runtime
apt-get purge -y -qq --autoremove $BUILD_PACKAGES >/dev/null
baresip=$($vendor/baresip-build/baresip -h 2>&1 || true)   # -h exits non-zero
[[ $baresip == "baresip v"* ]] || { echo "baresip no longer runs: $baresip" >&2; exit 1; }

echo "== Smoke test: the client in a virtual X display, as the kiosk user"
install -d -o dpp -g dpp /tmp/smoke
state_arg=()
[ -f /var/lib/dpp/start.state.z ] && state_arg=(--state /var/lib/dpp/start.state.z)
runuser -u dpp -- env SDL_VIDEODRIVER=x11 SDL_AUDIODRIVER=dummy \
    xvfb-run --server-args="-screen 0 1920x1080x24" \
    .venv/bin/python -m dpp --fullscreen --data /tmp/smoke "${state_arg[@]}" --frames 120 --screenshot /tmp/smoke/smoke-test.png
test -s /tmp/smoke/smoke-test.png
cp /tmp/smoke/smoke-test.png "$work/smoke-test.png"

apt-get clean
rm -rf /var/lib/apt/lists/*
echo "== Done"
