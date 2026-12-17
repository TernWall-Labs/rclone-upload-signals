#!/usr/bin/env python3
"""Writer: makes the trial's files from a seed and writes them through the mount.

Usage: writer.py --mnt <mnt> --trial <id> --workload large|small|rename|replace|none
                 --seed N --manifest manifest.jsonl --log writer.jsonl
                 --t0-file <file> [--notify-pids p1,p2]

Protocol on stdin/stdout with the runner:
  1. It generates every file's bytes from the seed, hashes them and writes
     manifest.jsonl. Then it prints "READY".
  2. It waits for a line "GO" on stdin, then writes.
  3. When the last close or rename has returned, it writes the t0 file,
     sends SIGUSR1 to each --notify-pids process, prints "T0 <mono> <real>"
     and logs {"op": "t0"}. With four writer processes this happens as soon as the
     last report is in, before the processes are reaped (review finding 18).
     On a file-operation error it logs {"op": "failed", "cause": "file_op"} and prints
     "FAILED <error>", exit code 1. If a writer process ends without a report (not a
     file-operation error, finding 25) it logs {"op": "failed", "cause": "process"} and
     prints "HARNESS <error>", exit code 2.

Workloads (INTERFACE.md): no fsync anywhere.
"""
import argparse
import errno
import hashlib
import os
import random
import signal
import sys
import time

import twrlib

MiB = 1 << 20
REPLACE_WAITS = [0.5, 5.5, 0.5, 5.5, 0.5]


def chunk(seed, path, version, idx, n):
    key = hashlib.sha256(("%s|%s|%s|%d" % (seed, path, version, idx)).encode()).digest()
    return random.Random(int.from_bytes(key[:8], "big")).randbytes(n)


def plan(workload, trial):
    """List of jobs per writer process. A job is (kind, relpath, nchunks, chunk_size, extra)."""
    if workload == "large":
        return [[("new", "%s/f0001.bin" % trial, 512, MiB, None)]]
    if workload == "small":
        return [[("new", "%s/f%04d.bin" % (trial, w * 125 + i + 1), 1, 64 * 1024, None)
                 for i in range(125)] for w in range(4)]
    if workload == "rename":
        return [[("rename", "%s/f%04d.bin" % (trial, i + 1), 1, MiB, None) for i in range(100)]]
    if workload == "replace":
        return [[("replace", "%s/f0001.bin" % trial, 64, MiB, v) for v in range(1, 7)]]
    if workload == "none":
        return [[]]
    raise SystemExit("unknown workload %r" % workload)


def content_hash(seed, path, version, n, size):
    h = hashlib.sha256()
    for i in range(n):
        h.update(chunk(seed, path, version, i, size))
    return h.hexdigest()


def errtxt(e):
    name = errno.errorcode.get(getattr(e, "errno", None) or 0, "")
    return "%s %s: %s" % (type(e).__name__, name, e)


class Log:
    def __init__(self, path, writer):
        self.j = twrlib.Jsonl(path)
        self.w = writer

    def op(self, op, path, version, s, e, error=None, **extra):
        rec = {"writer": self.w, "op": op, "path": path, "version": version,
               "start_mono_ns": s[0], "start_real_ns": s[1], "end_mono_ns": e[0], "end_real_ns": e[1],
               "error": error}
        rec.update(extra)
        self.j.write(rec)


def run_jobs(w, jobs, a, hashes):
    """Runs one writer's jobs. Returns (ok, last_end_clocks, error)."""
    log = Log(a.log, w)
    last = None
    for ji, (kind, rel, n, size, version) in enumerate(jobs):
        target = rel + ".tmp" if kind == "rename" else rel
        ap = os.path.join(a.mnt, target)
        flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if kind == "replace" else os.O_EXCL)
        s = twrlib.clocks()
        try:
            fd = os.open(ap, flags, 0o644)
        except OSError as e:
            log.op("open", target, version, s, twrlib.clocks(), errtxt(e))
            return False, last, "open %s: %s" % (target, errtxt(e))
        log.op("open", target, version, s, twrlib.clocks())
        s = twrlib.clocks()
        try:
            for i in range(n):
                b = memoryview(chunk(a.seed, rel, version, i, size))
                off = 0
                while off < len(b):
                    off += os.write(fd, b[off:])
        except OSError as e:
            log.op("write", target, version, s, twrlib.clocks(), errtxt(e))
            try:
                os.close(fd)
            except OSError:
                pass
            return False, last, "write %s: %s" % (target, errtxt(e))
        log.op("write", target, version, s, twrlib.clocks(), size=n * size,
               sha256=hashes[(rel, version)])
        s = twrlib.clocks()
        try:
            os.close(fd)
        except OSError as e:
            log.op("close", target, version, s, twrlib.clocks(), errtxt(e))
            return False, last, "close %s: %s" % (target, errtxt(e))
        last = twrlib.clocks()
        log.op("close", target, version, s, last)
        if kind == "rename":
            s = twrlib.clocks()
            try:
                os.rename(ap, os.path.join(a.mnt, rel))
            except OSError as e:
                log.op("rename", target, version, s, twrlib.clocks(), errtxt(e), to=rel)
                return False, last, "rename %s: %s" % (target, errtxt(e))
            last = twrlib.clocks()
            log.op("rename", target, version, s, last, to=rel)
        if kind == "replace" and version <= len(REPLACE_WAITS):
            s = twrlib.clocks()
            time.sleep(REPLACE_WAITS[version - 1])
            log.op("sleep", target, version, s, twrlib.clocks(), seconds=REPLACE_WAITS[version - 1])
    return True, last, None


def collect_reports(f, n):
    """Reads report lines from the writer processes until n are in. Returns the list of
    (ok, last_clocks, error). Stops early only at end of file (a process died without a
    report). It does not wait for the processes to end."""
    results = []
    while len(results) < n:
        raw = f.readline()
        if not raw:
            break
        parts = raw.decode().rstrip("\n").split(" ", 4)
        ok, lm, lr = parts[1] == "1", int(parts[2]), int(parts[3])
        results.append((ok, (lm, lr) if lm else None, parts[4] if len(parts) > 4 else ""))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mnt", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--workload", required=True)
    ap.add_argument("--seed", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--t0-file", required=True)
    ap.add_argument("--notify-pids", default="")
    a = ap.parse_args()

    jobs = plan(a.workload, a.trial)
    # 1. Prepare: hash every file (and every replace version) from the bytes generated.
    hashes = {}
    final = {}
    for wjobs in jobs:
        for kind, rel, n, size, version in wjobs:
            h = content_hash(a.seed, rel, version, n, size)
            hashes[(rel, version)] = h
            final[rel] = (n * size, h)  # the last version wins
    man = twrlib.Jsonl(a.manifest)
    for rel in sorted(final):
        man.write({"path": rel, "size": final[rel][0], "sha256": final[rel][1]})
    man.close()
    sys.stdout.write("READY %d\n" % len(final))
    sys.stdout.flush()

    line = sys.stdin.readline()
    if line.strip() != "GO":
        twrlib.die("writer: expected GO, got %r" % line)

    results = []  # (ok, last, err)
    if len(jobs) == 1:
        results.append(run_jobs(0, jobs[0], a, hashes))
    else:
        # One process per writer. They all start from one pipe closing.
        go_r, go_w = os.pipe()
        res_r, res_w = os.pipe()
        kids = []
        for w, wjobs in enumerate(jobs):
            pid = os.fork()
            if pid == 0:
                os.close(go_w)
                os.close(res_r)
                twrlib.libc().prctl(twrlib.PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
                os.read(go_r, 1)
                ok, last, err = run_jobs(w, wjobs, a, hashes)
                msg = "%d %d %d %d %s\n" % (w, 1 if ok else 0, last[0] if last else 0,
                                            last[1] if last else 0, (err or "").replace("\n", " "))
                os.write(res_w, msg.encode())
                os._exit(0 if ok else 1)
            kids.append(pid)
        os.close(go_r)
        os.close(res_w)
        os.close(go_w)  # start all writers
        res_f = os.fdopen(res_r, "rb")
        results = collect_reports(res_f, len(jobs))
        if len(results) == len(jobs) and all(r[0] for r in results):
            report_t0(a, results)          # before reaping: notify at once (finding 18)
            reap(kids, res_f)
            return
        reap(kids, res_f)
        if len(results) < len(jobs):
            # finding 25: not a file-operation error, a harness failure
            log = Log(a.log, None)
            m, r = twrlib.clocks()
            msg = "%d of %d writer processes ended without a report" % (len(jobs) - len(results), len(jobs))
            log.j.write({"writer": None, "op": "failed", "cause": "process", "error": msg,
                         "mono_ns": m, "real_ns": r})
            sys.stdout.write("HARNESS %s\n" % msg)
            sys.stdout.flush()
            sys.exit(2)

    log = Log(a.log, None)
    errs = [r[2] for r in results if not r[0]]
    if errs:
        m, r = twrlib.clocks()
        log.j.write({"writer": None, "op": "failed", "cause": "file_op", "error": "; ".join(errs)[:2000],
                     "mono_ns": m, "real_ns": r})
        sys.stdout.write("FAILED %s\n" % "; ".join(errs).replace("\n", " ")[:2000])
        sys.stdout.flush()
        sys.exit(1)
    report_t0(a, results)


def reap(kids, res_f):
    for pid in kids:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
    res_f.close()


def report_t0(a, results):
    """Time zero is the last successful close or rename of any writer process."""
    log = Log(a.log, None)
    lasts = [r[1] for r in results if r[1]]
    if lasts:
        t0 = max(lasts)
    else:  # nothing written (no_writes control): time zero is now
        t0 = twrlib.clocks()
    nm, nr = twrlib.clocks()
    with open(a.t0_file + ".tmp", "w") as f:
        f.write("%d %d\n" % t0)
    os.replace(a.t0_file + ".tmp", a.t0_file)
    for p in [x for x in a.notify_pids.split(",") if x.strip()]:
        try:
            os.kill(int(p), signal.SIGUSR1)
        except (ProcessLookupError, ValueError):
            pass
    rm, rr = twrlib.clocks()
    sys.stdout.write("T0 %d %d\n" % t0)
    sys.stdout.flush()
    log.j.write({"writer": None, "op": "t0", "t0_mono_ns": t0[0], "t0_real_ns": t0[1],
                 "notify_start_mono_ns": nm, "reported_mono_ns": rm, "reported_real_ns": rr, "error": None})
    log.j.close()


if __name__ == "__main__":
    main()
