#!/usr/bin/env python3
"""Checks claims 1 to 7 of plan.md "The confirming run" against analyse.py's trials.csv, and
compares every remote file with the wrong content with the writer's earlier versions.

Usage: python check_claims.py <evidence folder with the run folders> <analyse.py output folder>
"""
import collections
import csv
import gzip
import json
import os
import sys

ev, an = sys.argv[1:3]
rows = list(csv.DictReader(open(an + "/trials.csv")))
rows = [r for r in rows if r["ended_as"].startswith("scored")]
trials = {}
for r in rows:
    trials.setdefault(r["trial_id"], r)
A = [r for r in rows if r["kind"] == "a"]


def outcome(wb, sig):
    c = collections.defaultdict(collections.Counter)
    for r in A:
        if r["write_back_s"] == wb and r["signal"] == sig:
            c[r["workload"]][r["outcome"]] += 1
    return {w: dict(v) for w, v in sorted(c.items())}


print("1. wb5 S4", outcome("5", "S4"))
print("2. wb5 S1", outcome("5", "S1"))
print("   wb5 S2", outcome("5", "S2"))
for s in ("S0", "S1", "S2", "S3", "S5"):
    print("3. wb0", s, outcome("0", s))
for s in ("S4", "S6"):
    print("4. wb0", s, outcome("0", s))
ren = [t for t in trials.values() if t["kind"] == "a" and t["workload"] == "rename" and t["write_back_s"] == "0"]
print("5. wb0 rename trials", len(ren), "complete at the end", sum(t["remote_complete_at_end"] == "True" for t in ren))
B = [t for t in trials.values() if t["kind"] == "b"]
aimed = [t for t in B if t["run"].startswith("c") and int(t["block"]) >= 8]
whole = [t for t in B if t not in aimed]


def lost(ts):
    return [t for t in ts if t["complete_after_restart"] == "False"]


for name, ts in (("whole", whole), ("targeted", aimed)):
    w5 = [t for t in ts if t["write_back_s"] == "5"]
    print("6. wb5", name, "n", len(w5), "missing after the cut", sum(t["complete_after_cut"] == "False" for t in w5),
          "after the restart", len(lost(w5)))
z = [t for t in aimed if t["write_back_s"] == "0" and t["workload"] != "rename"]
print("7. wb0 targeted, not rename: n", len(z), "missing after the cut",
      sum(t["complete_after_cut"] == "False" for t in z), "after the restart", len(lost(z)))
n = collections.Counter((t["workload"], t["cache_mode"], t["backend"]) for t in z)
for k, v in sorted(n.items()):
    print("   ", k, sum((t["workload"], t["cache_mode"], t["backend"]) == k for t in lost(z)), "of", v)
zr = [t for t in aimed if t["write_back_s"] == "0" and t["workload"] == "rename"]
print("   wb0 targeted rename: n", len(zr), "after the restart", len(lost(zr)))
for t in lost(B):
    if t["workload"] == "rename":
        continue
    d = f"{ev}/{t['run']}/trials/{t['trial_id']}/"
    ver = {}
    for line in gzip.open(d + "writer.jsonl.gz", "rt"):
        w = json.loads(line)
        if w.get("op") == "write":
            ver.setdefault(w["path"], {})[w.get("sha256")] = w["version"]
    p = d + "restart.jsonl"
    recs = [json.loads(x) for x in (open(p) if os.path.exists(p) else gzip.open(p + ".gz", "rt"))]
    fin = [x for x in recs if x.get("kind") == "final"]
    done = fin[-1]
    got = [(ver.get(x["path"], {}).get(x["sha256"], "no version"), x["size"]) for x in fin if x.get("path")
           and x["sha256"] not in [None] and any(b["path"] == x["path"] for b in done["bad"])]
    log = gzip.open(d + "mount.log.gz", "rt", errors="replace").read().split("starting with parameters")[-1]
    print("   lost", t["trial_id"], t["workload"], t["cache_mode"], t["backend"], t["part_b_signal"], t["cut_action"],
          done["why_counts"], "bad files hold (version, size)", got[:3],
          "| restart log: corrupt metadata", log.count("corrupt metadata"), "copied", log.count("Copied"))
