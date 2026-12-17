#!/usr/bin/env python3
"""Runs every trial of design.jsonl in order, one at a time. Resumable. Runs as root.

Usage: run_loops.py --bundle B --results R [--trial-timeout 900] [--stop-after-s S]

- A trial with a line in done.jsonl is never run again.
- A file STOP in R makes it stop before the next trial.
- --stop-after-s: no new trial starts after this many seconds since this runner started
  (protects the included hours). The trials not run are listed in NOT_RUN.
- After each trial: leftover processes of the trial and its network namespace are removed.
- Writes DONE when every trial has a line.
It never scores anything.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

import twrlib


def cleanup(tid):
    out = []
    data = "/var/tmp/twl/" + tid
    for pid_s in os.listdir("/proc"):
        if not pid_s.isdigit():
            continue
        cmd = twrlib.pid_cmdline(int(pid_s)) or ""
        if data in cmd and int(pid_s) != os.getpid():
            try:
                os.kill(int(pid_s), signal.SIGKILL)
                out.append({"killed": int(pid_s), "cmd": cmd[:200]})
            except ProcessLookupError:
                pass
    mnt = data + "/mnt"
    if twrlib.mount_present(mnt):
        out.append({"fusermount_uz": twrlib.run_cmd(["fusermount3", "-uz", mnt])["exit"]})
    for n in os.listdir("/run/netns") if os.path.isdir("/run/netns") else []:
        if n.startswith("twrns-"):
            pids = twrlib.run_cmd(["ip", "netns", "pids", n])["stdout"].split()
            for p in pids:
                try:
                    os.kill(int(p), signal.SIGKILL)
                    out.append({"killed_in_netns": int(p)})
                except (ProcessLookupError, ValueError):
                    pass
            out.append({"netns_del": n, "exit": twrlib.run_cmd(["ip", "netns", "del", n])["exit"]})
    if os.path.isdir(data) and not twrlib.mount_present(mnt):
        subprocess.run(["rm", "-rf", "--one-file-system", data])
        out.append({"removed": data})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--results", required=True)
    ap.add_argument("--trial-timeout", type=int, default=900)
    ap.add_argument("--stop-after-s", type=int, default=None)
    a = ap.parse_args()
    started = time.monotonic()
    design = twrlib.read_jsonl(os.path.join(a.results, "design.jsonl"))
    done_path = os.path.join(a.results, "done.jsonl")
    done = {r["trial_id"] for r in twrlib.read_jsonl(done_path)} if os.path.exists(done_path) else set()
    dj = twrlib.Jsonl(done_path)
    os.makedirs(os.path.join(a.results, "trials"), exist_ok=True)
    for rec in design:
        tid = rec["trial_id"]
        if tid in done:
            continue
        if os.path.exists(os.path.join(a.results, "STOP")):
            print("STOP file present; stopping", flush=True)
            return 3
        if a.stop_after_s is not None and time.monotonic() - started > a.stop_after_s:
            left = [r["trial_id"] for r in design if r["trial_id"] not in done]
            with open(os.path.join(a.results, "NOT_RUN"), "w") as f:
                f.write("\n".join(left) + "\n")
            print("time limit reached; %d trials not run" % len(left), flush=True)
            return 4
        m0, r0 = twrlib.clocks()
        if os.path.exists(os.path.join(a.results, "trials", tid)):
            # a trial that started before a restart of this runner: closed, not run again
            dj.write({"trial_id": tid, "runner_state": "interrupted_before", "start_real_ns": r0})
            done.add(tid)
            continue
        argv = [sys.executable, "-B", os.path.join(a.bundle, "loop_trial.py"), "--design",
                os.path.join(a.results, "design.jsonl"), "--trial", tid, "--results", a.results,
                "--bundle", a.bundle]
        try:
            cp = subprocess.run(argv, timeout=a.trial_timeout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            code, err = cp.returncode, cp.stderr.decode("utf-8", "replace")[-2000:]
        except subprocess.TimeoutExpired as e:
            code, err = None, "trial timeout %d s" % a.trial_timeout
        cl = cleanup(tid)
        m1, r1 = twrlib.clocks()
        state = None
        try:
            with open(os.path.join(a.results, "trials", tid, "trial.json")) as f:
                state = json.load(f).get("end_state")
        except (OSError, ValueError):
            pass
        dj.write({"trial_id": tid, "exit": code, "end_state": state, "stderr_tail": err,
                  "start_real_ns": r0, "end_real_ns": r1, "seconds": round((m1 - m0) / 1e9, 1), "cleanup": cl})
        done.add(tid)
        print("%s %s %s %.1fs" % (tid, code, state, (m1 - m0) / 1e9), flush=True)
    with open(os.path.join(a.results, "DONE"), "w") as f:
        f.write("%d\n" % len(done))
    return 0


if __name__ == "__main__":
    sys.exit(main())
