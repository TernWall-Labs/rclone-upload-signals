#!/usr/bin/env python3
"""Heartbeat: one line every 100 ms with both clocks, until SIGTERM.

Usage: heartbeat.py --out heartbeat.jsonl --disk-path /var/tmp --peak-file <json>

It also keeps the peak used bytes of the file system that holds --disk-path
and rewrites --peak-file about once a second (for the trial's disk record).
"""
import argparse
import json
import os
import signal
import time

import twrlib


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--interval-ms", type=int, default=100)
    ap.add_argument("--disk-path", default="/var/tmp")
    ap.add_argument("--peak-file", default=None)
    a = ap.parse_args()

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    out = twrlib.Jsonl(a.out)
    step = a.interval_ms * 1_000_000
    seq = 0
    start_used = None
    peak = 0
    last_peak_write = 0
    nxt = twrlib.mono()
    while not stop:
        m, r = twrlib.clocks()
        out.write({"seq": seq, "mono_ns": m, "real_ns": r})
        seq += 1
        try:
            st = os.statvfs(a.disk_path)
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
            if start_used is None:
                start_used = used
            peak = max(peak, used)
        except OSError:
            pass
        if a.peak_file and m - last_peak_write > 1_000_000_000:
            last_peak_write = m
            tmp = a.peak_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"fs_path": a.disk_path, "fs_used_start_bytes": start_used,
                           "fs_used_peak_bytes": peak, "at_mono_ns": m}, f)
            os.replace(tmp, a.peak_file)
        nxt += step
        d = nxt - twrlib.mono()
        if d > 0:
            time.sleep(d / 1e9)
        else:
            nxt = twrlib.mono()
    if a.peak_file:
        with open(a.peak_file, "w") as f:
            json.dump({"fs_path": a.disk_path, "fs_used_start_bytes": start_used,
                       "fs_used_peak_bytes": peak, "at_mono_ns": twrlib.mono()}, f)
    out.close()


if __name__ == "__main__":
    main()
