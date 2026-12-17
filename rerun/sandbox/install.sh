#!/usr/bin/env bash
# Install everything one run needs on a boat.dev sandbox, then start the runner.
# Contract: ../INTERFACE.md draft 0.2, "Launch and collect contract" step 3.
#
#   sudo bash /home/user/twr/bundle/install.sh --run <run> [--root /home/user/twr]
#                                               [--trial-timeout <s>]
#
# 1. Checks it runs as root, the run ID, the bundle against BUNDLE.sha256, and that
#    <root>/results/<run>/design.jsonl exists (fails loudly if not).
# 2. Installs Ubuntu packages: fuse3, iproute2, util-linux, procps, psmisc, kmod, unzip,
#    curl, ca-certificates, python3 (skipped when all are present).
# 3. Downloads rclone-v1.76.1-linux-amd64.zip and SHA256SUMS from
#    https://downloads.rclone.org/v1.76.1/, checks the zip against its line in SHA256SUMS,
#    installs the binary at /usr/local/bin/rclone (skipped when the installed binary
#    already matches the zip's binary recorded in <root>/rclone-install.json).
# 4. Writes results/<run>/run.json once. A second run checks it instead and fails if the
#    run, bundle hash, design hash or rclone hash has changed.
# 5. Writes /etc/twr-runner.env, installs twr-runner.service, enables and starts it.
#    A runner that is already active is left alone (no restart, no interrupted trial).
# Safe to run twice. Exits non-zero and says why on any failure.
#
# Time budget (review finding 33): the whole script runs within TWR_INSTALL_BUDGET_S seconds
# (default 540, under the 600 s launch.py allows). Every network or lock wait is bounded by
# the time that is left; when it runs out the script stops with exit code 1 and says so.
# Nothing it already did is undone.
set -euo pipefail

RCLONE_VERSION="v1.76.1"
RCLONE_ZIP="rclone-${RCLONE_VERSION}-linux-amd64.zip"
RCLONE_BASE="https://downloads.rclone.org/${RCLONE_VERSION}"
RCLONE_BIN=/usr/local/bin/rclone
PACKAGES="fuse3 iproute2 util-linux procps psmisc kmod unzip curl ca-certificates python3"

RUN=""
ROOT=/home/user/twr
TRIAL_TIMEOUT=1800
die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "install.sh: $*"; }

BUDGET_S="${TWR_INSTALL_BUDGET_S:-540}"
case "$BUDGET_S" in
  ''|*[!0-9]*) die "TWR_INSTALL_BUDGET_S must be whole seconds" ;;
esac
[ "$BUDGET_S" -le 590 ] || die "TWR_INSTALL_BUDGET_S must be 590 or less (launch.py waits 600 s)"
# Overall watchdog (review finding 48): the whole script runs again under timeout(1), so
# every step, also the ones outside `bounded` (hashing, unzip, the binary check, Python
# steps, service queries), ends within the budget. timeout(1) signals its whole process
# group, so children of this script stop too. The inner run keeps the per-step bounds.
if [ -z "${TWR_INSTALL_UNDER_WATCHDOG:-}" ]; then
  export TWR_INSTALL_UNDER_WATCHDOG=1
  rc=0
  timeout --kill-after=5 "$BUDGET_S" bash "${BASH_SOURCE[0]}" "$@" || rc=$?
  if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
    echo "install.sh: time budget of ${BUDGET_S} s used up (overall watchdog); stopped" >&2
    exit 1
  fi
  exit "$rc"
fi
START_S=$SECONDS
left() { echo $(( BUDGET_S - (SECONDS - START_S) )); }
# bounded <what> <command...>: runs the command with at most the time that is left
bounded() {
  local what="$1" l
  shift
  l=$(left)
  [ "$l" -gt 5 ] || die "time budget of ${BUDGET_S} s used up before: $what"
  local rc=0
  timeout --kill-after=5 "$(( l - 3 ))" "$@" || rc=$?
  if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
    die "time budget of ${BUDGET_S} s used up during: $what"
  fi
  return "$rc"
}
lock_wait() { local l; l=$(left); echo $(( l < 120 ? (l > 10 ? l - 10 : 1) : 120 )); }

while [ $# -gt 0 ]; do
  case "$1" in
    --run) RUN="${2:-}"; shift 2 ;;
    --root) ROOT="${2:-}"; shift 2 ;;
    --trial-timeout) TRIAL_TIMEOUT="${2:-}"; shift 2 ;;
    *) echo "install.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done
case "$RUN" in
  [dpfc][0-9][0-9]) ;;
  *) echo "install.sh: --run <d|p|f|c><NN> is required" >&2; exit 2 ;;
esac
case "$TRIAL_TIMEOUT" in
  ''|*[!0-9]*) die "--trial-timeout must be whole seconds" ;;
esac
[ "$(id -u)" = "0" ] || die "must run as root (sudo bash install.sh --run $RUN)"

BUNDLE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RESULTS="$ROOT/results/$RUN"
export PYTHONDONTWRITEBYTECODE=1

# ---- 1. checks that need no network
[ -f "$RESULTS/design.jsonl" ] || die "$RESULTS/design.jsonl is missing. Copy the design in before install. Nothing was installed."
[ -s "$RESULTS/design.jsonl" ] || die "$RESULTS/design.jsonl is empty. Nothing was installed."
[ -f "$BUNDLE/BUNDLE.sha256" ] || die "$BUNDLE/BUNDLE.sha256 is missing"
( cd "$BUNDLE" && sha256sum -c --strict --quiet BUNDLE.sha256 ) || die "bundle files do not match BUNDLE.sha256"
for f in run_all.py design.py hostinfo.py run_trial.py twr-runner.service; do
  [ -f "$BUNDLE/$f" ] || die "bundle has no $f"
done
say "bundle and design present for run $RUN"

# ---- 2. packages
missing=""
for p in $PACKAGES; do
  dpkg-query -W -f '${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing="$missing $p"
done
if [ -n "$missing" ]; then
  say "installing packages:$missing"
  export DEBIAN_FRONTEND=noninteractive
  bounded "apt-get update" apt-get -o DPkg::Lock::Timeout="$(lock_wait)" -o Acquire::http::Timeout=30 \
      -o Acquire::Retries=2 update -q || die "apt-get update failed"
  # shellcheck disable=SC2086
  bounded "apt-get install" apt-get -o DPkg::Lock::Timeout="$(lock_wait)" -o Acquire::http::Timeout=30 \
      -o Acquire::Retries=2 install -y -q --no-install-recommends $missing || die "apt-get install failed:$missing"
else
  say "packages already installed"
fi
command -v fusermount3 >/dev/null || die "fusermount3 not found after install"
command -v ip >/dev/null || die "ip not found after install"
command -v tc >/dev/null || die "tc not found after install"
[ -e /dev/fuse ] || die "/dev/fuse is missing"

# ---- 3. rclone
mkdir -p "$ROOT"
REC="$ROOT/rclone-install.json"
have_ok=0
if [ -x "$RCLONE_BIN" ] && [ -f "$REC" ]; then
  want=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binary_sha256"])' "$REC" 2>/dev/null || true)
  got=$(sha256sum "$RCLONE_BIN" | cut -d' ' -f1)
  if [ -n "$want" ] && [ "$want" = "$got" ] && "$RCLONE_BIN" version 2>/dev/null | head -1 | grep -qx "rclone $RCLONE_VERSION"; then
    have_ok=1
  fi
fi
if [ "$have_ok" = 1 ]; then
  say "rclone $RCLONE_VERSION already installed and matches $REC"
else
  TMPD=$(mktemp -d /var/tmp/twr-rclone-dl.XXXXXX)
  trap 'rm -rf "$TMPD"' EXIT
  say "downloading $RCLONE_BASE/$RCLONE_ZIP"
  bounded "download SHA256SUMS" curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
       --connect-timeout 20 --max-time 60 --retry 3 --retry-delay 5 --retry-max-time 120 \
       -o "$TMPD/SHA256SUMS" "$RCLONE_BASE/SHA256SUMS" || die "could not download SHA256SUMS"
  bounded "download $RCLONE_ZIP" curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
       --connect-timeout 20 --max-time 180 --retry 3 --retry-delay 5 --retry-max-time 300 \
       -o "$TMPD/$RCLONE_ZIP" "$RCLONE_BASE/$RCLONE_ZIP" || die "could not download $RCLONE_ZIP"
  # SHA256SUMS may be PGP clear-signed; take exactly the line for our file name.
  line=$(grep -E "^[0-9a-f]{64}  $RCLONE_ZIP\$" "$TMPD/SHA256SUMS" || true)
  [ "$(printf '%s\n' "$line" | grep -c .)" = "1" ] || die "SHA256SUMS has no single line for $RCLONE_ZIP"
  ZIP_SHA=$(printf '%s' "$line" | cut -d' ' -f1)
  ( cd "$TMPD" && printf '%s\n' "$line" | sha256sum -c --strict --quiet - ) || die "$RCLONE_ZIP does not match SHA256SUMS"
  say "zip SHA-256 $ZIP_SHA matches the published SHA256SUMS"
  ( cd "$TMPD" && unzip -q "$RCLONE_ZIP" ) || die "unzip failed"
  SRC="$TMPD/rclone-${RCLONE_VERSION}-linux-amd64/rclone"
  [ -f "$SRC" ] || die "zip has no rclone binary at the expected path"
  install -m 0755 -o root -g root "$SRC" "$RCLONE_BIN.new"
  mv -f "$RCLONE_BIN.new" "$RCLONE_BIN"
  # No pipe: with pipefail, head closing the pipe early could fail a good install (run f04).
  REPORTED=$("$RCLONE_BIN" version) || die "installed rclone does not run"
  [ "${REPORTED%%$'\n'*}" = "rclone $RCLONE_VERSION" ] || die "installed rclone does not report $RCLONE_VERSION"
  BIN_SHA=$(sha256sum "$RCLONE_BIN" | cut -d' ' -f1)
  python3 - "$REC" "$ZIP_SHA" "$BIN_SHA" "$RCLONE_BASE/$RCLONE_ZIP" "$line" <<'PY'
import json, os, sys, time
path, zip_sha, bin_sha, url, line = sys.argv[1:]
rec = {"version": "v1.76.1", "url": url, "zip_sha256": zip_sha, "sha256sums_line": line,
       "binary_path": "/usr/local/bin/rclone", "binary_sha256": bin_sha,
       "installed_real_ns": time.clock_gettime_ns(time.CLOCK_REALTIME)}
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(rec, f, indent=1); f.write("\n"); f.flush(); os.fsync(f.fileno())
os.replace(tmp, path)
PY
  say "rclone installed at $RCLONE_BIN, SHA-256 $BIN_SHA"
fi

# ---- 4. run.json
mkdir -p /var/tmp/twr
python3 - "$RESULTS" "$RUN" "$BUNDLE" "$REC" <<'PY' || die "run.json step failed"
import hashlib, json, os, subprocess, sys, time
results, run, bundle, rec_path = sys.argv[1:]
def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()
rec = json.load(open(rec_path))
want = {
    "run": run, "stage": run[0],
    "bundle_sha256": sha(os.path.join(bundle, "BUNDLE.sha256")),
    "design_sha256": sha(os.path.join(results, "design.jsonl")),
    "rclone_sha256": sha(rec["binary_path"]),
    "rclone_path": rec["binary_path"],
    "rclone_zip_sha256": rec["zip_sha256"],
}
path = os.path.join(results, "run.json")
if os.path.exists(path):
    have = json.load(open(path))
    diff = [k for k in want if have.get(k) != want[k]]
    if diff:
        print("install.sh: run.json already exists and differs in " + ", ".join(diff), file=sys.stderr)
        sys.exit(1)
    print("install.sh: run.json already written and still matches")
    sys.exit(0)
ver = subprocess.run([rec["binary_path"], "version"], stdout=subprocess.PIPE).stdout.decode().splitlines()
boot = open("/proc/sys/kernel/random/boot_id").read().strip()
obj = dict(want)
obj.update({
    "rclone_version": ver[0] if ver else None,
    "bundle_path": bundle, "results_path": results,
    "start_mono_ns": time.clock_gettime_ns(time.CLOCK_MONOTONIC),
    "start_real_ns": time.clock_gettime_ns(time.CLOCK_REALTIME),
    "start_boot_id": boot,
    "written_by": "install.sh",
})
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(obj, f, indent=1); f.write("\n"); f.flush(); os.fsync(f.fileno())
os.replace(tmp, path)
print("install.sh: wrote " + path)
PY

# ---- 5. service
ENVF=/etc/twr-runner.env
NEWENV=$(printf 'TWR_RUN=%s\nTWR_BUNDLE=%s\nTWR_RESULTS=%s\nTWR_TRIAL_TIMEOUT=%s\n' "$RUN" "$BUNDLE" "$RESULTS" "$TRIAL_TIMEOUT")
if [ -f "$ENVF" ] && ! printf '%s\n' "$NEWENV" | cmp -s - "$ENVF"; then
  if grep -q "^TWR_RUN=" "$ENVF" && ! grep -qx "TWR_RUN=$RUN" "$ENVF"; then
    die "$ENVF is for another run: $(grep '^TWR_RUN=' "$ENVF")"
  fi
fi
printf '%s\n' "$NEWENV" > "$ENVF.tmp" && chmod 0644 "$ENVF.tmp" && mv -f "$ENVF.tmp" "$ENVF"
install -m 0644 -o root -g root "$BUNDLE/twr-runner.service" /etc/systemd/system/twr-runner.service
bounded "systemctl daemon-reload" systemctl daemon-reload
bounded "systemctl enable" systemctl enable twr-runner.service
if systemctl is-active --quiet twr-runner.service; then
  say "twr-runner.service already active; not restarted"
else
  bounded "systemctl start" systemctl start twr-runner.service || true
fi
sleep 2
state=$(systemctl is-active twr-runner.service || true)
if [ "$state" != "active" ] && [ ! -f "$RESULTS/DONE" ]; then
  bounded "journalctl" journalctl -u twr-runner.service -n 30 --no-pager >&2 || true
  die "twr-runner.service is $state after start"
fi
say "twr-runner.service enabled, state $state, run $RUN ($(( SECONDS - START_S )) s of the ${BUDGET_S} s budget)"
