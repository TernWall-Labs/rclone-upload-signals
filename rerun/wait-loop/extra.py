#!/usr/bin/env python3
"""Extra facts from the raw records, written after the results were seen (not part of the
pass rule). Python 3 standard library only.

Usage: python extra.py <results dir> <out.txt>

1. never_back trials: what vfs/stats said (from the 1-a-second poller) at set times.
2. Every trial of kinds m, u and k: the first answer the loop got, how long after time zero
   (trace time from EPOCHREALTIME minus time zero on the real clock) and its value. This shows
   whether the loop ever saw the short false zero right after the last close.
"""
import glob
import json
import os
import sys


def jl(p):
    return [json.loads(l) for l in open(p, "rb") if l.strip()] if os.path.exists(p) else []


def first_answer(tdir, t0_real_ns):
    p = os.path.join(tdir, "loop.trace")
    if not os.path.exists(p):
        return None
    for raw in open(p, "rb"):
        line = raw.decode("utf-8", "replace").rstrip("\n")
        if line.startswith("+") and " zero=" in line:
            ts, rest = line.split(" ", 1)
            try:
                t = float(ts.lstrip("+").replace(",", "."))
            except ValueError:
                return None
            return (t * 1e9 - t0_real_ns) / 1e6, rest.split("=", 1)[1]
    return None


def main():
    res, out = sys.argv[1], sys.argv[2]
    L = []
    L.append("== never_back: vfs/stats from the poller")
    for tdir in sorted(glob.glob(os.path.join(res, "trials", "*"))):
        T = json.load(open(os.path.join(tdir, "trial.json")))
        if T.get("behaviour") != "never_back":
            continue
        t0 = T["t0"]["mono_ns"]
        st = [r for r in jl(os.path.join(tdir, "polls.jsonl")) if r.get("call") == "vfs/stats" and r.get("ok")]
        for target in (1, 6, 30, 60, 120, 200, 299):
            c = [r for r in st if r["send_mono_ns"] >= t0 + target * 1e9]
            if c:
                dc = (c[0]["body"] or {}).get("diskCache", {})
                L.append("%s %s t+%.1fs uploadsQueued %s uploadsInProgress %s erroredFiles %s" % (
                    T["trial_id"], T["workload"], (c[0]["send_mono_ns"] - t0) / 1e9, dc.get("uploadsQueued"),
                    dc.get("uploadsInProgress"), dc.get("erroredFiles")))
        last = st[-1] if st else None
        if last:
            dc = (last["body"] or {}).get("diskCache", {})
            L.append("%s last poll t+%.1fs uploadsQueued %s uploadsInProgress %s erroredFiles %s" % (
                T["trial_id"], (last["send_mono_ns"] - t0) / 1e9, dc.get("uploadsQueued"),
                dc.get("uploadsInProgress"), dc.get("erroredFiles")))
    L.append("")
    L.append("== first answer the loop got after time zero (kinds m, u, k)")
    by = {}
    for tdir in sorted(glob.glob(os.path.join(res, "trials", "*"))):
        T = json.load(open(os.path.join(tdir, "trial.json")))
        if T.get("kind") not in ("m", "u", "k") or not T.get("t0"):
            continue
        fa = first_answer(tdir, T["t0"]["real_ns"])
        key = (T["kind"], T.get("control") or T.get("workload"))
        by.setdefault(key, []).append(fa)
    for key in sorted(by, key=str):
        vals = [v for v in by[key] if v]
        ms = sorted(v[0] for v in vals)
        counts = {}
        for v in vals:
            counts[v[1]] = counts.get(v[1], 0) + 1
        L.append("%s %s trials %d first answer ms after t0: min %.1f max %.1f values %s" % (
            key[0], key[1], len(by[key]), ms[0] if ms else -1, ms[-1] if ms else -1, counts))
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
