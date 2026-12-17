#!/usr/bin/env python3
"""Cleanup for trials that did not finish (killed runner, crash, reboot).

Usage:
  cleanup.py --stale [--root /var/tmp/twr] [--except <trial>]   clean every left-over trial
  cleanup.py --check [--root /var/tmp/twr]                      report left-overs, exit 1 if any

What it cleans, using only what the trial recorded in its own state.json
and PID files (never `pkill -f`):
  - processes from the trial's PID files, if /proc/<pid>/cmdline still
    names the trial's data folder (so a reused PID is never hit)
  - the FUSE mount (fusermount3 -u, then -uz)
  - the trial's network namespace and veth (names from state.json)
  - logs: compressed into the trial's evidence folder if not there yet
  - the data folder /var/tmp/twr/<trial>/
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import signal
import sys
import time

import twrlib

DEFAULT_ROOT = "/var/tmp/twr"


def _kill_pid(pid, needle, report):
    cmd = twrlib.pid_cmdline(pid)
    if cmd is None or needle not in cmd:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(50):
        if not twrlib.pid_alive(pid):
            report.append("pid %d ended by SIGTERM" % pid)
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
        report.append("pid %d killed" % pid)
    except ProcessLookupError:
        pass


def gzip_into(src, dst):
    with open(src, "rb") as fi, gzip.open(dst, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
        fo.flush()
    with open(dst, "rb+") as f:
        os.fsync(f.fileno())


def _sha_plain(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _sha_gz(path):
    h = hashlib.sha256()
    with gzip.open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def save_log(src, dst):
    """Compress src into dst and check that dst decompresses to exactly src.
    A dst that already holds exactly src is kept; a partial one (a crash while it was
    written) is replaced by a complete copy. Returns None when dst holds src, else why not.
    src is never changed (review finding 15)."""
    want = _sha_plain(src)
    if os.path.exists(dst):
        try:
            if _sha_gz(dst) == want:
                return None
        except (OSError, EOFError, ValueError):
            pass
    tmp = dst + ".tmp"
    try:
        gzip_into(src, tmp)
        if _sha_gz(tmp) != want:
            raise OSError("the compressed copy does not match %s" % src)
        os.replace(tmp, dst)
    except (OSError, EOFError, ValueError) as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return "%s: %s" % (type(e).__name__, e)
    return None


# Ruling 49: compressed when a trial ends; SHA256SUMS covers the .gz files.
COMPRESS_AT_END = ("polls.jsonl", "scans.jsonl", "events.jsonl", "heartbeat.jsonl", "writer.jsonl",
                   "proxy.jsonl", "restart.jsonl", "serverpolls.jsonl")


def compress_evidence(folder, names=COMPRESS_AT_END):
    """Ruling 49: <name> becomes <name>.gz with the same bytes inside, then the plain file
    is removed, so a folder never keeps both forms. Returns the names compressed. Raises
    OSError (leaving the plain file) if a compressed copy cannot be made and checked."""
    done = []
    for name in names:
        src = os.path.join(folder, name)
        if not os.path.isfile(src):
            continue
        why = save_log(src, src + ".gz")
        if why:
            raise OSError("could not compress %s: %s" % (name, why))
        os.unlink(src)
        done.append(name)
    return done


def clean_trial_dir(d, report=None):
    """Cleans one data folder. Returns a list of strings saying what was done."""
    report = [] if report is None else report
    d = os.path.realpath(d)
    state = {}
    try:
        with open(os.path.join(d, "state.json")) as f:
            state = json.load(f)
    except (OSError, ValueError):
        pass
    # 1. processes: mount and writers first, the server last
    rundir = os.path.join(d, "run")
    order = ["writer", "poller", "poller2", "proxy", "checker", "checker2", "mount", "mount2",
             "watcher", "heartbeat", "serve"]
    pids = []
    if os.path.isdir(rundir):
        names = sorted(f[:-4] for f in os.listdir(rundir) if f.endswith(".pid"))
        names.sort(key=lambda n: order.index(n) if n in order else len(order))
        for n in names:
            pid = twrlib.read_pidfile(os.path.join(rundir, n + ".pid"))
            if pid:
                pids.append(pid)
    for pid in state.get("serve_pids", []):
        if pid not in pids:
            pids.append(pid)
    # unmount before killing the mount process would hang on it
    mnt = os.path.join(d, "mnt")
    if twrlib.mount_present(mnt):
        r = twrlib.run_cmd(["fusermount3", "-u", mnt], timeout=15)
        report.append("fusermount3 -u exit %s" % r["exit"])
    for pid in pids:
        _kill_pid(pid, d, report)
    if twrlib.mount_present(mnt):
        r = twrlib.run_cmd(["fusermount3", "-uz", mnt], timeout=15)
        report.append("fusermount3 -uz exit %s" % r["exit"])
    # 2. namespace and link
    ns = state.get("netns")
    if ns and os.path.exists("/run/netns/" + ns):
        r = twrlib.run_cmd(["ip", "netns", "del", ns])
        report.append("ip netns del %s exit %s" % (ns, r["exit"]))
    vh = state.get("veth_host")
    if vh and os.path.exists("/sys/class/net/" + vh):
        r = twrlib.run_cmd(["ip", "link", "del", vh])
        report.append("ip link del %s exit %s" % (vh, r["exit"]))
    # 3. logs into the evidence folder (finding 42). A log in scratch is kept unless the
    #    evidence folder holds exactly its bytes: saved now when the folder is still open,
    #    compared when it is sealed (SHA256SUMS exists, nothing may be added). An evidence
    #    folder that is absent, unreadable or different keeps the scratch folder.
    ev = state.get("evidence_dir")
    not_saved = []
    logs = [n for n in ("mount.log", "serve.log") if os.path.exists(os.path.join(d, "logs", n))]
    if logs and not (ev and os.path.isdir(ev)):
        not_saved = logs
        report.append("evidence folder %s is not there; logs not saved" % (ev or "(not recorded)"))
    elif logs and os.path.exists(os.path.join(ev, "SHA256SUMS")):
        for name in logs:
            src = os.path.join(d, "logs", name)
            dst = os.path.join(ev, name + ".gz")
            try:
                same = os.path.isfile(dst) and _sha_gz(dst) == _sha_plain(src)
            except (OSError, EOFError, ValueError):
                same = False
            if same:
                report.append("sealed evidence holds %s" % name)
            else:
                not_saved.append(name)
                report.append("sealed evidence folder does not hold %s" % name)
    else:
        for name in logs:
            src = os.path.join(d, "logs", name)
            dst = os.path.join(ev, name + ".gz")
            why = save_log(src, dst)
            if why:
                not_saved.append(name)
                report.append("could not save %s: %s" % (dst, why))
            else:
                report.append("saved and checked %s" % dst)
    # 4. data, only if nothing is mounted under it and every log was saved and checked
    if twrlib.mount_present(mnt):
        report.append("mount still present, data folder kept: %s" % d)
    elif not_saved:
        report.append("logs not saved (%s), data folder kept: %s" % (", ".join(not_saved), d))
    else:
        shutil.rmtree(d, ignore_errors=True)
        report.append("removed %s" % d)
    return report


def clean_stale(root=DEFAULT_ROOT, except_trial=None):
    out = {}
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        if name == except_trial:
            continue
        p = os.path.join(root, name)
        if os.path.isdir(p):
            out[name] = clean_trial_dir(p)
    return out


def leftovers(root=DEFAULT_ROOT):
    """Mounts, namespaces, veths and processes that belong to any trial."""
    found = {"mounts": [], "netns": [], "veth": [], "processes": [], "data_dirs": []}
    with open("/proc/self/mountinfo") as f:
        for line in f:
            mp = line.split()[4]
            if mp.startswith(root):
                found["mounts"].append(mp)
    if os.path.isdir("/run/netns"):
        found["netns"] = sorted(n for n in os.listdir("/run/netns") if n.startswith("twrns-"))
    found["veth"] = sorted(n for n in os.listdir("/sys/class/net") if n.startswith("twh") or n.startswith("twn"))
    me = os.getpid()
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) in (me, os.getppid()):
            continue
        cmd = twrlib.pid_cmdline(int(p))
        if cmd and root in cmd and "cleanup.py" not in cmd:
            found["processes"].append({"pid": int(p), "cmdline": cmd[:300]})
    if os.path.isdir(root):
        found["data_dirs"] = sorted(os.listdir(root))
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--stale", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--except", dest="except_trial", default=None)
    a = ap.parse_args()
    if a.stale:
        print(json.dumps(clean_stale(a.root, a.except_trial), indent=1))
    if a.check:
        lo = leftovers(a.root)
        print(json.dumps(lo, indent=1))
        if any(lo.values()):
            sys.exit(1)
    if not (a.stale or a.check):
        twrlib.die("give --stale or --check", 2)


if __name__ == "__main__":
    main()
