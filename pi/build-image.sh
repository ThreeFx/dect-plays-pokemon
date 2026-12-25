#!/usr/bin/env bash
# Runs as root on the build machine, in a mount namespace of its own (see
# scripts/make_pi_image.sh): makes room in the image, mounts it and installs the
# client: provision.sh inside it under ARM emulation, with mGBA and baresip
# cross-compiled on the build machine in between (cross-build.sh).
#
#   build-image.sh IMAGE WORK CACHE
#     IMAGE  the image file, changed in place
#     WORK   the files to install (see make_pi_image.sh)
#     CACHE  where the smoke test's screenshot goes
set -euo pipefail

EXTRA_SPACE=3G  # room for the build; the image is shrunk to what it holds afterwards

image=$1 work=$2 cache=$3
# The build machine's locale may not exist in the image; this one always does.
export LC_ALL=C.UTF-8
here=$(cd "$(dirname "$0")" && pwd)

truncate --size +$EXTRA_SPACE "$image"
parted --script "$image" resizepart 2 100%

target=$(mktemp -d /tmp/dpp-image.XXXXXX)
loop=$(losetup --find --show --partscan "$image")
cleanup() {
    umount --recursive "$target" 2>/dev/null || true
    losetup --detach "$loop" 2>/dev/null || true
    rmdir "$target" 2>/dev/null || true
}
trap cleanup EXIT
for _ in $(seq 50); do [ -b "${loop}p2" ] && break; sleep 0.1; done

e2fsck -f -p "${loop}p2" >/dev/null || [ $? -le 1 ]  # 1 means "errors corrected"
resize2fs "${loop}p2" >/dev/null

mkdir -p "$target"
mount "${loop}p2" "$target"
mount "${loop}p1" "$target/boot/firmware"

# What programs inside the image need to run here. /dev is a minimal private
# one, so nothing in the image can touch the build machine's devices.
mount -t proc proc "$target/proc"
mount -t sysfs -o ro sysfs "$target/sys"
mount -t tmpfs -o mode=755 tmpfs "$target/dev"
mknod -m 666 "$target/dev/null" c 1 3
mknod -m 666 "$target/dev/zero" c 1 5
mknod -m 666 "$target/dev/full" c 1 7
mknod -m 666 "$target/dev/random" c 1 8
mknod -m 666 "$target/dev/urandom" c 1 9
mknod -m 666 "$target/dev/tty" c 5 0
ln -s /proc/self/fd "$target/dev/fd"
mkdir "$target/dev/pts" "$target/dev/shm"
mount -t devpts -o newinstance,ptmxmode=666 devpts "$target/dev/pts"
ln -s pts/ptmx "$target/dev/ptmx"
mount -t tmpfs tmpfs "$target/dev/shm"
mount -t tmpfs tmpfs "$target/tmp"
mount -t tmpfs tmpfs "$target/run"
mount --bind /etc/resolv.conf "$target/etc/resolv.conf"  # name resolution, without changing the image's file

mkdir -p "$target/opt/dpp" "$target/tmp/work"
tar -xf "$work/source.tar" -C "$target/opt/dpp"
cp "$work"/* "$target/tmp/work/"

stage() {  # run a stage and say how long it took
    local name=$1 start=$SECONDS
    shift
    "$@"
    echo "-- $name took $(( (SECONDS - start) / 60 ))m $(( (SECONDS - start) % 60 ))s"
}
stage "Installing packages (emulated)" chroot "$target" /bin/bash /opt/dpp/pi/provision.sh packages
stage "Compiling (cross)" "$here/cross-build.sh" "$target"
stage "Finishing (emulated)" chroot "$target" /bin/bash /opt/dpp/pi/provision.sh finish

install -m 644 "$work/dpp.env" "$target/boot/firmware/dpp.env"
cp "$target/tmp/work/smoke-test.png" "$cache/smoke-test.png"
chown --reference="$cache" "$cache/smoke-test.png"  # not root's, like the rest of that directory
echo "Space used in the image: $(df -h --output=used "$target" | tail -1 | tr -d ' ')"

# ext4's minimum still leaves a few hundred MB free (metadata, root's reserve), and
# the Pi grows the filesystem to the card's size on first boot.
echo "== Shrinking the image to what it holds"
umount --recursive "$target"
e2fsck -f -p "${loop}p2" >/dev/null || [ $? -le 1 ]
resize2fs -M "${loop}p2" >/dev/null 2>&1
e2fsck -f -p "${loop}p2" >/dev/null || [ $? -le 1 ]
resize2fs -M "${loop}p2" >/dev/null 2>&1   # a second pass estimates from the smaller filesystem
read -r blocks block_size < <(dumpe2fs -h "${loop}p2" 2>/dev/null |
    awk -F': *' '/^Block count/ {c = $2} /^Block size/ {s = $2} END {print c, s}')
losetup --detach "$loop"
# The partition ends where the filesystem now does, and the image file with it.
start=$(partx --show --noheadings --output START --nr 2 "$image" | tr -d ' ')
sectors=$(( blocks * block_size / 512 ))
echo "$start,$sectors" | sfdisk --quiet --no-reread --no-tell-kernel -N 2 "$image"
truncate --size $(( (start + sectors) * 512 )) "$image"
