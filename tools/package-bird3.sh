#!/bin/sh
# Builds standalone bird3 and bird3-dbgsym Debian/Ubuntu packages providing bird, birdc and
# birdcl directly (without needing an existing bird2 or bird3 package):
#   tools/package-bird3.sh [DIRECTORY]
set -eu
cd "$(dirname "$0")/.."
out=$(mkdir -p "${1:-target/dist}" && cd "${1:-target/dist}" && pwd)
build=target/package

export BIRD_CONFIG_FILE=/etc/bird/bird.conf BIRD_CONTROL_SOCKET=/run/bird/bird.ctl
cargo build --release --locked -p bird -p bird-client --target-dir "$build"

base=$("$build/release/bird" --version 2>&1 | sed 's/.* //')
commit=$(git rev-parse --short=7 HEAD)
if tag=$(git describe --tags --abbrev=0 --match "v$base-*" 2>/dev/null); then
    version=${tag#v} count=$(git rev-list --count "$tag..HEAD")
else
    version=$base-0 count=$(git rev-list --count HEAD)
fi
[ "$count" = 0 ] || version=$version+$count.g$commit
[ -z "$(git status --porcelain)" ] || version=$version+dirty
arch=$(dpkg --print-architecture)

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
root=$work/bird3 debug=$work/bird3-dbgsym
install -d "$root/usr/sbin" "$root/usr/lib/bird" "$root/lib/systemd/system" "$root/etc/bird" \
    "$root/DEBIAN" "$debug/DEBIAN"
for p in bird birdc birdcl; do
    objcopy --strip-all "$build/release/$p" "$root/usr/sbin/$p"
    chmod 755 "$root/usr/sbin/$p"
    id=$(readelf -n "$build/release/$p" | sed -n 's/.*Build ID: //p')
    [ -n "$id" ]
    file=$debug/usr/lib/debug/.build-id/$(echo "$id" | cut -c1-2)/$(echo "$id" | cut -c3-).debug
    install -d "$(dirname "$file")"
    objcopy --only-keep-debug --compress-debug-sections "$build/release/$p" "$file"
    chmod 644 "$file"
done
install -Dm755 packaging/bird3/prepare-environment "$root/usr/lib/bird/prepare-environment"
install -Dm644 packaging/bird3/bird.service "$root/lib/systemd/system/bird.service"
install -Dm644 packaging/bird3/bird.conf "$root/etc/bird/bird.conf"
install -Dm644 packaging/bird3/envvars "$root/etc/bird/envvars"
install -Dm644 packaging/bird3/conffiles "$root/DEBIAN/conffiles"
install -Dm755 -t "$root/DEBIAN" packaging/bird3/preinst packaging/bird3/postinst packaging/bird3/prerm packaging/bird3/postrm
install -Dm644 packaging/debian/copyright "$root/usr/share/doc/bird3/copyright"
install -Dm644 packaging/debian/copyright "$debug/usr/share/doc/bird3-dbgsym/copyright"

libc=$(objdump -T "$root"/usr/sbin/* | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -n 1 | cut -d_ -f2)
control() {
    cat <<EOF
Package: $1
Version: $version
Architecture: $arch
Maintainer: bird2-rust <bird2-rust@localhost>
Installed-Size: $(du -sk --exclude=DEBIAN "$work/$1" | cut -f1)
Depends: $2
Section: $3
Priority: optional
EOF
}
{
    control bird3 "adduser, libc6 (>= $libc)" net
    cat <<EOF
Provides: bird, bird2
Conflicts: bird, bird2
Replaces: bird, bird2
Description: Internet Routing Daemon (Rust implementation, BIRD 3.4.0-compatible)
 Drop-in standalone package providing bird, birdc and birdcl with the Babel OWD,
 BGP/kernel IGP-metric suppression, strip from and merge hostentry paths features.
EOF
} >"$root/DEBIAN/control"
{
    control bird3-dbgsym "bird3 (= $version)" debug
    echo "Description: debug symbols for bird3"
} >"$debug/DEBIAN/control"

rm -f "$out"/bird3*.deb "$out/SHA256SUMS.bird3"
for p in bird3 bird3-dbgsym; do
    dpkg-deb --root-owner-group --build "$work/$p" "$out/${p}_${version}_$arch.deb"
done
cd "$out"
sha256sum bird3*.deb >SHA256SUMS.bird3
cat SHA256SUMS.bird3
