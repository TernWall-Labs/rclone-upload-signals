#!/usr/bin/env python3
"""A program that keeps writing, for the behaviour tests of the wait loop.

Usage: keep_writing.py --mnt M --trial T --mode open|rewrite --seed N
                       --manifest manifest.jsonl --log writer.jsonl

Protocol (same shape as writer.py):
  prints "READY n" after the manifest is written, waits for "GO" on stdin,
  writes file A (16 MiB, one open-write-close), prints "T0 <mono> <real>" when A's close
  returned (the harness starts the loop then), then keeps writing file B for 60 s:
    open:    B is opened once and gets 1 MiB every 1 s for 60 s, then closed.
    rewrite: B (1 MiB) is opened with truncate, written and closed every 2 s, 30 times.
  prints "END <mono> <real>" when B's last close returned, and exits 0.
The manifest holds A and the final B. Bytes come from the seed, as in writer.py.
"""
import argparse
import hashlib
import os
import random
import sys
import time

import twrlib

MiB = 1 << 20


def chunk(seed, path, version, idx, n):
    key = hashlib.sha256(("%s|%s|%s|%d" % (seed, path, version, idx)).encode()).digest()
    return random.Random(int.from_bytes(key[:8], "big")).randbytes(n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mnt", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--mode", required=True, choices=["open", "rewrite"])
    ap.add_argument("--seed", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    A = "%s/a.bin" % a.trial
    B = "%s/b.bin" % a.trial
    nA = 16
    if a.mode == "open":
        b_versions = [None]
        b_chunks = 60
    else:
        b_versions = list(range(1, 31))
        b_chunks = 1
    hA = hashlib.sha256()
    for i in range(nA):
        hA.update(chunk(a.seed, A, None, i, MiB))
    hB = hashlib.sha256()
    for i in range(b_chunks):
        hB.update(chunk(a.seed, B, b_versions[-1], i, MiB))
    man = twrlib.Jsonl(a.manifest)
    man.write({"path": A, "size": nA * MiB, "sha256": hA.hexdigest()})
    man.write({"path": B, "size": b_chunks * MiB, "sha256": hB.hexdigest()})
    man.close()
    log = twrlib.Jsonl(a.log)
    print("READY 2", flush=True)
    if sys.stdin.readline().strip() != "GO":
        twrlib.die("keep_writing: expected GO")

    def step(op, path, fn, **kw):
        m0, r0 = twrlib.clocks()
        res = fn()
        m1, r1 = twrlib.clocks()
        log.write(dict({"op": op, "path": path, "start_mono_ns": m0, "start_real_ns": r0,
                        "end_mono_ns": m1, "end_real_ns": r1}, **kw))
        return res, (m1, r1)

    pa = os.path.join(a.mnt, A)
    pb = os.path.join(a.mnt, B)
    fd, _ = step("open", A, lambda: os.open(pa, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
    for i in range(nA):
        os.write(fd, chunk(a.seed, A, None, i, MiB))
    _, t0 = step("close", A, lambda: os.close(fd))
    log.write({"op": "t0", "t0_mono_ns": t0[0], "t0_real_ns": t0[1]})
    print("T0 %d %d" % t0, flush=True)

    if a.mode == "open":
        fdb, _ = step("open", B, lambda: os.open(pb, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        start = time.monotonic()
        for i in range(b_chunks):
            step("write", B, lambda: os.write(fdb, chunk(a.seed, B, None, i, MiB)), idx=i)
            nxt = start + (i + 1) * 1.0
            time.sleep(max(0.0, nxt - time.monotonic()))
        _, end = step("close", B, lambda: os.close(fdb))
    else:
        start = time.monotonic()
        for k, v in enumerate(b_versions):
            fdb, _ = step("open", B, lambda: os.open(pb, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644), version=v)
            os.write(fdb, chunk(a.seed, B, v, 0, MiB))
            _, end = step("close", B, lambda: os.close(fdb), version=v)
            nxt = start + (k + 1) * 2.0
            if k + 1 < len(b_versions):
                time.sleep(max(0.0, nxt - time.monotonic()))
    log.write({"op": "end", "end_mono_ns": end[0], "end_real_ns": end[1]})
    print("END %d %d" % end, flush=True)
    log.close()


if __name__ == "__main__":
    main()
