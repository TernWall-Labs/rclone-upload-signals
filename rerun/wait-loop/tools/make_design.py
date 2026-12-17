#!/usr/bin/env python3
"""Writes design.jsonl for the wait-loop test. Deterministic: seed 20261216.

Usage: python make_design.py <out design.jsonl> [--run w01]
"""
import json
import random
import sys

RUN = "w01"
if "--run" in sys.argv:
    RUN = sys.argv[sys.argv.index("--run") + 1]
WORKLOADS = ["large", "small", "rename", "replace"]
BACKENDS = ["healthy", "slow", "stopped"]
REPS = 10
KILL_REPS = (1, 2)            # 2 per cell -> 24 stop-test trials


def main():
    rnd = random.Random(20261216)
    rows = []
    for wl in WORKLOADS:
        for be in BACKENDS:
            for rep in range(1, REPS + 1):
                rows.append({"kind": "m", "workload": wl, "backend": be, "rep": rep, "loop": "v2",
                             "bash": "host", "kill": rep in KILL_REPS})
            rows.append({"kind": "u", "workload": wl, "backend": be, "rep": 1, "loop": "v2",
                         "bash": "minimal", "kill": False})
    for i in range(3):
        rows.append({"kind": "k", "control": "lie", "workload": "large", "backend": "stopped", "rep": i + 1,
                     "loop": "v2-lie", "bash": "host", "kill": False})
    for i in range(10):
        rows.append({"kind": "k", "control": "hold0", "workload": "replace", "backend": "healthy", "rep": i + 1,
                     "loop": "v2-hold0", "bash": "host", "kill": False})
    for i in range(3):
        rows.append({"kind": "k", "control": "no_writes", "workload": "none", "backend": "healthy", "rep": i + 1,
                     "loop": "v2", "bash": "host", "kill": False})
    rnd.shuffle(rows)
    # v2 failure cases (orchestrator, 16 December 2026), at least 3 each, run first
    f = []
    for i in range(3):
        f.append({"case": "not_running", "behaviour": "no_rclone", "workload": None, "backend": None,
                  "loop": "v2-limit20", "loop_deadline_s": 60, "expect": "exit1_message"})
        f.append({"case": "killed_part_way", "behaviour": "rclone_dies", "workload": "large", "backend": "healthy",
                  "kill_rclone_at_s": [2.0, 3.5, 5.5][i], "loop": "v2-limit30", "loop_deadline_s": 90,
                  "expect": "exit1_message"})
        f.append({"case": "wrong_port", "behaviour": "wrong_port", "workload": "small", "backend": "healthy",
                  "loop": "v2-port5579-limit30", "loop_deadline_s": 90, "expect": "exit1_message"})
        f.append({"case": "two_mounts_unnamed", "behaviour": "two_mounts", "workload": "small", "backend": "healthy",
                  "loop": "v2-limit30", "loop_deadline_s": 90, "expect": "exit1_message"})
        f.append({"case": "two_mounts_named", "behaviour": "two_mounts", "workload": "small", "backend": "healthy",
                  "loop": "v2-named", "loop_deadline_s": 300, "expect": "exit0_complete"})
        f.append({"case": "strict_as_given_not_running", "behaviour": "no_rclone", "workload": None, "backend": None,
                  "loop": "strict-v2-as-given-limit20", "loop_deadline_s": 60, "expect": "record_only"})
        f.append({"case": "strict_v2_not_running", "behaviour": "no_rclone", "workload": None, "backend": None,
                  "loop": "strict-v2-limit20", "loop_deadline_s": 60, "expect": "exit1_message"})
        f.append({"case": "strict_v2_healthy", "behaviour": "strict_ok", "workload": "small", "backend": "healthy",
                  "loop": "strict-v2", "loop_deadline_s": 300, "expect": "exit0_complete_after"})
    for r in f:
        r.update({"kind": "f", "bash": "host", "kill": False, "rep": 1})
    beh = [
        {"behaviour": "keeps_writing", "write_mode": "open", "workload": "keep_open", "backend": "healthy",
         "loop": "v2", "loop_deadline_s": 300},
        {"behaviour": "keeps_writing", "write_mode": "rewrite", "workload": "keep_rewrite", "backend": "healthy",
         "loop": "v2", "loop_deadline_s": 300},
        {"behaviour": "rc_defaults", "workload": "small", "backend": "healthy", "loop": "v2-limit60",
         "loop_deadline_s": 120},
        {"behaviour": "never_back", "workload": "large", "backend": "stopped", "never_restore": True,
         "loop": "v2", "loop_deadline_s": 300},
        {"behaviour": "never_back", "workload": "small", "backend": "stopped", "never_restore": True,
         "loop": "v2", "loop_deadline_s": 300},
    ]
    for b in beh:
        b.update({"kind": "x", "bash": "host", "kill": False, "rep": 1})
    rows = f + rows + beh
    counters = {}
    out = []
    for order, r in enumerate(rows, 1):
        k = r["kind"]
        counters[k] = counters.get(k, 0) + 1
        r = dict(r)
        r["trial_id"] = "twl-%s-%s%03d" % (RUN, k, counters[k])
        r["run"] = RUN
        r["order"] = order
        r["seed"] = rnd.randrange(1, 2 ** 31)
        r.setdefault("control", None)
        r.setdefault("behaviour", None)
        out.append(r)
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as f:
        for r in out:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    kinds = {}
    for r in out:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    print(len(out), kinds)


if __name__ == "__main__":
    main()
