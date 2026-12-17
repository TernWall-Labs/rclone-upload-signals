#!/usr/bin/env python3
"""Watcher: logs inotify events on remote/ and every folder under it.

Usage: watcher.py --remote <remote/> --out events.jsonl [--ready-file F]
                  [--ack-req F --ack-file F]

The reading thread only reads the kernel queue into memory. A second
thread writes the lines to disk, so writing the log does not slow reading.
SIGTERM stops it: it then reads every event the kernel still holds, and the
last line is {"watch": "stopped", "overflow": n, "errors": n, "drained": true, ...}.

A watch that could not be added is written as {"watch": "error", "path": ..., "error": ...}
and counted in "errors" (ruling 50). A failure of the writing thread ends the watcher
with exit code 1.

Acknowledgment (findings 22 and 26): on SIGUSR1 it reads the number in --ack-req, reads
every event the kernel holds, and once all of them are in events.jsonl it writes
--ack-file: {"seq": n, "ack_mono_ns": .., "last_event_read_mono_ns": .., "dirs": [...]}.
"dirs" lists every folder (relative to remote/, "" for remote/ itself) under watch.
The ack file is not evidence: it lives in the trial's scratch folder.
"""
import argparse
import collections
import json
import os
import select
import signal
import sys
import threading

import twrlib


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ready-file", default=None)
    ap.add_argument("--ack-req", default=None)
    ap.add_argument("--ack-file", default=None)
    a = ap.parse_args()
    remote = os.path.realpath(a.remote)

    stop = threading.Event()
    ack_wanted = []
    rfd, wfd = os.pipe()
    os.set_blocking(rfd, False)
    os.set_blocking(wfd, False)
    signal.set_wakeup_fd(wfd)
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGUSR1, lambda *_: ack_wanted.append(1))

    out = twrlib.Jsonl(a.out)
    q = collections.deque()
    cv = threading.Condition()
    done_reading = threading.Event()
    wt_failed = []

    def write_ack(item):
        tmp = a.ack_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({k: v for k, v in item.items() if k != "_ack"}, f)
        os.replace(tmp, a.ack_file)

    def writer_thread():
        try:
            while True:
                with cv:
                    while not q and not done_reading.is_set():
                        cv.wait(0.2)
                    items = []
                    while q:
                        items.append(q.popleft())
                    finished = done_reading.is_set() and not q
                for it in items:
                    if it.get("_ack"):
                        write_ack(it)   # every earlier event is already in events.jsonl
                    else:
                        out.write(it)
                if finished and not items:
                    return
        except Exception as e:  # noqa: BLE001 - reported through the exit code
            wt_failed.append("%s: %s" % (type(e).__name__, e))
            stop.set()

    wt = threading.Thread(target=writer_thread, daemon=False)
    wt.start()

    ino = twrlib.Inotify()
    overflow = 0
    n_events = 0
    errors = []
    last_read = [None]

    def enqueue(recs):
        with cv:
            q.extend(recs)
            cv.notify()

    def add_tree(path, rel):
        recs = []
        try:
            ino.add(path, rel)
        except OSError as e:
            errors.append(rel)
            m, r = twrlib.clocks()
            recs.append({"watch": "error", "path": rel, "error": str(e), "mono_ns": m, "real_ns": r})
            return recs
        try:
            for de in os.scandir(path):
                if de.is_dir(follow_symlinks=False):
                    recs += add_tree(de.path, os.path.join(rel, de.name) if rel else de.name)
        except FileNotFoundError:
            pass
        except OSError as e:
            errors.append(rel)
            m, r = twrlib.clocks()
            recs.append({"watch": "error", "path": rel, "error": "list: %s" % e, "mono_ns": m, "real_ns": r})
        return recs

    first = add_tree(remote, "")
    m, r = twrlib.clocks()
    enqueue([{"watch": "started", "remote": remote, "mono_ns": m, "real_ns": r,
              "pid": os.getpid(), "boot_id": twrlib.boot_id(), "errors": len(errors)}] + first)
    if a.ready_file:
        with open(a.ready_file, "w") as f:
            f.write("%d %d\n" % (m, r))

    def read_once():
        """Reads what the kernel holds now. Returns the number of events read."""
        nonlocal overflow, n_events
        evs = ino.read()
        if not evs:
            return 0
        m, r = twrlib.clocks()
        recs = []
        for wd, mask, cookie, name in evs:
            rel = ino.wd_path.get(wd, "?")
            if mask & twrlib.IN_Q_OVERFLOW:
                overflow += 1
            recs.append({"read_mono_ns": m, "read_real_ns": r, "dir": rel, "name": name,
                         "mask": twrlib.mask_names(mask), "cookie": cookie})
            if mask & twrlib.IN_ISDIR and mask & (twrlib.IN_CREATE | twrlib.IN_MOVED_TO):
                sub = os.path.join(remote, rel, name) if rel else os.path.join(remote, name)
                recs += add_tree(sub, os.path.join(rel, name) if rel else name)
            if mask & twrlib.IN_IGNORED:
                ino.forget(wd)
        n_events += len(evs)
        last_read[0] = m
        enqueue(recs)
        return len(evs)

    def drain():
        while read_once():
            pass

    poller = select.poll()
    poller.register(ino.fd, select.POLLIN)
    poller.register(rfd, select.POLLIN)
    acked = 0
    while not stop.is_set():
        poller.poll(200)
        try:
            while os.read(rfd, 512):
                pass
        except (BlockingIOError, OSError):
            pass
        drain()
        if ack_wanted and a.ack_file:
            del ack_wanted[:]
            try:
                with open(a.ack_req) as f:
                    n = int(f.read().strip() or 0)
            except (OSError, ValueError, TypeError):
                n = acked + 1
            drain()
            m, r = twrlib.clocks()
            acked = max(acked, n)
            enqueue([{"_ack": True, "seq": n, "ack_mono_ns": m, "ack_real_ns": r,
                      "last_event_read_mono_ns": last_read[0], "dirs": sorted(ino.path_wd)}])
    # ruling 50: read every event the kernel still holds before the stop line
    drained = True
    try:
        drain()
    except OSError:
        drained = False
    m, r = twrlib.clocks()
    with cv:
        q.append({"watch": "stopped", "overflow": overflow, "events": n_events, "mono_ns": m,
                  "real_ns": r, "errors": len(errors), "error_paths": errors[-20:], "drained": drained})
        done_reading.set()
        cv.notify()
    wt.join()
    out.close()
    ino.close()
    if wt_failed:
        sys.stderr.write("watcher: writing the log failed: %s\n" % wt_failed[0])
        sys.exit(1)


if __name__ == "__main__":
    main()
