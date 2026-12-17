#!/usr/bin/env python3
"""For every scored Part A trial at write-back 5 s: the longest stretch of S3 readings (queued,
uploading and errored all 0) after time zero that began and was still seen before L.

Usage: python false_quiet.py <evidence folder with the run folders> <analyse.py output folder>
"""
import collections
import csv
import gzip
import json
import sys

ev, an = sys.argv[1:3]
trials = {}
for r in csv.DictReader(open(an + "/trials.csv")):
    trials.setdefault(r["trial_id"], r)
out = collections.defaultdict(list)
for t in trials.values():
    if t["kind"] != "a" or t["write_back_s"] != "5" or not t["ended_as"].startswith("scored"):
        continue
    d = f"{ev}/{t['run']}/trials/{t['trial_id']}/"
    t0 = json.load(open(d + "trial.json"))["t0_mono_ns"]
    low = t0 + float(t["L_rel_ms"]) * 1e6
    start, worst, seen = None, 0.0, False
    for line in gzip.open(d + "polls.jsonl.gz", "rt"):
        p = json.loads(line)
        if p.get("call") != "vfs/stats" or p["send_mono_ns"] < t0:
            continue
        c = (p.get("body") or {}).get("diskCache") or {}
        if not p.get("ok") or "uploadsQueued" not in c:
            start = None
        elif c["uploadsQueued"] == 0 and c["uploadsInProgress"] == 0 and c["erroredFiles"] == 0:
            start = p["send_mono_ns"] if start is None else start
            if p["recv_mono_ns"] < low:
                seen, worst = True, max(worst, (p["recv_mono_ns"] - start) / 1e9)
        else:
            start = None
    out[t["workload"]].append((seen, worst))
for k, v in sorted(out.items()):
    print(k, "trials", len(v), "with a false quiet", sum(s for s, _ in v), "longest s", round(max(w for _, w in v), 3))
