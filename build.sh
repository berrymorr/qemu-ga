#!/bin/sh
# build.sh OUT
#
# Builds our qemu-guest-agent for the Debian release and the architecture of
# the machine it runs on, which deps.sh has prepared, and leaves in OUT the
# package and everything it is built from:
#
#   qemu-guest-agent_<version>+afghanet1_<arch>.deb
#       Debian's own package, with /usr/sbin/qemu-ga swapped for ours;
#   qemu_<source version>.dsc and the tarballs it names
#       Debian's source package of that version;
#   qemu-ga-<branch>.patch
#       our change, applied on top of Debian's own patches.
#
# The version is AGENT_VERSION, a version of Debian's qemu-guest-agent, or
# else the newest one the release has. Only the agent is compiled, with the
# configure options and compiler flags Debian's own build gives it. JOBS caps
# the compile jobs; unset, there is one per CPU. test.py checks the package.
set -eu
out=$1
here=$(cd "$(dirname "$0")" && pwd)
codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
arch=$(dpkg --print-architecture)
jobs=${JOBS:-$(nproc)}
export DEBIAN_FRONTEND=noninteractive

apt-get update -qq
version=${AGENT_VERSION:-$(apt-cache policy qemu-guest-agent | sed -n 's/^  Candidate: //p')}
# A rebuild names the version of the source it was rebuilt from:
# "Source: qemu (1:7.2+dfsg-7+deb12u18)" for 1:7.2+dfsg-7+deb12u18+b3.
source=$(apt-cache show "qemu-guest-agent=$version" | sed -n 's/^Source: //p' | head -n 1)
case $source in
*'('*) srcversion=$(echo "$source" | sed 's/.*(\(.*\))$/\1/') ;;
*) srcversion=$version ;;
esac
# The QEMU branch is the first two numbers of the upstream version.
branch=$(echo "$srcversion" | sed -E 's/^[0-9]+://; s/^([0-9]+\.[0-9]+).*/\1/')
patch=$here/patches/$branch.patch
if [ ! -f "$patch" ]; then
    echo "there is no patch for QEMU $branch, which Debian's $version is" >&2
    exit 1
fi
ours=$version+afghanet1
echo "== qemu-guest-agent $ours for $codename $arch: qemu $srcversion and patches/$branch.patch"

# The source tree and the build stay out of the image layer this runs in:
# only OUT is kept.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# apt hands downloads to its own user, which must be able to write here.
chmod 755 "$work"
cd "$work"
apt-get download -qq "qemu-guest-agent=$version"
apt-get source -qq --download-only "qemu=$srcversion"
dpkg-source -x qemu_*.dsc src >/dev/null
patch -d src -p1 --fuzz=0 --no-backup-if-mismatch < "$patch"

# Runs a command with its output in a file, shown only when it fails.
quietly() {
    log=$work/$1.log
    shift
    "$@" > "$log" 2>&1 || { cat "$log" >&2; exit 1; }
}

# Debian's compiler flags, and the configure options of Debian's own build
# that reach the agent. Debian builds it beside the tools and with modules,
# and both count: only with the tools does meson look for libudev, which the
# agent uses for the disks behind file systems, and modules link gmodule.
eval "$(dpkg-buildflags --export=sh)"
mkdir src/b
cd src/b
set -- --prefix=/usr --sysconfdir=/etc --localstatedir=/var \
    --libexecdir=/usr/lib/qemu "--with-pkgversion=Debian $ours" \
    "--extra-cflags=$CFLAGS $CPPFLAGS" "--extra-ldflags=$LDFLAGS -Wl,--as-needed" \
    --disable-system --disable-user --enable-tools --enable-modules \
    --disable-docs --enable-guest-agent
# Debian's source carries no firmware, so none is installed; 10.0 would
# otherwise download what it misses.
case $branch in
3.1)
    # libudev is found by itself here.
    quietly configure ../configure "$@" --python=python3 --disable-blobs
    make -j"$jobs" qemu-ga
    agent=qemu-ga
    ;;
7.2)
    quietly configure ../configure "$@" --disable-install-blobs \
        --enable-libudev --enable-linux-io-uring --enable-numa
    ninja -j"$jobs" qga/qemu-ga
    agent=qga/qemu-ga
    ;;
10.0)
    quietly configure ../configure "$@" --disable-install-blobs --disable-download \
        --enable-libudev --enable-linux-io-uring --enable-numa
    ninja -j"$jobs" qga/qemu-ga
    agent=qga/qemu-ga
    ;;
*)
    echo "build.sh does not know how to build QEMU $branch" >&2
    exit 1
    ;;
esac
cd "$work"
mine=src/b/$agent

# Debian's package is what ours is made from, and its agent what ours must
# match: an executable of the same type, linked to the same libraries (or
# the package's Depends would be wrong for ours) with the same flags.
dpkg-deb -R qemu-guest-agent_*.deb pkg
debian=pkg/usr/sbin/qemu-ga
elf() {
    readelf -hdW "$1" | sed -n \
        -e 's/^ *Type: *\([A-Z]*\).*/type \1/p' \
        -e 's/.*(NEEDED).*\[\(.*\)\]$/needs \1/p' \
        -e 's/.*(\(FLAGS[_1]*\)) *\(Flags: \)\{0,1\}\(.*\)$/\1 \3/p' | sort
}
elf "$debian" > debian.elf
elf "$mine" > ours.elf
if ! diff -u debian.elf ours.elf > elf.diff; then
    echo "the agent is not linked as Debian's is:" >&2
    cat elf.diff >&2
    exit 1
fi

# Stripped as Debian strips it, then put in the place of Debian's. The
# package's size and the agent's checksum follow; its version gains
# +afghanet1, which sorts after Debian's own.
strip --remove-section=.comment --remove-section=.note -o qemu-ga "$mine"
kib() { echo $((($(stat -c %s "$1") + 1023) / 1024)); }
grow=$(($(kib qemu-ga) - $(kib "$debian")))
install -m 0755 qemu-ga "$debian"
sum=$(md5sum < qemu-ga | cut -d ' ' -f 1)
sed -i "s|^[0-9a-f]\{32\}  usr/sbin/qemu-ga\$|$sum  usr/sbin/qemu-ga|" pkg/DEBIAN/md5sums
grep -q "^$sum  usr/sbin/qemu-ga\$" pkg/DEBIAN/md5sums
awk -v version="$ours" -v grow="$grow" '
    function patched() {
        print " ."
        print " This build answers OK when the hypervisor asks it to change a password"
        print " or SSH keys, to read or write a file or to run a program, and does none"
        print " of it: https://github.com/berrymorr/qemu-ga"
    }
    description && !/^ / { patched(); description = 0 }
    /^Version:/ { print "Version: " version; next }
    /^Installed-Size:/ { print "Installed-Size: " ($2 + grow); next }
    /^Maintainer:/ {
        print "Maintainer: berrymorr+cc <berrymorr@gmail.com>"
        sub(/^Maintainer:/, "Original-Maintainer:")
    }
    /^Description:/ { description = 1 }
    { print }
    END { if (description) patched() }
' pkg/DEBIAN/control > control
mv control pkg/DEBIAN/control

mkdir -p "$out"
dpkg-deb -Zxz -b pkg "$out/qemu-guest-agent_${ours#*:}_$arch.deb" >/dev/null
cp qemu_* "$out/"
cp "$patch" "$out/qemu-ga-$branch.patch"
ls -l "$out"
