#!/usr/bin/env python3
"""Checker: reads remote/ straight from disk and writes scans.jsonl.

Usage (loop):
  checker.py --remote <remote/> --trial <id> --out scans.jsonl
             --manifest manifest.jsonl --ready-file <file that says the manifest is complete>
             [--interval-ms 100] [--tag scan] [--seq-start 0]

A scan runs every interval, or at once when inotify shows a change in
remote/ or the trial folder. SIGTERM ends the loop after the current scan.

The functions scan() and final_scan() are also used by run_trial.py.
This script never decides anything about signals.

Rulings 73, 74, 80 and 85 (second code review of 15 December 2026):
- A scan is complete only after one last pass in which every accepted file was looked at
  again and none had changed. That pass is repeated while inotify shows a change to a
  manifest file during it. The final check uses the same rule, and there a changed file is
  hashed again until it settles.
- Every scan line and the final summary carry why_counts (missing, size, hash, changed,
  never cut short) and verdict: complete, incomplete (a file missing, the wrong size or the
  wrong hash) or unknown (not complete, and nothing positively wrong: only changed files or
  read errors). bad lists each bad path once, every one of them when there are 20 or fewer.
"""
import argparse
import hashlib
import os
import select
import signal
import stat
import sys

import twrlib

BAD_MAX = 20
WHYS = ("missing", "size", "hash", "changed")
MAX_LAST_PASSES = 5      # ruling 74: the last pass is repeated at most this often
MAX_FINAL_ROUNDS = 5     # final check: a changed file is hashed again at most this often


class ChangeFeed:
    """Which paths under remote/ changed, read from inotify (ruling 74).

    drain() reads what the kernel holds; take() drains and returns (paths, everything)
    since the last take(). `everything` is true after a queue overflow, a dropped watch or
    an event on a folder that is not watched, so that nothing can change unseen."""

    def __init__(self, ino):
        self.ino = ino
        self.touched = set()
        self.everything = False
        self.events = 0

    def drain(self):
        evs = self.ino.read()
        for wd, mask, _cookie, name in evs:
            rel = self.ino.wd_path.get(wd)
            if mask & twrlib.IN_Q_OVERFLOW or rel is None:
                self.everything = True
                continue
            if mask & twrlib.IN_IGNORED:
                self.ino.forget(wd)
                self.touched.add(rel)        # the folder itself went away
                continue
            self.touched.add(rel + "/" + name if rel and name else (name or rel))
        self.events += len(evs)
        return len(evs)

    def take(self):
        self.drain()
        t, e = self.touched, self.everything
        self.touched, self.everything = set(), False
        return t, e

    def covers(self, rel_dirs):
        return all(d in self.ino.path_wd for d in rel_dirs)


def _hit(paths, touched, everything):
    """Paths among `paths` that a change in `touched` may have reached."""
    if everything:
        return list(paths)
    if "" in touched:
        return list(paths)
    out = []
    for p in paths:
        if p in touched:
            out.append(p)
            continue
        parts = p.split("/")
        if any("/".join(parts[:i]) in touched for i in range(1, len(parts))):
            out.append(p)
    return out


def _verdict(counts, ok, expected, read_errors):
    """Rulings 85, 86 and 106: a check with any read error is unknown, even when other files
    are missing or wrong (finding 59); otherwise complete, incomplete or unknown."""
    if read_errors:
        return "unknown"
    if expected is not None and ok == expected:
        return "complete"
    if counts["missing"] or counts["size"] or counts["hash"]:
        return "incomplete"
    return "unknown"


def load_manifest(path):
    man = {}
    for rec in twrlib.read_jsonl(path):
        man[rec["path"]] = (int(rec["size"]), rec["sha256"])
    return man


class Changed(Exception):
    """The file changed (inode, size, mtime or ctime) while it was being hashed."""


def stat_key(st):
    if os.name == "nt":  # unit tests only: Windows lstat and fstat disagree on st_ctime
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


_O_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


def hash_stable(path, st, bufsize=1 << 20):
    """SHA-256 of the file read through one open descriptor (finding 6, ruling 41).

    The descriptor's fstat must match `st` (the lstat the caller judged the file by)
    before the read, and again after it. Raises Changed if not, FileNotFoundError if
    the file is gone, and OSError for a read error (a measurement error, ruling 40)."""
    fd = os.open(path, _O_FLAGS)
    try:
        st1 = os.fstat(fd)
        if stat_key(st1) != stat_key(st):
            raise Changed("replaced before it was read")
        h = hashlib.sha256()
        while True:
            b = os.read(fd, bufsize)
            if not b:
                break
            h.update(b)
        if stat_key(os.fstat(fd)) != stat_key(st1):
            raise Changed("changed while it was read")
    finally:
        os.close(fd)
    return h.hexdigest()


class HashCache:
    """Reuse a hash only if inode, size, mtime_ns and ctime_ns are the same
    and ctime is more than 2 s before the scan started. A hash taken from a file
    that changed while it was read is never stored."""

    def __init__(self):
        self.d = {}

    def get(self, path, st, scan_start_real_ns):
        key = stat_key(st)
        hit = self.d.get(path)
        if hit and hit[0] == key and st.st_ctime_ns < scan_start_real_ns - 2_000_000_000:
            return hit[1], True
        self.d.pop(path, None)
        h = hash_stable(path, st)
        self.d[path] = (key, h)
        return h, False


def _walk_files(top, errors=None):
    """Every non-directory under top, as (abs path, rel to top). A folder that cannot be
    listed (other than one that is gone) is added to `errors` (ruling 40)."""
    out = []
    stack = [(top, "")]
    while stack:
        d, rel = stack.pop()
        try:
            it = list(os.scandir(d))
        except FileNotFoundError:
            continue
        except OSError as e:
            if errors is not None:
                errors.append({"path": rel or ".", "error": "list: %s" % e})
            continue
        for de in it:
            r = rel + "/" + de.name if rel else de.name
            try:
                isdir = de.is_dir(follow_symlinks=False)
            except OSError:
                isdir = False
            if isdir:
                stack.append((de.path, r))
            else:
                out.append((de.path, r))
    return out




def scan(remote, trial, manifest, cache, seq, trigger, feed=None):
    """One scan of remote/ against the manifest.

    First pass: every manifest path is looked up; a file of the right size is hashed through
    one descriptor that must not change while it is read (ruling 41). Then the last pass
    (ruling 74): every accepted file is looked up again and must be unchanged (inode, size,
    mtime, ctime). With a live change feed (inotify, the checker loop) the last pass is
    repeated while a manifest file was touched during it; after MAX_LAST_PASSES the touched
    files count as "changed". Without a feed (unit tests, other callers) one last pass is made.

    Each manifest path gets one reason: ok, missing, size, hash, changed or read_error.
    A file that could not be read is a measurement error (ruling 40): counted in read_errors,
    listed as read_error, never as a wrong hash."""
    sm, sr = twrlib.clocks()
    rec = {"seq": seq, "trigger": trigger, "start_mono_ns": sm, "start_real_ns": sr}
    if feed is not None:
        feed.take()       # only changes from here on matter
    why = {}          # path -> "ok" | "missing" | "size" | "hash" | "changed" | "read_error"
    seen = {}         # path -> (present, size right)
    keys = {}
    reused = hashed = 0
    read_errors = []
    passes = 0
    if manifest is not None:
        for path, (size, sha) in manifest.items():
            ap = os.path.join(remote, path)
            try:
                st = os.lstat(ap)
            except FileNotFoundError:
                why[path], seen[path] = "missing", (False, False)
                continue
            except OSError as e:
                read_errors.append({"path": path, "error": "lstat: %s" % e})
                why[path], seen[path] = "read_error", (False, False)
                continue
            if not stat.S_ISREG(st.st_mode):
                why[path], seen[path] = "missing", (False, False)
                continue
            if st.st_size != size:
                why[path], seen[path] = "size", (True, False)
                continue
            try:
                h, was_reused = cache.get(ap, st, sr)
            except FileNotFoundError:
                why[path], seen[path] = "missing", (False, False)
                continue
            except Changed:
                why[path], seen[path] = "changed", (True, True)
                continue
            except OSError as e:
                read_errors.append({"path": path, "error": "read: %s" % e})
                why[path], seen[path] = "read_error", (True, True)
                continue
            if was_reused:
                reused += 1
            else:
                hashed += 1
            if h != sha:
                why[path], seen[path] = "hash", (True, True)
                continue
            why[path], seen[path] = "ok", (True, True)
            keys[path] = stat_key(st)
    extra = 0
    names = set(manifest) if manifest is not None else set()
    walk_errors = []
    for _ap, rel in _walk_files(os.path.join(remote, trial), walk_errors):
        if trial + "/" + rel not in names:
            extra += 1
    read_errors += walk_errors
    # Ruling 74: the last pass, repeated while a manifest file was touched during it.
    changed_at_end = 0
    if keys:
        dirs = sorted({os.path.dirname(p) for p in keys} | {""})
        for passes in range(1, MAX_LAST_PASSES + 1):
            if feed is not None:
                feed.take()
            for path in [p for p in keys if why[p] == "ok"]:
                try:
                    st = os.lstat(os.path.join(remote, path))
                except FileNotFoundError:
                    why[path], seen[path] = "missing", (False, False)
                    changed_at_end += 1
                    continue
                except OSError as e:
                    read_errors.append({"path": path, "error": "lstat: %s" % e})
                    why[path] = "read_error"
                    continue
                if stat_key(st) != keys[path]:
                    why[path] = "changed"
                    changed_at_end += 1
            if feed is None:
                break
            touched, everything = feed.take()
            if not feed.covers(dirs):
                everything = True
            hit = _hit([p for p in keys if why[p] == "ok"], touched, everything)
            if not hit:
                break
            if passes == MAX_LAST_PASSES:
                for p in hit:
                    why[p] = "changed"
                    changed_at_end += 1
    em, er = twrlib.clocks()
    rec.update({"end_mono_ns": em, "end_real_ns": er})
    counts = {w: 0 for w in WHYS}
    for w in why.values():
        if w in counts:
            counts[w] += 1
    if manifest is None:
        rec.update({"expected": None, "present": None, "size_ok": None, "hash_ok": None,
                    "extra": extra, "complete": False, "bad": [],
                    "why_counts": counts, "verdict": "unknown"})
    else:
        ok = sum(1 for w in why.values() if w == "ok")
        verdict = _verdict(counts, ok, len(manifest), read_errors)
        rec.update({"expected": len(manifest),
                    "present": sum(1 for v in seen.values() if v[0]),
                    "size_ok": sum(1 for v in seen.values() if v[1]),
                    "hash_ok": ok, "extra": extra,
                    "complete": verdict == "complete",
                    "bad": [{"path": p, "why": w} for p, w in why.items() if w != "ok"][:BAD_MAX],
                    "why_counts": counts, "verdict": verdict})
    rec["hashed"] = hashed
    rec["hash_reused"] = reused
    rec["changed_at_end"] = changed_at_end
    rec["last_passes"] = passes
    rec["read_errors"] = len(read_errors)
    if read_errors:
        rec["read_error_detail"] = read_errors[:BAD_MAX]
    return rec


def tree_feed(remote):
    """A change feed that watches remote/ and every folder under it (final check, ruling 74).
    Returns None where inotify does not exist (unit tests off Linux). On Linux a watch that
    cannot be set up raises OSError: the final check then cannot vouch for itself."""
    if not sys.platform.startswith("linux"):
        return None
    ino = twrlib.Inotify()
    try:
        ino.add(remote, "")
        stack = [(remote, "")]
        while stack:
            d, rel = stack.pop()
            for de in os.scandir(d):
                if de.is_dir(follow_symlinks=False):
                    r = rel + "/" + de.name if rel else de.name
                    ino.add(de.path, r)
                    stack.append((de.path, r))
    except Exception:
        ino.close()
        raise
    return ChangeFeed(ino)


def _final_record(ap, rel, manifest):
    """lstat and hash one file for the final check. Returns (record, key or None)."""
    try:
        st = os.lstat(ap)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return ({"path": rel, "size": None, "sha256": None, "mtime_ns": None, "ctime_ns": None,
                 "in_manifest": rel in (manifest or {}), "error": "lstat: %s" % e}, None)
    rec = {"path": rel, "size": st.st_size, "sha256": None, "mtime_ns": st.st_mtime_ns,
           "ctime_ns": st.st_ctime_ns, "in_manifest": rel in (manifest or {})}
    if stat.S_ISREG(st.st_mode):
        try:
            rec["sha256"] = hash_stable(ap, st)
        except FileNotFoundError:
            return None, None
        except Changed as e:
            rec["error"] = "Changed: %s" % e
            rec["_changed"] = True
        except OSError as e:
            # ruling 40: a file that could not be read is a measurement error
            rec["error"] = "%s: %s" % (type(e).__name__, e)
    else:
        rec["type"] = stat.filemode(st.st_mode)
    return rec, stat_key(st)


def final_scan(remote, manifest, out, tag=None, feed=False):
    """Lists and hashes afresh every file under remote/. Writes the final.jsonl format to
    `out` (a twrlib.Jsonl): the started line, one line per file (each path once, ruling 80),
    then the done line. Returns the done record, a scans.jsonl-style summary and the files.

    Ruling 74: after the hashing, a last pass lists the tree again and looks up every file.
    A file that changed, appeared or went away, or that inotify saw touched during the pass,
    is hashed again and the pass is repeated, up to MAX_FINAL_ROUNDS. A file that has still
    not settled then is a measurement error: its line has sha256 null and an error.
    `feed`: False makes its own inotify feed (Linux), None uses none (unit tests)."""
    def put(obj):
        if tag:
            obj = dict(obj, kind=tag)
        out.write(obj)

    sm, sr = twrlib.clocks()
    put({"scan": "started", "mono_ns": sm, "real_ns": sr, "remote": remote})
    feed_error = None
    own_feed = feed is False
    if own_feed:
        try:
            feed = tree_feed(remote)
        except OSError as e:
            feed, feed_error = None, "could not watch remote/ for changes: %s" % e
    files, keys = {}, {}
    walk_errors = []
    try:
        for ap, rel in sorted(_walk_files(remote, walk_errors), key=lambda x: x[1]):
            r, k = _final_record(ap, rel, manifest)
            if r is not None:
                files[rel], keys[rel] = r, k
        rounds = 0
        for rounds in range(1, MAX_FINAL_ROUNDS + 1):
            if feed is not None:
                feed.take()
            now = {}
            walk_errors = []
            for ap, rel in _walk_files(remote, walk_errors):
                try:
                    now[rel] = stat_key(os.lstat(ap))
                except FileNotFoundError:
                    continue
                except OSError:
                    now[rel] = None
            unsettled = {p for p in set(files) | set(now)
                         if p not in now or p not in files or now[p] != keys.get(p) or files[p].get("_changed")}
            if feed is not None:
                touched, everything = feed.take()
                unsettled |= set(_hit(list(files), touched, everything))
            if not unsettled:
                break
            for p in sorted(unsettled):
                r, k = _final_record(os.path.join(remote, p), p, manifest)
                if r is None:
                    files.pop(p, None)
                    keys.pop(p, None)
                else:
                    files[p], keys[p] = r, k
        else:
            # still changing after the last round: a measurement error, never a result
            for p in sorted(unsettled):
                if p in files:
                    files[p]["sha256"] = None
                    files[p]["error"] = "did not settle in %d passes of the final check (ruling 74)" % MAX_FINAL_ROUNDS
    finally:
        if own_feed and feed is not None:
            feed.ino.close()
    read_errors = 0
    for rel in sorted(files):
        f = files[rel]
        f.pop("_changed", None)
        if f.get("error"):
            read_errors += 1
        put(f)
    for we in walk_errors:
        read_errors += 1
        put({"path": we["path"], "size": None, "sha256": None, "mtime_ns": None, "ctime_ns": None,
             "in_manifest": False, "error": we["error"], "type": "folder"})
    # Ruling 106: a lost change feed is a measurement error of its own, reported as
    # feed_error and not counted in read_errors.
    why = {}
    present = size_ok = hash_ok = 0
    for path, (size, sha) in (manifest or {}).items():
        f = files.get(path)
        if f is None or f.get("type"):
            why[path] = "missing"
            continue
        if f.get("error"):
            why[path] = "read_error"
            continue
        present += 1
        if f["size"] != size:
            why[path] = "size"
            continue
        size_ok += 1
        if f["sha256"] != sha:
            why[path] = "hash"
            continue
        hash_ok += 1
        why[path] = "ok"
    expected = len(manifest) if manifest is not None else None
    counts = {w: 0 for w in WHYS}
    for w in why.values():
        if w in counts:
            counts[w] += 1
    verdict = _verdict(counts, hash_ok, expected, read_errors) if manifest is not None else "unknown"
    complete = verdict == "complete"
    bad = [{"path": p, "why": w} for p, w in why.items() if w != "ok"]
    extra = sum(1 for p, f in files.items() if not f["in_manifest"])
    em, er = twrlib.clocks()
    done = {"scan": "done", "complete": complete, "mono_ns": em, "real_ns": er,
            "files": len(files), "expected": expected, "present": present, "size_ok": size_ok,
            "hash_ok": hash_ok, "extra_anywhere": extra, "bad": bad[:BAD_MAX],
            "bad_total": len(bad), "read_errors": read_errors,
            "why_counts": counts, "verdict": verdict, "last_passes": rounds}
    if feed_error:
        done["feed_error"] = feed_error
    put(done)
    summary = {"trigger": "final", "start_mono_ns": sm, "start_real_ns": sr, "end_mono_ns": em,
               "end_real_ns": er, "expected": expected, "present": present if manifest is not None else None,
               "size_ok": size_ok if manifest is not None else None,
               "hash_ok": hash_ok if manifest is not None else None, "complete": complete,
               "bad": bad[:BAD_MAX], "read_errors": read_errors, "why_counts": counts, "verdict": verdict}
    return done, summary, files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--ready-file", required=True)
    ap.add_argument("--interval-ms", type=int, default=100)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--seq-start", type=int, default=0)
    a = ap.parse_args()
    remote = os.path.realpath(a.remote)

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))

    out = twrlib.Jsonl(a.out)
    ino = twrlib.Inotify()
    ino.add(remote, "")
    feed = ChangeFeed(ino)
    trial_dir = os.path.join(remote, a.trial)
    manifest = None
    cache = HashCache()
    step = a.interval_ms * 1_000_000
    seq = a.seq_start
    pollobj = select.poll()
    pollobj.register(ino.fd, select.POLLIN)
    trigger = "timer"
    while not stop:
        if a.trial not in ino.path_wd and os.path.isdir(trial_dir):
            try:
                ino.add(trial_dir, a.trial)
            except OSError:
                pass
        if manifest is None and os.path.exists(a.ready_file):
            manifest = load_manifest(a.manifest)
        feed.drain()
        events_before = feed.events
        rec = scan(remote, a.trial, manifest, cache, seq, trigger, feed=feed)
        if a.tag:
            rec["kind"] = a.tag
        out.write(rec)
        seq += 1
        last_start = rec["start_mono_ns"]
        # A change seen during the scan starts the next scan at once; otherwise wait for the
        # timer or a change, whichever is first.
        feed.drain()
        trigger = "event" if feed.events > events_before else None
        while not stop and trigger is None:
            wait_ns = last_start + step - twrlib.mono()
            if wait_ns <= 0:
                trigger = "event" if feed.drain() else "timer"
                break
            if pollobj.poll(max(1, int(wait_ns / 1e6))):
                if feed.drain():
                    trigger = "event"
    out.close()
    ino.close()


if __name__ == "__main__":
    main()
