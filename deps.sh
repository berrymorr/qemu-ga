#!/bin/sh
# Prepares a container of a Debian release for build.sh: the release's
# archive with its source packages, and what building the agent alone needs.
# buster has left the mirrors, so it comes from archive.debian.org.
set -eu
codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
export DEBIAN_FRONTEND=noninteractive

case $codename in
buster)
    cat > /etc/apt/sources.list <<'EOF'
deb http://archive.debian.org/debian buster main
deb-src http://archive.debian.org/debian buster main
deb http://archive.debian.org/debian-security buster/updates main
deb-src http://archive.debian.org/debian-security buster/updates main
EOF
    # The archive's Release files expired with the release.
    echo 'Acquire::Check-Valid-Until "false";' > /etc/apt/apt.conf.d/99archive
    ;;
*)
    sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources
    ;;
esac

# What every branch needs, then what each needs besides. 3.1's configure
# wants pixman for the tools, and 3.1 links with the C++ compiler when there
# is one, as on Debian's build machines: that makes the agent need libgcc_s,
# as Debian's does. 7.2 and 10.0 are configured by meson and link io_uring
# and NUMA.
packages="gcc make pkg-config python3 dpkg-dev patch xz-utils
          libglib2.0-dev zlib1g-dev libudev-dev"
case $codename in
buster) packages="$packages g++ libpixman-1-dev" ;;
bookworm) packages="$packages meson ninja-build liburing-dev libnuma-dev" ;;
trixie) packages="$packages meson ninja-build python3-venv liburing-dev libnuma-dev" ;;
*)
    echo "no QEMU branch is built for $codename" >&2
    exit 1
    ;;
esac
apt-get update -qq
# shellcheck disable=SC2086 # the list is meant to split
apt-get install -qq -y --no-install-recommends $packages >/dev/null
