#!/usr/bin/env bash
# Builds the SIP client baresip and its library libre into vendor/. The client
# starts vendor/baresip-build/baresip to take the hotline's calls (dpp/phone.py).
# To change the version, edit BARESIP_REF and delete vendor/re* and vendor/baresip*.
set -euo pipefail

BARESIP_REF=v4.13.0  # libre is released in lockstep under the same tag

root=$(cd "$(dirname "$0")/.." && pwd)
vendor=$root/vendor

for repo in re baresip; do
    if [ ! -d "$vendor/$repo" ]; then
        git -c advice.detachedHead=false clone --depth 1 --branch "$BARESIP_REF" \
            "https://github.com/baresip/$repo.git" "$vendor/$repo"
    fi
done
# Our changes to baresip (patches/baresip-*.patch), also into a clone made before a patch existed.
for patch in "$root"/patches/baresip-*.patch; do
    git -C "$vendor/baresip" apply --reverse --check "$patch" 2>/dev/null || git -C "$vendor/baresip" apply "$patch"
done

# libre: static only, without the protocols baresip does not need here. It
# needs OpenSSL (libssl-dev) for the hashing behind SIP authentication.
cmake -S "$vendor/re" -B "$vendor/re-build" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$vendor/re-install" \
    -DLIBRE_BUILD_SHARED=OFF -DUSE_BFCP=OFF -DUSE_PCP=OFF -DUSE_RTMP=OFF
cmake --build "$vendor/re-build" --parallel
cmake --install "$vendor/re-build" > /dev/null

# baresip: one static binary with only the modules dpp/phone.py configures.
# account/menu/ctrl_tcp: accounts file, call commands, JSON control socket;
# g711: the codecs every phone network speaks; aufile: audio to a file instead
# of a sound card; gameaudio (ours, baresip-modules/): the game's sound as what
# callers hear; auresamp: converts it to the codec's sampling rate.
cmake -S "$vendor/baresip" -B "$vendor/baresip-build" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$vendor/re-install" \
    -DSTATIC=ON -DMODULES="account;menu;ctrl_tcp;g711;aufile;auresamp" \
    -DAPP_MODULES_DIR="$root/baresip-modules" -DAPP_MODULES=gameaudio
cmake --build "$vendor/baresip-build" --parallel

version=$("$vendor/baresip-build/baresip" -h 2>&1 | head -1 || true)  # -h exits non-zero
echo "$version"
echo "baresip ready: $vendor/baresip-build/baresip"
