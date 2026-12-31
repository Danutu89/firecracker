#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# What a Debian or Ubuntu host needs, besides Rust, to build static musl binaries as
# tools/devctr/Dockerfile does. Run as root.
set -eux -o pipefail

ARCH=$(uname -m)
LIBSECCOMP=v2.6.2
LIBSECCOMP_COMMIT=72d90906ebcc6a2706868d58404e10a3086ed142

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    autoconf automake ca-certificates curl file g++ gcc git gperf libc6-dev libclang-dev libtool \
    make musl-tools python3

# Linux headers for musl-gcc.
for dir in asm:../$ARCH-linux-gnu/asm linux:../linux asm-generic:../asm-generic; do
    ln -sfn "${dir#*:}" "/usr/include/$ARCH-linux-musl/${dir%%:*}"
done

# The libseccomp of the distribution is built for glibc.
src=$(mktemp -d)
git clone -q --depth 1 -b $LIBSECCOMP https://github.com/seccomp/libseccomp "$src"
cd "$src"
[ "$(git rev-parse HEAD)" = "$LIBSECCOMP_COMMIT" ]
./autogen.sh
CC="musl-gcc -static" ./configure --enable-static=yes --enable-shared=false
make -j"$(nproc)" install
rm -rf "$src"
