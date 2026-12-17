#!/usr/bin/env python3
"""Poller: calls vfs/stats, vfs/queue and core/stats on the mount's
remote-control API, one cycle every interval, and logs each call whole.

Usage: poller.py --port P --out polls.jsonl [--host 127.0.0.1]
                 [--interval-ms 100] [--timeout-ms 500] [--tag poll] [--cycle-start 0]

SIGUSR1: send one cycle at once with "t0": true (once). If a cycle is in
progress, the t0 cycle starts as soon as it ends (every cycle keeps its three
calls). The periodic schedule then starts again from the t0 cycle (review
finding 18). The t0 lines carry "t0_signal_mono_ns", when the signal arrived, so
the delay to the first send is on record.
SIGTERM: stop after the current cycle. Every cycle holds each of its three calls once
(ruling 85), so a stop never leaves a short cycle.

Every request carries the header X-Twr-Poll: <cycle>-<pos>, and every line carries the same
value as poll_id (ruling 85): in the lie control the proxy logs it too, so each poll is
matched to exactly one proxy line (ruling 79).
"""
import argparse
import os
import select
import signal

import twrlib

CALLS = ["vfs/stats", "vfs/queue", "core/stats"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--interval-ms", type=int, default=100)
    ap.add_argument("--timeout-ms", type=int, default=500)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--cycle-start", type=int, default=0)
    a = ap.parse_args()

    flags = {"stop": False, "t0": False, "t0_done": False, "t0_signal": None}
    rfd, wfd = os.pipe()
    os.set_blocking(wfd, False)
    os.set_blocking(rfd, False)
    signal.set_wakeup_fd(wfd)

    def on_term(*_):
        flags["stop"] = True

    def on_t0(*_):
        if not flags["t0_done"]:
            flags["t0"] = True
            if flags["t0_signal"] is None:
                flags["t0_signal"] = twrlib.mono()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    signal.signal(signal.SIGUSR1, on_t0)

    out = twrlib.Jsonl(a.out)
    rc = twrlib.RcClient(a.host, a.port, a.timeout_ms / 1000.0)
    step = a.interval_ms * 1_000_000
    cycle = a.cycle_start
    next_start = twrlib.mono()
    while not flags["stop"]:
        is_t0 = False
        if flags["t0"]:
            is_t0 = True
            flags["t0"] = False
            flags["t0_done"] = True
        else:
            wait = next_start - twrlib.mono()
            if wait > 0:
                select.select([rfd], [], [], wait / 1e9)
                try:
                    os.read(rfd, 512)
                except BlockingIOError:
                    pass
                continue  # re-check flags and the clock
        k = cycle % 3
        order = CALLS[k:] + CALLS[:k]
        cycle_start = twrlib.mono()
        for pos, call in enumerate(order):
            poll_id = "%d-%d" % (cycle, pos)
            res = rc.call(call, headers={"X-Twr-Poll": poll_id})
            res.pop("_raw_body", None)
            rec = {"cycle": cycle, "pos": pos, "call": call, "t0": is_t0, "poll_id": poll_id}
            if is_t0:
                rec["t0_signal_mono_ns"] = flags["t0_signal"]
            rec.update(res)
            if a.tag:
                rec["kind"] = a.tag
            out.write(rec)
        cycle += 1
        now = twrlib.mono()
        if is_t0:
            next_start = cycle_start + step   # the schedule starts again from the t0 cycle
        else:
            next_start += step
        if next_start < now:
            next_start = now
    rc.close()
    out.close()


if __name__ == "__main__":
    main()
