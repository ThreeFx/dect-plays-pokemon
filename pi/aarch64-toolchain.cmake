# Compiling for the Pi on the build machine (pi/cross-build.sh): Debian's ARM
# cross-compiler (crossbuild-essential-arm64), with the mounted Raspberry Pi OS
# image as the sysroot, so that the image's own headers and libraries are used.
set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR aarch64)
set(CMAKE_C_COMPILER aarch64-linux-gnu-gcc)
set(CMAKE_CXX_COMPILER aarch64-linux-gnu-g++)
set(CMAKE_SYSROOT $ENV{DPP_SYSROOT})

# Programs (compilers, code generators) come from the build machine; libraries,
# headers and CMake packages only from the image.
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
