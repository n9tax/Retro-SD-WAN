#!/usr/bin/env bash
# Build Asterisk for the server (Debian 13, x86_64) in a container; Debian 13
# has no package for it. Needs podman. -> dist/asterisk-<version>-debian13.tar.gz
set -euo pipefail
cd "$(dirname "$0")/../.."
mkdir -p dist; work=$(mktemp -d); trap 'podman unshare rm -rf "$work"' EXIT
url=https://downloads.asterisk.org/pub/telephony/asterisk
curl -fsSL -o "$work/src.tar.gz" $url/asterisk-22-current.tar.gz
want=$(curl -fsSL $url/asterisk-22-current.sha256 | cut -d' ' -f1)
echo "$want  $work/src.tar.gz" | sha256sum -c --quiet
podman run --rm --memory 12g -v "$work:/w:Z" docker.io/library/debian:13 bash -ec '
  export DEBIAN_FRONTEND=noninteractive; apt-get update -qq
  apt-get install -y -qq build-essential pkg-config wget ca-certificates bzip2 patch xz-utils file libedit-dev \
    libjansson-dev libxml2-dev libsqlite3-dev uuid-dev libssl-dev libsrtp2-dev libspandsp-dev >/dev/null
  mkdir /b; tar -xzf /w/src.tar.gz -C /b; cd /b/asterisk-*
  ./configure --prefix=/opt/asterisk --with-jansson --with-pjproject-bundled --without-dahdi --without-pri >/w/log 2>&1
  make menuselect.makeopts >/dev/null 2>&1
  # BUILD_NATIVE off: the server has another processor than this machine
  menuselect/menuselect --disable BUILD_NATIVE --disable CORE-SOUNDS-EN-GSM --enable CORE-SOUNDS-EN-ULAW \
    --disable MOH-OPSOUND-WAV --enable MOH-OPSOUND-ULAW menuselect.makeopts
  { nice make -j"$(nproc)" && make install DESTDIR=/w/root; } >>/w/log 2>&1 || { tail -30 /w/log; exit 1; }
  basename "$PWD" >/w/name'
out=dist/$(cat "$work/name")-debian13.tar.gz
tar -C "$work/root/opt" -czf "$out" asterisk
echo "$out"
