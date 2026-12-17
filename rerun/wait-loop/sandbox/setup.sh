#!/usr/bin/env bash
# Setup for the wait-loop test on a boat.dev sandbox (Ubuntu 24.04). Run as root:
#   sudo bash setup.sh <bundle dir> <results dir>
# 1. Ubuntu packages the harness needs, plus curl, jq (the loop) and debootstrap.
# 2. rclone v1.76.1 from downloads.rclone.org, zip checked against the published SHA256SUMS
#    (same steps as the first experiment's install.sh).
# 3. A minimal Ubuntu 24.04 tree (debootstrap --variant=minbase noble) with only curl and jq
#    added, for the "bash as installed on Ubuntu 24.04" runs. Package lists before and after.
# 4. Versions of everything the loop uses, on the host and in the minimal tree.
set -euo pipefail
BUNDLE="$1"
RESULTS="$2"
CHROOT=/var/tmp/twl-noble
mkdir -p "$RESULTS/host"
H="$RESULTS/host"
export DEBIAN_FRONTEND=noninteractive

( cd "$BUNDLE" && sha256sum -c --strict --quiet BUNDLE.sha256 ) || { echo "bundle does not match BUNDLE.sha256" >&2; exit 1; }

dpkg-query -W -f '${Package} ${Version}\n' > "$H/dpkg-before.txt"
apt-get -o DPkg::Lock::Timeout=120 -o Acquire::Retries=2 update -q > "$H/apt-update.log" 2>&1
apt-get -o DPkg::Lock::Timeout=120 -o Acquire::Retries=2 install -y -q --no-install-recommends \
  fuse3 iproute2 util-linux procps psmisc kmod unzip curl jq ca-certificates python3 debootstrap > "$H/apt-install.log" 2>&1
dpkg-query -W -f '${Package} ${Version}\n' > "$H/dpkg-after.txt"

# rclone
V=v1.76.1
Z=rclone-$V-linux-amd64.zip
T=$(mktemp -d /var/tmp/twl-dl.XXXXXX)
curl --fail -sS --proto '=https' --tlsv1.2 --retry 3 -o "$T/SHA256SUMS" "https://downloads.rclone.org/$V/SHA256SUMS"
curl --fail -sS --proto '=https' --tlsv1.2 --retry 3 -o "$T/$Z" "https://downloads.rclone.org/$V/$Z"
line=$(grep -E "^[0-9a-f]{64}  $Z\$" "$T/SHA256SUMS")
[ "$(printf '%s\n' "$line" | grep -c .)" = 1 ] || { echo "no single SHA256SUMS line" >&2; exit 1; }
( cd "$T" && printf '%s\n' "$line" | sha256sum -c --strict --quiet - )
( cd "$T" && unzip -q "$Z" )
install -m 0755 "$T/rclone-$V-linux-amd64/rclone" /usr/local/bin/rclone
cp "$T/SHA256SUMS" "$H/rclone-SHA256SUMS"
{ echo "zip_line: $line"; echo "binary_sha256: $(sha256sum /usr/local/bin/rclone | cut -d' ' -f1)"; /usr/local/bin/rclone version; } > "$H/rclone.txt"
rm -rf "$T"

# minimal Ubuntu 24.04 tree
if [ ! -x "$CHROOT/bin/bash" ]; then
  debootstrap --variant=minbase noble "$CHROOT" http://archive.ubuntu.com/ubuntu > "$H/debootstrap.log" 2>&1
fi
chroot "$CHROOT" dpkg-query -W -f '${Package} ${Version}\n' > "$H/chroot-dpkg-before.txt"
cp /etc/resolv.conf "$CHROOT/etc/resolv.conf.twl-setup" 2>/dev/null || true
had_resolv=0; [ -e "$CHROOT/etc/resolv.conf" ] && had_resolv=1
[ "$had_resolv" = 1 ] || cp /etc/resolv.conf "$CHROOT/etc/resolv.conf"
chroot "$CHROOT" apt-get -o Acquire::Retries=2 update -q > "$H/chroot-apt-update.log" 2>&1
if ! chroot "$CHROOT" apt-get -o Acquire::Retries=2 install -y -q --no-install-recommends curl jq > "$H/chroot-apt-install.log" 2>&1; then
  # jq may be in universe; debootstrap's sources.list has main only
  echo "first install failed; adding universe to the minimal tree's sources" >> "$H/chroot-apt-install.log"
  sed -i 's/ main$/ main universe/' "$CHROOT/etc/apt/sources.list"
  cp "$CHROOT/etc/apt/sources.list" "$H/chroot-sources.list"
  chroot "$CHROOT" apt-get -o Acquire::Retries=2 update -q >> "$H/chroot-apt-update.log" 2>&1
  chroot "$CHROOT" apt-get -o Acquire::Retries=2 install -y -q --no-install-recommends curl jq >> "$H/chroot-apt-install.log" 2>&1
fi
[ "$had_resolv" = 1 ] || rm -f "$CHROOT/etc/resolv.conf"
rm -f "$CHROOT/etc/resolv.conf.twl-setup"
chroot "$CHROOT" dpkg-query -W -f '${Package} ${Version}\n' > "$H/chroot-dpkg-after.txt"
diff "$H/chroot-dpkg-before.txt" "$H/chroot-dpkg-after.txt" > "$H/chroot-dpkg-added.txt" || true
ls -la "$CHROOT/etc/hosts" > "$H/chroot-etc-hosts.txt" 2>&1 || true
cat "$CHROOT/etc/hosts" >> "$H/chroot-etc-hosts.txt" 2>&1 || true

# versions
v() {
  echo "== $1"; shift
  "$@" 2>&1 | head -3 || true
}
{
  v "os-release" cat /etc/os-release
  v "uname" uname -a
  v "bash" bash --version
  v "bash dpkg" dpkg-query -W bash
  v "curl" curl --version
  v "jq" jq --version
  v "sleep (coreutils)" sleep --version
  v "python3" python3 --version
  v "fuse3" dpkg-query -W fuse3
  v "rclone" /usr/local/bin/rclone version
  v "EPOCHREALTIME" bash -c 'echo $EPOCHREALTIME'
  v "nproc" nproc
  v "mem" free -m
} > "$H/versions-host.txt"
{
  v "os-release" chroot "$CHROOT" cat /etc/os-release
  v "bash" chroot "$CHROOT" /bin/bash --version
  v "bash dpkg" chroot "$CHROOT" dpkg-query -W bash
  v "curl" chroot "$CHROOT" curl --version
  v "jq" chroot "$CHROOT" jq --version
  v "sleep (coreutils)" chroot "$CHROOT" sleep --version
  v "EPOCHREALTIME" chroot "$CHROOT" /bin/bash -c 'echo $EPOCHREALTIME'
  v "package count" chroot "$CHROOT" sh -c 'dpkg-query -W | wc -l'
} > "$H/versions-minimal.txt"
mkdir -p /var/tmp/twl
echo "setup ok"
