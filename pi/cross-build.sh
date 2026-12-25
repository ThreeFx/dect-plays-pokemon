#!/usr/bin/env bash
# Runs as root on the build machine (see build-image.sh), with the Raspberry Pi
# OS image mounted at $1 and the client's packages already installed in it:
# compiles baresip and mGBA for the Pi with the ARM cross-compiler, using the
# image as the sysroot, into /opt/dpp/vendor inside the image. Only what must run
# the image's own programs happens under emulation, in a chroot: generating the
# source of mGBA's Python bindings with the image's cffi, and checking the results.
set -euo pipefail

target=$(realpath "$1")
here=$(cd "$(dirname "$0")" && pwd)
dpp=/opt/dpp   # where the client lives in the image
vendor=$dpp/vendor
src=$vendor/mgba
build=$vendor/mgba-build
python=$dpp/.venv/bin/python

export DPP_SYSROOT=$target CMAKE_TOOLCHAIN_FILE=$here/aarch64-toolchain.cmake
in_image() { chroot "$target" "$@"; }

echo "== Cross-compiling baresip"
"$target$dpp/scripts/build_baresip.sh" > /tmp/baresip-build.log 2>&1 || { tail -40 /tmp/baresip-build.log; exit 1; }
in_image "$vendor/baresip-build/baresip" -h 2>&1 | head -1 || true   # runs under emulation; -h exits non-zero

echo "== Cross-compiling mGBA"
"$target$dpp/scripts/build_mgba.sh" > /tmp/mgba-build.log 2>&1 || { tail -40 /tmp/mgba-build.log; exit 1; }
tail -1 /tmp/mgba-build.log

echo "== Building mGBA's Python bindings"
# What the bindings' setup.py would do (mGBA 0.10.5: src/platform/python/setup.py
# and _builder.py), split so that only the generation runs under emulation.
# The include flags are the ones the library itself was compiled with.
read -r -a include_flags < <(python3 - "$target$build/compile_commands.json" "$target" <<'PY'
import json, shlex, sys
commands, root = json.load(open(sys.argv[1])), sys.argv[2]
args = shlex.split(next(c["command"] for c in commands if c["file"].endswith("/util/png-io.c")))
flags = [a for a in args if a.startswith("-I") and a != f"-I{root}/usr/include"]
print(" ".join(f.replace(root, "", 1) for f in flags))  # as seen inside the image
PY
)
install -d "$target$build/python"   # mGBA's build makes it only with its own bindings
# 1. The image's cffi writes the extension's C source, preprocessing mGBA's headers
#    with the image's compiler, so that the declarations are the Pi's.
in_image env BINDIR="$build" CPP=cpp CPPFLAGS="${include_flags[*]}" "$python" - <<PY
import runpy
ns = runpy.run_path("$src/src/platform/python/_builder.py")
ns["ffi"].emit_c_code("$build/python/_pylib.c")
PY
# 2. The cross-compiler compiles it with the bindings' own C files and links libmgba.
read -r py_include ext_suffix < <(in_image "$python" -c \
    'import sysconfig; print(sysconfig.get_path("include"), sysconfig.get_config_var("EXT_SUFFIX"))')
lib=$build/python/lib   # what the .pth below puts on the path
rm -rf "$target$lib"
install -d "$target$lib/mgba"
cp "$target$src"/src/platform/python/mgba/*.py "$target$lib/mgba/"
host_flags=()
for flag in "${include_flags[@]}"; do host_flags+=("-I$target${flag#-I}"); done
aarch64-linux-gnu-gcc --sysroot="$target" -shared -fPIC -O2 -fwrapv -DNDEBUG \
    -Wno-error=incompatible-pointer-types \
    -I"$target$py_include" -I"$target$src/include" -I"$target$src/src" "${host_flags[@]}" \
    "$target$build/python/_pylib.c" \
    "$target$src"/src/platform/python/{vfs-py,core,log,sio}.c \
    -L"$target$build" -lmgba -Wl,-rpath,"$build" \
    -o "$target$lib/mgba/_pylib$ext_suffix"
# 3. The image's Python finds them, and can load them.
site_packages=$(in_image "$python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
echo "$lib" > "$target$site_packages/mgba.pth"
in_image "$python" -c 'from mgba._pylib import ffi, lib; print("mGBA", ffi.string(lib.projectVersion).decode(), "Python bindings ready")'
