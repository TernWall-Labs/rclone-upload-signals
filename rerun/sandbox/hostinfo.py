#!/usr/bin/env python3
"""Append one host record to hostinfo.jsonl.

Plan: ../../plan.md, "Recorded at the start and end of every block". Contract:
../INTERFACE.md, "Evidence layout" (hostinfo.jsonl).

    python3 hostinfo.py --out <hostinfo.jsonl> --run <run> --reason <why> --bundle <bundle dir>
                        [--block <n>] [--rclone /usr/local/bin/rclone] [--scratch /var/tmp/twr] [--quick]

Records: rclone version output and binary SHA-256, OS, kernel, fuse3 version, CPU model and
count, memory, free disk, boot ID, clock sync state and clock source, a short CPU test
(SHA-256 over 64 MiB buffers for 2 s, one thread), a short disk test (256 MiB written in
1 MiB pieces then fsync, and 4 KiB write+fsync for 2 s, under --scratch), and the bundle
hash. Each test stops well under 15 s. --quick skips both tests (for unit tests only).

Nothing that identifies the account: no host name, no IP address, no environment
variables, no user names, no machine ID.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path


def clocks() -> dict:
    if hasattr(time, "clock_gettime_ns"):
        return {"mono_ns": time.clock_gettime_ns(time.CLOCK_MONOTONIC),
                "real_ns": time.clock_gettime_ns(time.CLOCK_REALTIME)}
    return {"mono_ns": time.monotonic_ns(), "real_ns": time.time_ns()}


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_text(path, default=None):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def run_cmd(argv, timeout=10):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return {"argv": argv, "exit": p.returncode,
                "stdout": p.stdout.decode("utf-8", "replace").strip()[:4000],
                "stderr": p.stderr.decode("utf-8", "replace").strip()[:1000]}
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"argv": argv, "exit": None, "error": f"{type(e).__name__}: {e}"}


def boot_id(path="/proc/sys/kernel/random/boot_id"):
    t = read_text(path)
    return t.strip() if t else None


def os_release() -> dict:
    out = {}
    t = read_text("/etc/os-release", "")
    for line in t.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k in ("NAME", "VERSION", "VERSION_ID", "PRETTY_NAME", "ID"):
                out[k] = v.strip().strip('"')
    return out


def cpu_info() -> dict:
    model = None
    t = read_text("/proc/cpuinfo", "")
    for line in t.splitlines():
        if line.lower().startswith("model name"):
            model = line.split(":", 1)[1].strip()
            break
    return {"model": model or platform.processor() or None, "count": os.cpu_count()}


def mem_info() -> dict:
    out = {}
    t = read_text("/proc/meminfo", "")
    for line in t.splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            try:
                out[k + "_kib"] = int(v.split()[0])
            except (ValueError, IndexError):
                pass
    return out


def disk_info(paths) -> dict:
    out = {}
    for p in paths:
        try:
            u = shutil.disk_usage(p)
            used_pct = 100.0 * u.used / (u.used + u.free) if (u.used + u.free) else None
            out[p] = {"total_bytes": u.total, "used_bytes": u.used, "free_bytes": u.free,
                      "used_pct": round(used_pct, 3) if used_pct is not None else None}
        except OSError as e:
            out[p] = {"error": str(e)}
    return out


def clock_info() -> dict:
    out = {"timedatectl": run_cmd(["timedatectl", "show", "-p", "NTP", "-p", "NTPSynchronized",
                                   "-p", "TimeUSec", "-p", "RTCTimeUSec", "-p", "Timezone"])}
    ts = run_cmd(["timedatectl", "show-timesync", "-p", "ServerName", "-p", "PollIntervalUSec",
                  "-p", "Frequency", "-p", "NTPMessage"])
    # The NTP server name is public infrastructure, not account data; keep it.
    out["timesync"] = ts
    out["clocksource"] = (read_text("/sys/devices/system/clocksource/clocksource0/current_clocksource") or "").strip() or None
    adj = run_cmd(["adjtimex", "--print"]) if shutil.which("adjtimex") else None
    if adj:
        out["adjtimex"] = adj
    return out


def cpu_test(seconds: float = 2.0) -> dict:
    buf = bytes(range(256)) * 4096  # 1 MiB
    t0 = time.perf_counter()
    n = 0
    while True:
        h = hashlib.sha256()
        for _ in range(64):
            h.update(buf)
        n += 64
        el = time.perf_counter() - t0
        if el >= seconds:
            break
    return {"test": "sha256 of 1 MiB buffers, one thread", "mib": n, "seconds": round(el, 4),
            "mib_per_s": round(n / el, 2)}


def disk_test(scratch: Path, seq_mib: int = 256, sync_seconds: float = 2.0) -> dict:
    out = {"path": str(scratch)}
    scratch.mkdir(parents=True, exist_ok=True)
    f = scratch / f"hostinfo-disktest-{os.getpid()}.bin"
    try:
        chunk = memoryview(os.urandom(1 << 20))
        t0 = time.perf_counter()
        written = 0          # review finding 31: count the bytes that were really written
        fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            for _ in range(seq_mib):
                off = 0
                while off < len(chunk):
                    off += os.write(fd, chunk[off:])
                written += off
                if time.perf_counter() - t0 > 10:
                    break
            os.fsync(fd)
        finally:
            os.close(fd)
        el = time.perf_counter() - t0
        mib = written / (1 << 20)
        out["seq_write"] = {"mib": round(mib, 3), "bytes": written, "planned_mib": seq_mib,
                            "seconds": round(el, 4), "mib_per_s": round(mib / el, 2) if el > 0 else None}
        os.unlink(f)
        small = os.urandom(4096)
        lat = []
        fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < sync_seconds:
                a = time.perf_counter()
                os.write(fd, small)
                os.fsync(fd)
                lat.append(time.perf_counter() - a)
        finally:
            os.close(fd)
        lat.sort()
        el = time.perf_counter() - t0
        out["write_4k_fsync"] = {"ops": len(lat), "seconds": round(el, 4), "ops_per_s": round(len(lat) / el, 1),
                                 "p50_us": round(lat[len(lat) // 2] * 1e6, 1) if lat else None,
                                 "p99_us": round(lat[min(len(lat) - 1, int(len(lat) * 0.99))] * 1e6, 1) if lat else None}
    except OSError as e:
        out["error"] = str(e)
    finally:
        try:
            os.unlink(f)
        except OSError:
            pass
    return out


def bundle_info(bundle: Path) -> dict:
    m = bundle / "BUNDLE.sha256"
    out = {"bundle_sha256": sha256_file(m) if m.is_file() else None}
    if m.is_file():
        bad = []
        for line in m.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line[:64], line[66:]
            p = bundle / rel
            if not p.is_file():
                bad.append(f"missing {rel}")
            elif sha256_file(p) != digest.lower():
                bad.append(f"hash {rel}")
        out["bundle_files_ok"] = not bad
        out["bundle_problems"] = bad
    return out


def collect(run: str, reason: str, bundle: Path, block=None, rclone="/usr/local/bin/rclone",
            scratch=Path("/var/tmp/twr"), quick=False) -> dict:
    start = clocks()
    rec = {"record": "hostinfo", "run": run, "reason": reason, "block": block,
           "start_mono_ns": start["mono_ns"], "start_real_ns": start["real_ns"],
           "boot_id": boot_id()}
    rec["rclone_path"] = rclone
    if os.path.isfile(rclone):
        rec["rclone_sha256"] = sha256_file(rclone)
        rec["rclone_version"] = run_cmd([rclone, "version"])
    else:
        rec["rclone_sha256"] = None
        rec["rclone_version"] = None
    rec["os"] = os_release()
    un = platform.uname()
    rec["kernel"] = {"system": un.system, "release": un.release, "version": un.version, "machine": un.machine}
    rec["fuse3"] = {"fusermount3": run_cmd(["fusermount3", "--version"]),
                    "dpkg": run_cmd(["dpkg-query", "-W", "-f", "${Version}", "fuse3"])}
    rec["python"] = sys.version.split()[0]
    rec["cpu"] = cpu_info()
    rec["memory"] = mem_info()
    rec["disk"] = disk_info(["/", "/home/user", str(scratch)] if os.name == "posix" else [str(scratch)])
    rec["uptime_s"] = None
    up = read_text("/proc/uptime")
    if up:
        try:
            rec["uptime_s"] = float(up.split()[0])
        except (ValueError, IndexError):
            pass
    rec["clock"] = clock_info()
    rec.update(bundle_info(bundle))
    if quick:
        rec["cpu_test"] = None
        rec["disk_test"] = None
        rec["tests_skipped"] = True
    else:
        rec["cpu_test"] = cpu_test()
        rec["disk_test"] = disk_test(scratch)
    end = clocks()
    rec["end_mono_ns"] = end["mono_ns"]
    rec["end_real_ns"] = end["real_ns"]
    return rec


def append_jsonl(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=True) + "\n").encode("ascii")
    with open(path, "ab") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Append one host record to hostinfo.jsonl.")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--run", required=True)
    ap.add_argument("--reason", required=True)
    ap.add_argument("--bundle", required=True, type=Path)
    ap.add_argument("--block", type=int, default=None)
    ap.add_argument("--rclone", default="/usr/local/bin/rclone")
    ap.add_argument("--scratch", type=Path, default=Path("/var/tmp/twr"))
    ap.add_argument("--quick", action="store_true", help="skip the CPU and disk tests (unit tests only)")
    a = ap.parse_args(argv)
    try:
        rec = collect(a.run, a.reason, a.bundle, a.block, a.rclone, a.scratch, a.quick)
        append_jsonl(a.out, rec)
    except Exception as e:  # noqa: BLE001 - say why and exit non-zero
        print(f"hostinfo.py: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"written": str(a.out), "reason": a.reason, "boot_id": rec.get("boot_id")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
