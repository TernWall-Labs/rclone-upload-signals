#!/usr/bin/env python3
"""Score one trial of the rclone upload signals experiment.

Usage:
    python score.py <trial folder>

Prints one JSON object, the shape set in INTERFACE.md draft 0.2 under
"What the scorer gives back", and exits 0. Exits 2, with the reason on
stderr, when the folder is not a readable trial: it does not exist, it
has no trial.json, or trial.json is not a JSON object.

Rules come from plan.md draft 0.2 ("The signals", "The truth", "Controls",
"Matching and accounting") and INTERFACE.md draft 0.2 with its rulings 1 to
85. Every firing is worked out here from polls.jsonl. Nothing from sandbox/
is used. Standard library only. Never changes evidence.

The scorer reads exactly the evidence shapes of ruling 85 and keeps no older
shape. A missing or malformed required field makes the trial invalid with a
plain reason. Bad input never makes the scorer raise: any fault it did not
foresee is turned into an invalid reason (finding 49 of the second review).

Fields printed beyond the contract's example (all additive):
    kind, control_name, t0_mono_ns, deadline_mono_ns (time zero plus
    deadline_s; a reading received after it is not a firing, ruling 38),
    final (counts, including read_error: files that could not be read,
    ruling 40), s0_stopped_check, notes, per signal "cycle" (S1 to S6), and
    in "cut": harness_fired, harness_fired_cycle, action_ok.

Evidence .jsonl files are read plain or gzip-compressed (ruling 49).
Changes of 15 December 2026, after the second code review: findings 11 to
14, 23, 24, 28, 34 to 38, 40, 41, 44, 46, 49 and 50 and rulings 73 to 85
(see tests/test_review2.py).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

SEC = 1_000_000_000
MS = 1_000_000

DEFAULT_SETTINGS = {
    "poll_interval_ms": 100,
    "poll_timeout_ms": 500,
    "hold_s": 10,
    "max_gap_ms": 500,
    "tail_s": 20,
    "deadline_s": 300,
    "outage_s": 30,
    "writer_timeout_s": 180,
    "quiet_s": 10,
    "restart_deadline_s": 120,
    "scan_interval_ms": 100,
    "log_level": "DEBUG",
    "slow_link": {"delay_ms": 50, "rate_mbit": 200},
}
LOG_LEVELS = ("DEBUG", "INFO")

SIGNALS = ("S0", "S1", "S2", "S3", "S4", "S5", "S6")
PART_B_SIGNALS = ("S0", "S1", "S2", "S4", "S6")
CALLS = ("vfs/stats", "vfs/queue", "core/stats")
CONTROLS = ("lie", "flip_byte", "delete_file", "late_read", "no_writes")
WRITER_FAILED_STATES = ("writer_error", "writer_timeout")
# INTERFACE.md rulings 8 and 9: these end states leave sound evidence valid; the trial is just not scored.
NOT_SCORED_VALID_STATES = ("writer_error", "writer_timeout", "setup_failure")

REQUIRED_FILES = (
    "trial.json", "manifest.jsonl", "writer.jsonl", "polls.jsonl", "scans.jsonl",
    "events.jsonl", "backend.jsonl", "heartbeat.jsonl", "final.jsonl",
    "mount.log.gz", "serve.log.gz", "SHA256SUMS",
)
PART_B_FILES = ("cut.json", "serverpolls.jsonl")

TRIAL_ID_RE = re.compile(r"twr-[dpfc]\d{2}-b\d{2}-[abk]\d{3}(?!\d)")

HEARTBEAT_MAX_GAP_NS = 1 * SEC
SCAN_MAX_GAP_NS = 2 * SEC
POLL_MAX_GAP_NS = 2 * SEC
COVER_NS = 2 * SEC          # rulings 22, 75 and 85: first and last record limits
LATE_READ_WAIT_NS = 60 * SEC
NO_WRITES_WATCH_NS = 30 * SEC  # ruling 18

# Ruling 85: the observers trial.json names, and the fields of each.
OBSERVERS = ("heartbeat", "watcher", "checker", "poller")
RESTART_OBSERVERS = ("checker2", "poller2")
OBSERVER_FIELDS = ("pid", "started_mono_ns", "started_real_ns", "stopped_mono_ns", "stopped_real_ns",
                   "exit", "clean")

# Ruling 85: scan counts and verdicts.
SCAN_WHY = ("missing", "size", "hash", "changed")
VERDICTS = ("complete", "incomplete", "unknown")
BAD_MAX = 20


class NotATrial(Exception):
    """The folder cannot be read as a trial at all."""


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# ---------------------------------------------------------------- reading


def load_jsonl(path: Path):
    """Return (records, bad_line_numbers). Records are (line_no, dict).
    A path ending in .gz is read decompressed (ruling 49). A gzip file that
    cannot be decompressed gives bad line number 0."""
    records, bad = [], []
    path = Path(path)
    if not path.is_file():
        return records, bad
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rb") as f:
            lines = list(f)
    except (OSError, EOFError, gzip.BadGzipFile):
        return records, [0]
    for n, raw in enumerate(lines, 1):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            bad.append(n)
            continue
        if not isinstance(obj, dict):
            bad.append(n)
            continue
        records.append((n, obj))
    return records, bad


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _unescape_sum_name(name: str) -> str:
    out, i = [], 0
    while i < len(name):
        c = name[i]
        if c == "\\" and i + 1 < len(name):
            nxt = name[i + 1]
            out.append({"n": "\n", "r": "\r", "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def parse_sums(text: str):
    """Parse sha256sum output. Returns (dict path->hex, list of problems)."""
    entries, problems = {}, []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        escaped = line.startswith("\\")
        body = line[1:] if escaped else line
        m = re.match(r"^([0-9a-fA-F]{64}) [ *](.+)$", body)
        if not m:
            problems.append(f"SHA256SUMS line {n} cannot be read")
            continue
        name = _unescape_sum_name(m.group(2)) if escaped else m.group(2)
        if name.startswith("./"):
            name = name[2:]
        if name in entries:
            problems.append(f"SHA256SUMS lists {name} twice")
        entries[name] = m.group(1).lower()
    return entries, problems


def verify_sums(folder: Path):
    """Check every file in the folder against SHA256SUMS. Returns reasons."""
    reasons = []
    sums_path = folder / "SHA256SUMS"
    if not sums_path.is_file():
        return ["SHA256SUMS is missing, so no evidence file can be checked"]
    try:
        text = sums_path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return ["SHA256SUMS cannot be read"]
    entries, problems = parse_sums(text)
    reasons.extend(problems)
    on_disk = set()
    for p in folder.rglob("*"):
        if p.is_file():
            rel = p.relative_to(folder).as_posix()
            if rel != "SHA256SUMS":
                on_disk.add(rel)
    for rel in sorted(on_disk):
        if rel not in entries:
            reasons.append(f"file not listed in SHA256SUMS: {rel}")
        elif sha256_file(folder / rel) != entries[rel]:
            reasons.append(f"file fails its SHA256SUMS line: {rel}")
    for rel in sorted(set(entries) - on_disk):
        reasons.append(f"file listed in SHA256SUMS is missing: {rel}")
    return reasons


# trial.json fields that name another trial on purpose: the interrupted trial a rerun
# replaces (ruling 25), and the runner's note on an interrupted trial naming its rerun.
LINK_FIELDS = ("rerun_of",)


def find_trial_ids(folder: Path):
    """Return {trial_id: [relative file names]} for every ID-like token found
    in any file of the trial folder (.gz files are read decompressed).
    In trial.json the fields that link a rerun to the trial it replaces are
    left out (ruling 25)."""
    found: dict[str, set] = {}
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(folder).as_posix()
        if rel == "SHA256SUMS":
            continue
        for tid in TRIAL_ID_RE.findall(rel):
            found.setdefault(tid, set()).add(rel + " (file name)")
        try:
            if rel == "trial.json":
                try:
                    tj = json.loads(p.read_text("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    tj = None
                if isinstance(tj, dict):
                    for k in LINK_FIELDS:
                        tj.pop(k, None)
                    if isinstance(tj.get("runner_closed"), dict):
                        tj["runner_closed"] = {k: v for k, v in tj["runner_closed"].items() if k != "rerun_as"}
                    for tid in TRIAL_ID_RE.findall(json.dumps(tj)):
                        found.setdefault(tid, set()).add(rel)
                    continue
            if p.suffix == ".gz":
                with gzip.open(p, "rb") as f:
                    for raw in f:
                        for tid in TRIAL_ID_RE.findall(raw.decode("utf-8", "replace")):
                            found.setdefault(tid, set()).add(rel)
            else:
                with open(p, "rb") as f:
                    for raw in f:
                        for tid in TRIAL_ID_RE.findall(raw.decode("utf-8", "replace")):
                            found.setdefault(tid, set()).add(rel)
        except (OSError, EOFError, gzip.BadGzipFile):
            found.setdefault("__unreadable__", set()).add(rel)
    return found


# ---------------------------------------------------------------- checks


LINE_ID_FIELDS = ("trial_id", "boot_id", "mount_pid")


def check_line_ids(folder: Path, trial_id, boot_id, mount_pids):
    """Ruling 12: every line of every .jsonl file in the trial folder carries
    trial_id, boot_id and mount_pid. A line with another trial ID, boot ID or
    a mount PID that is not one of this trial's makes the trial invalid."""
    reasons = []
    for p in sorted(list(folder.rglob("*.jsonl")) + list(folder.rglob("*.jsonl.gz"))):
        rel = p.relative_to(folder).as_posix()
        recs, _ = load_jsonl(p)
        for n, rec in recs:
            have = [k for k in LINE_ID_FIELDS if k in rec]
            if not have:
                reasons.append(f"{rel}: line {n} carries no trial_id, boot_id or mount_pid")
                break
            if len(have) < 3:
                reasons.append(f"{rel}: line {n} lacks " + ", ".join(k for k in LINE_ID_FIELDS if k not in rec))
                break
            if rec["trial_id"] != trial_id:
                reasons.append(f"{rel}: line {n} carries trial ID {rec['trial_id']!r}, not {trial_id}")
                break
            if boot_id and rec["boot_id"] != boot_id:
                reasons.append(f"{rel}: line {n} carries boot ID {rec['boot_id']!r}, not the trial's")
                break
            mp = rec["mount_pid"]
            if mp is not None and (not is_int(mp) or mp not in mount_pids):
                reasons.append(f"{rel}: line {n} carries mount PID {mp!r}, not one of the trial's {sorted(mount_pids)}")
                break
    return reasons


def check_time_order(name, records, group_key=None):
    """Monotonic clock must not go backwards within one file.

    Every top-level field whose name ends in "mono_ns" must be
    non-decreasing in file order (per group when group_key is given), and
    each line's start/end and send/recv pairs must not be reversed."""
    last = {}
    for n, rec in records:
        g = json.dumps(rec.get(group_key), sort_keys=True, default=str) if group_key else ""
        for a, b in (("start_mono_ns", "end_mono_ns"), ("send_mono_ns", "recv_mono_ns")):
            if is_int(rec.get(a)) and is_int(rec.get(b)) and rec[b] < rec[a]:
                return f"{name}: line {n} ends before it starts on the monotonic clock ({b} < {a})"
        for k, v in rec.items():
            if k.endswith("mono_ns") and is_int(v):
                key = (g, k)
                if key in last and v < last[key]:
                    return f"{name}: monotonic time goes backwards at line {n} ({k})"
                last[key] = v
    return None


def clock_value(rec, which):
    """The line's own time on one clock: 'mono_ns'/'real_ns', else the
    first field ending in '_mono_ns'/'_real_ns'."""
    if is_int(rec.get(which)):
        return rec[which]
    for k, v in rec.items():
        if k.endswith("_" + which) and is_int(v):
            return v
    return None


BODY_KEYS = ("body", "upstream_body", "sent_body")


def mono_times(obj, path=""):
    """Every (dotted name, value) of a whole-number field named mono_ns or
    ending in _mono_ns, at any depth. Reply bodies from rclone are skipped:
    they are not our clocks."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            name = f"{path}.{k}" if path else str(k)
            if (k == "mono_ns" or str(k).endswith("_mono_ns")) and is_int(v):
                yield name, v
            elif isinstance(v, (dict, list)) and k not in BODY_KEYS:
                yield from mono_times(v, name)
    elif isinstance(obj, list):
        for i, x in enumerate(obj):
            yield from mono_times(x, f"{path}[{i}]")


def setting(trial, name, reasons):
    """Ruling 13: every setting in force is in trial.json under the one key "settings".
    A setting the scorer needs that is not there makes the trial invalid."""
    in_force = trial.get("settings") if isinstance(trial.get("settings"), dict) else {}
    value = in_force.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"trial.json settings has no {name} (ruling 13)" if value is None else \
            f"trial.json settings {name} is {value!r}, not a number (ruling 13)"
        if msg not in reasons:
            reasons.append(msg)
        return DEFAULT_SETTINGS.get(name)
    return value


def same_json(a, b) -> bool:
    """Equality of decoded JSON values with their types (ruling 108): 0, 0.0 and false
    differ, and so do 1 and true. Objects and lists are compared member by member."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return set(a) == set(b) and all(same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b))
    return a == b


def _setting_value_problem(name, value, default):
    """Ruling 101: a setting has the default's type, and a number is above zero."""
    if isinstance(default, dict):
        if not isinstance(value, dict) or set(value) != set(default):
            return f"{name} is {value!r}, not an object with {', '.join(sorted(default))}"
        for k in sorted(default):
            why = _setting_value_problem(f"{name}.{k}", value[k], default[k])
            if why:
                return why
        return None
    if isinstance(default, str):
        if name == "log_level" and value not in LOG_LEVELS:
            return f"{name} is {value!r}, not one of {', '.join(LOG_LEVELS)}"
        return None if isinstance(value, str) else f"{name} is {value!r}, not text"
    if not is_int(value):
        return f"{name} is {value!r}, not a whole number"
    if value <= 0:
        return f"{name} is {value!r}, not above zero"
    return None


def settings_problems(trial):
    """Ruling 101 (finding 54): trial.json settings equals the contract's fixed settings
    (this scorer's own copy) with the trial's design overrides applied, key for key and value
    for value, each of the right type and above zero. The overrides are settings_from_design
    (ruling 102 d); analyse.py checks that they equal the design line."""
    out = []
    sfd = trial.get("settings_from_design")
    s = trial.get("settings")
    if not isinstance(sfd, dict):
        return [f"trial.json settings_from_design is {sfd!r}, not an object (rulings 101 and 102)"]
    if not isinstance(s, dict):
        return [f"trial.json settings is {s!r}, not an object (rulings 13 and 101)"]
    unknown = sorted(set(sfd) - set(DEFAULT_SETTINGS))
    if unknown:
        out.append(f"trial.json settings_from_design names {', '.join(unknown)}, which is not a fixed setting "
                   f"(ruling 101)")
    want = dict(DEFAULT_SETTINGS)
    want.update(sfd)
    if set(s) != set(want):
        miss, extra = sorted(set(want) - set(s)), sorted(set(s) - set(want))
        out.append(f"trial.json settings does not hold exactly the fixed settings (missing {miss}, extra {extra}; "
                   f"ruling 101)")
    for k in sorted(set(s) & set(want)):
        why = _setting_value_problem(k, s[k], DEFAULT_SETTINGS.get(k, want[k]))
        if why:
            out.append(f"trial.json settings: {why} (ruling 101)")
        elif not same_json(s[k], want[k]):
            out.append(f"trial.json settings {k} is {s[k]!r}, but the fixed setting with the design's override "
                       f"is {want[k]!r} (ruling 101)")
    return out


def seq_problem(what, key, recs):
    """Ruling 85: sequence numbers start at 0 and rise by exactly 1 in file order."""
    for i, (n, rec) in enumerate(recs):
        v = rec.get(key)
        if not is_int(v) or v != i:
            return (f"{what}: {key} is {v!r} at line {n}, not {i} "
                    f"(ruling 85: {key} starts at 0 and rises by exactly 1)")
    return None


def coverage_problems(what, name, obs, first_t, last_t):
    """Ruling 75: an observer's first record is no more than 2 s after its start
    time and its last record no more than 2 s before its stop time."""
    if obs is None:
        return []
    if first_t is None or last_t is None:
        return [f"{what} has no records, so the {name} is not shown to have covered the trial (ruling 75)"]
    out = []
    if first_t - obs["started_mono_ns"] > COVER_NS:
        out.append(f"{what}: the first record is more than 2 s after the {name} started "
                   f"({(first_t - obs['started_mono_ns']) / MS:.0f} ms, ruling 75)")
    if obs["stopped_mono_ns"] - last_t > COVER_NS:
        out.append(f"{what}: the last record is more than 2 s before the {name} stopped "
                   f"({(obs['stopped_mono_ns'] - last_t) / MS:.0f} ms, ruling 75)")
    return out


def observer_problems(trial, want):
    """Ruling 85: trial.json "observers" holds exactly the observers in want, each
    with every field, a clean run and exit 0. Returns (reasons, {name: record})."""
    obs = trial.get("observers")
    if not isinstance(obs, dict):
        return ["trial.json has no observers object, so no observer is shown to have covered "
                "the trial (rulings 75 and 85)"], {}
    out, got = [], {}
    for name in sorted(set(obs) - set(want)):
        out.append(f"trial.json observers has {name!r}, which this trial should not have (ruling 85)")
    for name in want:
        o = obs.get(name)
        if not isinstance(o, dict):
            out.append(f"trial.json observers has no {name} (ruling 85)")
            continue
        miss = [k for k in OBSERVER_FIELDS if k not in o]
        if miss:
            out.append(f"trial.json observers.{name} lacks {', '.join(miss)} (ruling 85)")
            continue
        wrong = [k for k in OBSERVER_FIELDS if k != "clean" and not is_int(o[k])]
        if wrong or not isinstance(o["clean"], bool):
            out.append(f"trial.json observers.{name} has a field of the wrong type: "
                       f"{', '.join(wrong) or 'clean'} (ruling 85)")
            continue
        if o["clean"] is not True or o["exit"] != 0:
            out.append(f"the {name} did not run cleanly (clean {o['clean']}, exit {o['exit']}), so the trial "
                       f"cannot end as complete (ruling 85: any observer with clean false is a harness_error)")
        if o["stopped_mono_ns"] < o["started_mono_ns"]:
            out.append(f"trial.json observers.{name} stopped before it started")
        got[name] = o
    return out, got


# ---------------------------------------------------------------- final scans


SHA256_RE = re.compile(r"[0-9a-f]{64}")


def final_read_error(rec):
    """Ruling 40: a final-format file line whose file could not be read. The
    checker then writes "sha256": null with an "error". A line for a file
    that is not a regular file carries "type" and no hash; that is not a
    read error (it counts as missing if the manifest names it)."""
    if rec.get("error") not in (None, ""):
        return True
    if rec.get("type"):
        return False
    h = rec.get("sha256")
    return not (isinstance(h, str) and SHA256_RE.fullmatch(h.lower()))


def check_final(records, manifest, ignore_paths=()):
    """Recompute completeness from final-format file lines. The 'complete'
    field written by the harness is never used. A file that could not be
    read is a measurement error (read_error), never a wrong hash (ruling 40).
    A path listed twice is kept as a problem (ruling 80), and a read error on
    any of its lines is kept."""
    files, dups, errs = {}, [], set()
    started = [n for n, rec in records if rec.get("scan") == "started"]
    done_recs = [(n, rec) for n, rec in records if rec.get("scan") == "done"]
    for n, rec in records:
        if "scan" in rec:
            continue
        p = rec.get("path")
        if not isinstance(p, str):
            continue
        if p in files:
            dups.append(p)
        if final_read_error(rec):
            errs.add(p)
        files.setdefault(p, rec)
    read_error = sorted(errs)
    missing, wrong_size, wrong_hash = [], [], []
    # Ruling 106: each manifest path's own result, from the file lines alone.
    why_by_path = {}
    for m in manifest:
        p = m.get("path")
        f = files.get(p)
        if f is None or f.get("type"):
            why_by_path[p] = "missing"
        elif p in errs:
            why_by_path[p] = "read_error"
        elif f.get("size") != m.get("size"):
            why_by_path[p] = "size"
        elif str(f.get("sha256", "")).lower() != str(m.get("sha256", "")).lower():
            why_by_path[p] = "hash"
        else:
            why_by_path[p] = "ok"
        if p in ignore_paths:
            continue
        if f is None or f.get("type"):
            missing.append(p)
        elif f.get("size") != m.get("size"):
            wrong_size.append(p)
        elif p in errs:
            continue
        elif str(f.get("sha256", "")).lower() != str(m.get("sha256", "")).lower():
            wrong_hash.append(p)
    mpaths = {m.get("path") for m in manifest}
    extra = sorted(p for p in files if p not in mpaths)
    done_rec = done_recs[-1][1] if done_recs else None
    return {
        "started": bool(started),
        "done": bool(done_recs),
        "done_line_claims_complete": done_rec.get("complete") if done_rec else None,
        "complete": not (missing or wrong_size or wrong_hash or read_error or dups),
        "missing": missing,
        "wrong_size": wrong_size,
        "wrong_hash": wrong_hash,
        "read_error": read_error,
        "duplicate": sorted(set(dups)),
        "extra": extra,
        "tmp_left": sum(1 for p in extra if p.endswith(".tmp")),
        "files": len(files),
        "_n_started": len(started),
        "_n_done": len(done_recs),
        "_first_is_start": bool(records) and records[0][1].get("scan") == "started",
        "_last_is_done": bool(records) and records[-1][1].get("scan") == "done",
        "_done": done_rec,
        "_started_mono": next((rec.get("mono_ns") for _, rec in records if rec.get("scan") == "started"), None),
        "_started_real": next((rec.get("real_ns") for _, rec in records if rec.get("scan") == "started"), None),
        "_done_mono": done_rec.get("mono_ns") if done_rec else None,
        "_why_by_path": why_by_path,
        "_errs": errs,
    }


def why_counts_problem(wc):
    if not isinstance(wc, dict) or set(wc) != set(SCAN_WHY):
        return f"has why_counts {wc!r}, not an object of {', '.join(SCAN_WHY)} (ruling 85)"
    if not all(is_int(wc[k]) and wc[k] >= 0 for k in SCAN_WHY):
        return "has a why_counts value that is not a whole number of 0 or more (ruling 85)"
    return None


def verdict_of(wc, read_errors=0):
    """Ruling 85: complete, incomplete (missing, size or hash above 0) or unknown
    (not complete and every file that is not right is changed). Ruling 106: a check with
    any read error is unknown, also when other files are missing or wrong."""
    if read_errors:
        return "unknown"
    if wc["missing"] or wc["size"] or wc["hash"]:
        return "incomplete"
    return "unknown" if wc["changed"] else "complete"


def final_summary_problems(what, ff):
    """The final check's start line, file lines and summary line (ruling 85): one start line
    first, one done line last, why_counts and verdict that agree with the file lines."""
    out = []
    if not ff["started"]:
        out.append(f"{what} has no start line")
    if not ff["done"]:
        out.append(f"{what} has no done line")
        return out
    if ff["_n_started"] != 1 or ff["_n_done"] != 1 or not ff["_first_is_start"] or not ff["_last_is_done"]:
        out.append(f"{what} must hold one start line first and one done line last")
    if ff["duplicate"]:
        out.append(f"{what} lists {ff['duplicate'][0]} more than once (ruling 80)")
    d = ff["_done"]
    for k in ("mono_ns", "real_ns"):
        if not is_int(d.get(k)):
            out.append(f"{what}: the done line has no {k}")
    # Ruling 100: the start line carries both clocks, and the check ends after it starts.
    if not is_int(ff["_started_mono"]) or not is_int(ff["_started_real"]):
        out.append(f"{what}: the start line has no mono_ns and real_ns (ruling 100)")
    elif is_int(d.get("mono_ns")) and d["mono_ns"] <= ff["_started_mono"]:
        out.append(f"{what}: the done line is not later than the start line (ruling 100)")
    # Ruling 106: a final check that could not read a file, or lost its change feed, did not measure.
    if "feed_error" in d and d["feed_error"] is not None:
        out.append(f"{what}: the final check lost its change feed (feed_error {str(d['feed_error'])[:80]!r}), "
                   f"a measurement error (ruling 106)")
    if is_int(d.get("read_errors")) and d["read_errors"] > 0:
        out.append(f"{what}: the done line reports {d['read_errors']} read error(s), a measurement error "
                   f"(rulings 40 and 106)")
    why = why_counts_problem(d.get("why_counts"))
    if why:
        out.append(f"{what}: the done line {why}")
        return out
    wc = d["why_counts"]
    rerr0 = d.get("read_errors") if is_int(d.get("read_errors")) else 0
    if d.get("verdict") not in VERDICTS or d["verdict"] != verdict_of(wc, rerr0):
        out.append(f"{what}: the done line's verdict {d.get('verdict')!r} does not agree with its "
                   f"why_counts and read_errors (rulings 85 and 106)")
    if wc["changed"]:
        out.append(f"{what}: the final check found {wc['changed']} file(s) changed while it read them, so "
                   f"the state at the end was not measured (rulings 74 and 85)")
    # Rulings 85, 86 and 106: the done line's own counts add up, and its counts and its bad list
    # agree with the manifest and with this check's own file lines.
    exp, pres, size_ok, hash_ok, rerr = (d.get(k) for k in ("expected", "present", "size_ok", "hash_ok",
                                                             "read_errors"))
    by_path = ff["_why_by_path"]
    mine = {k: 0 for k in ("missing", "size", "hash", "read_error", "ok")}
    for w in by_path.values():
        mine[w] += 1
    if not all(is_int(v) and v >= 0 for v in (exp, pres, size_ok, hash_ok, rerr)):
        out.append(f"{what}: the done line lacks a whole expected, present, size_ok, hash_ok or read_errors")
        return out
    if exp != len(by_path):
        out.append(f"{what}: the done line has expected {exp} but the manifest lists {len(by_path)} files "
                   f"(ruling 106)")
    if hash_ok != mine["ok"] or rerr != len(ff["_errs"]) or \
            (wc["missing"], wc["size"], wc["hash"]) != (mine["missing"], mine["size"], mine["hash"]):
        out.append(f"{what}: the done line counts {wc['missing']} missing, {wc['size']} size, {wc['hash']} hash, "
                   f"{rerr} read errors and {hash_ok} right, but its file lines show {mine['missing']}, "
                   f"{mine['size']}, {mine['hash']}, {len(ff['_errs'])} and {mine['ok']} (rulings 85 and 106)")
    if rerr == 0 and ((wc["missing"], wc["size"], wc["hash"] + wc["changed"]) !=
                      (exp - pres, pres - size_ok, size_ok - hash_ok)
                      or min(exp - pres, pres - size_ok, size_ok - hash_ok) < 0):
        out.append(f"{what}: the done line's why_counts {wc} do not add up with its counts (expected {exp}, "
                   f"present {pres}, size_ok {size_ok}, hash_ok {hash_ok}; rulings 85 and 86)")
    badl = d.get("bad")
    allowed = dict(wc, read_error=rerr)
    if not isinstance(badl, list) or not all(isinstance(b, dict) and b.get("why") in allowed
                                             and isinstance(b.get("path"), str) for b in badl):
        out.append(f"{what}: the done line has no bad list, or an entry with no path or an unknown why "
                   f"(rulings 85 and 86)")
        return out
    seen = {k: 0 for k in allowed}
    for b in badl:
        seen[b["why"]] += 1
    total = sum(allowed.values())
    if len({b["path"] for b in badl}) != len(badl):
        out.append(f"{what}: the done line lists a bad path twice (ruling 80)")
    elif len(badl) != min(BAD_MAX, total) or any(seen[k] > allowed[k] for k in allowed) or \
            (total <= BAD_MAX and seen != allowed):
        out.append(f"{what}: the done line's bad list does not agree with its counts (ruling 85)")
    for b in badl:
        mine_why = by_path.get(b["path"])
        if b["why"] == "read_error" and b["path"] in ff["_errs"]:
            continue
        if mine_why != b["why"]:
            out.append(f"{what}: the done line lists {b['path']} as {b['why']}, but its file lines show "
                       f"{mine_why or 'no manifest file'} (ruling 106)")
            break
    return out


# ---------------------------------------------------------------- readings


def call_ok(rec, timeout_ns):
    """A reading exists only for an ok, on-time call with a JSON object body."""
    if rec.get("ok") is not True:
        return False
    if rec.get("error") not in (None, ""):
        return False
    hs = rec.get("http_status")
    if hs is not None and hs != 200:
        return False
    if not isinstance(rec.get("body"), dict):
        return False
    s, r = rec.get("send_mono_ns"), rec.get("recv_mono_ns")
    if not (is_int(s) and is_int(r)) or r < s:
        return False
    return r - s <= timeout_ns


def disk_cache_value(body, field):
    dc = body.get("diskCache")
    if not isinstance(dc, dict):
        return None
    v = dc.get(field)
    return v if is_int(v) else None


def state_from_counts(values):
    """None if any value is unreadable, 'done' if all zero, else 'busy'."""
    if any(v is None for v in values):
        return None
    return "done" if all(v == 0 for v in values) else "busy"


def core_state(body):
    """'idle' when core/stats lists no active transfer (the field is absent
    or an empty list), 'active' for a non-empty list, None otherwise."""
    if "transferring" not in body:
        return "idle"
    t = body["transferring"]
    if isinstance(t, list):
        return "idle" if not t else "active"
    return None


class Reading:
    __slots__ = ("cycle", "send", "recv", "state")

    def __init__(self, cycle, send, recv, state):
        self.cycle, self.send, self.recv, self.state = cycle, send, recv, state


def rotate(order, k):
    k %= len(order)
    return list(order[k:]) + list(order[:k])


def check_poll_shape(polls, what="polls.jsonl"):
    """Rulings 21, 60 and 85. Returns (bad cycle numbers, reasons).

    Cycle numbers start at 0 and go up by one in file order, and a cycle's
    lines are together. Every cycle holds each pos exactly once: three calls,
    pos 0, 1, 2 in file order, one of each call (ruling 85; this replaces the
    short last cycle ruling 60 allowed). The order rotates by one each cycle:
    the call at pos p of cycle c is the first cycle's order moved on by c.
    Every call is sent after the one before it was received. A line with a
    field of the wrong type is reported, never sorted (finding 49)."""
    reasons, bad_cycles = [], set()
    cycles, order = {}, []
    prev_recv = None
    for n, rec in polls:
        c, s, r = rec.get("cycle"), rec.get("send_mono_ns"), rec.get("recv_mono_ns")
        call, pos = rec.get("call"), rec.get("pos")
        if not is_int(c) or not is_int(s) or not is_int(r) or not is_int(pos) or \
                not isinstance(call, str) or call not in CALLS:
            reasons.append(f"{what}: line {n} has no whole cycle, pos, send time or receive time, or no "
                           f"known call (cycle {c!r}, pos {pos!r}, call {call!r})")
            if is_int(c):
                bad_cycles.add(c)
            continue
        if prev_recv is not None and s < prev_recv:
            reasons.append(f"{what}: line {n} (cycle {c}) was sent before the previous call "
                           f"was received (ruling 21)")
            bad_cycles.add(c)
        prev_recv = max(r, prev_recv) if prev_recv is not None else r
        if c not in cycles:
            if not order and c != 0:
                reasons.append(f"{what}: the log starts at cycle {c}, not 0 (ruling 85)")
                bad_cycles.add(c)
            if order and c != order[-1] + 1:
                reasons.append(f"{what}: cycle {c} follows cycle {order[-1]} (cycles must go up by one)")
                bad_cycles.add(c)
            cycles[c] = []
            order.append(c)
        elif order[-1] != c:
            reasons.append(f"{what}: cycle {c} has lines after cycle {order[-1]} started")
            bad_cycles.add(c)
        cycles[c].append((n, rec))
    base = None
    for c in order:
        calls = [rec["call"] for _, rec in cycles[c]]
        if len(calls) == 3 and set(calls) == set(CALLS):
            base = (c, calls)
            break
    for c in order:
        lines = cycles[c]
        calls = [rec["call"] for _, rec in lines]
        pos = [rec["pos"] for _, rec in lines]
        why = None
        if len(set(calls)) != len(calls):
            why = "has the same call twice"
        elif pos != list(range(len(lines))):
            why = f"has positions {pos}, not 0, 1, 2 in order"
        elif len(lines) != 3:
            why = f"has {len(lines)} calls, not 3 (ruling 85: every cycle holds each pos exactly once)"
        elif base is not None and calls != rotate(base[1], c - base[0]):
            why = f"has the order {calls}, not the rotating order"
        if why:
            reasons.append(f"{what}: cycle {c} {why}")
            bad_cycles.add(c)
    return bad_cycles, reasons


def poll_id_problem(polls, what="polls.jsonl"):
    """Rulings 85, 98 and 111 (finding 64): every poll line's poll_id is "<cycle>-<pos>"."""
    for n, rec in polls:
        want = f"{rec.get('cycle')}-{rec.get('pos')}"
        if rec.get("poll_id") != want:
            return f"{what}: line {n} has poll_id {rec.get('poll_id')!r}, not {want!r} (rulings 98 and 111)"
    return None


BACKEND_CLOCKED = ("serve_start", "serve_ready", "serve_stop", "refused_confirmed", "netem_set", "netem_clear")


def backend_problems(backend, trial):
    """Ruling 103 (finding 56): backend.jsonl holds, in order and each with both clocks, the
    action lines the trial's backend needs: the server start; for stopped, the stop and
    the restore; for slow, the link shaping set and cleared. The outage and the shaping are
    set before the writer starts. backend_restored_* is set for stopped only, after the
    restore was ready."""
    out = []
    for n, rec in backend:
        if rec.get("action") in BACKEND_CLOCKED and not (is_int(rec.get("mono_ns")) and is_int(rec.get("real_ns"))):
            out.append(f"backend.jsonl: line {n} ({rec.get('action')}) lacks mono_ns or real_ns (ruling 103)")
            return out
    b = trial.get("backend")
    need = ["serve_start", "serve_ready"]
    if b == "stopped":
        need += ["serve_stop", "refused_confirmed", "serve_start", "serve_ready"]
    elif b == "slow":
        need += ["netem_set", "netem_clear"]
    got = []
    for _, rec in backend:
        if len(got) < len(need) and rec.get("action") == need[len(got)]:
            got.append(rec)
    if len(got) < len(need):
        out.append(f"backend.jsonl lacks the {b} backend's action lines in order {need}: it stops after "
                   f"{[r['action'] for r in got]} (ruling 103)")
        return out
    ws = trial.get("writer_start_mono_ns")
    restored = trial.get("backend_restored_mono_ns")
    if b == "stopped":
        if not is_int(restored):
            out.append("trial.json has no backend_restored_mono_ns, but the backend was stopped (rulings 42 and 103)")
        elif restored < got[5]["mono_ns"]:
            out.append("trial.json backend_restored_mono_ns is before the restored server was ready (ruling 103)")
        if is_int(ws) and not (got[3]["mono_ns"] < ws <= got[4]["mono_ns"]):
            out.append("backend.jsonl: the server was not stopped and refusing before the writer started, and "
                       "restored after it (ruling 103)")
    elif restored is not None:
        out.append(f"trial.json backend_restored_mono_ns is {restored!r}, but the {b} backend was never stopped")
    if b == "slow":
        if is_int(ws) and not got[2]["mono_ns"] < ws:
            out.append("backend.jsonl: the link shaping was set after the writer started (ruling 103)")
        if not trial.get("netem"):
            out.append("trial.json netem is empty, but the backend is slow (ruling 103)")
    return out


def build_readings(polls, t0, timeout_ns, deadline_ns=None, skip_cycles=frozenset(), span=None):
    """Per signal, the time-ordered readings from polls sent at or after t0.
    state is 'done', 'busy' or None (no reading). A call received after the
    deadline is not a reading (ruling 38). Calls of a cycle in skip_cycles
    (malformed, finding 21) and calls outside the trial's time span give no
    reading."""
    out = {s: [] for s in ("S1", "S2", "S3", "S5", "S6")}
    by_cycle: dict = {}
    for _, rec in polls:
        s = rec.get("send_mono_ns")
        if not is_int(s) or s < t0:
            continue
        call = rec.get("call")
        if not isinstance(call, str) or call not in CALLS:
            continue
        cyc = rec.get("cycle")
        if not is_int(cyc) or cyc in skip_cycles:
            continue
        r = rec.get("recv_mono_ns") if is_int(rec.get("recv_mono_ns")) else s
        if deadline_ns is not None and r > deadline_ns:
            continue
        if span is not None and (s < span[0] or r > span[1]):
            continue
        ok = call_ok(rec, timeout_ns)
        body = rec.get("body") if ok else None
        if call == "vfs/stats":
            q = disk_cache_value(body, "uploadsQueued") if ok else None
            p = disk_cache_value(body, "uploadsInProgress") if ok else None
            e = disk_cache_value(body, "erroredFiles") if ok else None
            out["S1"].append(Reading(cyc, s, r, state_from_counts([q])))
            out["S2"].append(Reading(cyc, s, r, state_from_counts([q, p])))
            out["S3"].append(Reading(cyc, s, r, state_from_counts([q, p, e])))
            cstate = state_from_counts([q, p])
        elif call == "vfs/queue":
            st = None
            if ok and isinstance(body.get("queue"), list):
                st = "done" if not body["queue"] else "busy"
            out["S5"].append(Reading(cyc, s, r, st))
            cstate = None
        else:
            cstate = core_state(body) if ok else None
        slot = by_cycle.setdefault(cyc, {})
        if call not in slot:
            slot[call] = (s, r, cstate)
    for cyc, slot in by_cycle.items():
        if "vfs/stats" not in slot or "core/stats" not in slot:
            continue
        s1, r1, st_stats = slot["vfs/stats"]
        s2, r2, st_core = slot["core/stats"]
        if st_stats is None or st_core is None:
            st = None
        elif st_stats == "done" and st_core == "idle":
            st = "done"
        else:
            st = "busy"
        out["S6"].append(Reading(cyc, min(s1, s2), max(r1, r2), st))
    for k in out:
        out[k].sort(key=lambda x: (x.send, x.recv))
    return out


def first_firing(readings):
    for i, rd in enumerate(readings):
        if rd.state == "done":
            went_back = any(x.state == "busy" for x in readings[i + 1:])
            return rd, went_back
    return None, False


def s4_firing(s3_readings, hold_ns, max_gap_ns):
    """S4 fires at the receive time of the S3 reading that completes hold_s
    of unbroken 'done' readings. A busy or no-reading restarts the hold. So
    does a gap between consecutive readings' receive times over max_gap."""
    streak_start = prev_recv = None
    for i, rd in enumerate(s3_readings):
        if rd.state != "done":
            streak_start = prev_recv = None
            continue
        if streak_start is None or rd.recv - prev_recv > max_gap_ns:
            streak_start = rd.recv
        prev_recv = rd.recv
        if rd.recv - streak_start >= hold_ns:
            went_back = any(x.state == "busy" for x in s3_readings[i + 1:])
            return rd, went_back
    return None, False


def outcome(send, recv, L, U):
    if U is None:
        return "early"
    if L is not None and recv < L:
        return "early"
    if send > U:
        return "not_early"
    return "too_close"


# ---------------------------------------------------------------- evidence files


def evidence_file(folder, name):
    """Ruling 49: an evidence .jsonl file may be stored plain or as <name>.gz.
    Returns (path or None, both_forms_present)."""
    plain, gz = Path(folder) / name, Path(folder) / (name + ".gz")
    if plain.is_file() and gz.is_file():
        return plain, True
    if gz.is_file():
        return gz, False
    if plain.is_file():
        return plain, False
    return None, False


def _load(folder, name, reasons):
    path, _both = evidence_file(folder, name)  # both forms: reported by check_both_forms
    if path is None:
        return []
    recs, bad = load_jsonl(path)
    if bad == [0]:
        reasons.append(f"{path.name}: cannot be decompressed")
    elif bad:
        reasons.append(f"{name}: line {bad[0]} is not a JSON object" +
                       (f" ({len(bad)} bad lines)" if len(bad) > 1 else ""))
    return recs


def check_both_forms(folder):
    """Ruling 49: a trial folder with both the plain and the gzip form of one
    file is invalid."""
    out = []
    for p in sorted(Path(folder).rglob("*")):
        if p.is_file() and p.suffix != ".gz" and p.with_name(p.name + ".gz").is_file():
            out.append(f"{p.relative_to(folder).as_posix()}: both the plain and the gzip form "
                       f"are present (ruling 49)")
    return out


# ---------------------------------------------------------------- writer and time zero


WORKLOAD_FILES = {"large": 1, "small": 500, "rename": 100, "replace": 1}
WORKLOAD_WRITERS = {"large": 1, "small": 4, "rename": 1, "replace": 1}
# INTERFACE.md "Workloads, exactly": the size of each file the remote must hold.
WORKLOAD_SIZE = {"large": 512 * 1024 * 1024, "small": 64 * 1024, "rename": 1024 * 1024,
                 "replace": 64 * 1024 * 1024}
REPLACE_VERSIONS = 6
REPLACE_WAITS_NS = (SEC // 2, 5 * SEC + SEC // 2, SEC // 2, 5 * SEC + SEC // 2, SEC // 2)
STEP_OPS = ("open", "write", "close", "rename", "sleep")
STEP_CLOCKS = ("start_mono_ns", "start_real_ns", "end_mono_ns", "end_real_ns")


def writer_shape(writer, completed):
    """Ruling 57 and 78: the writer log's lines and its one terminal line.
    Returns (reasons, status, steps, terminal record). status is "t0", "failed"
    or None. When completed is true every step must carry no error."""
    out = []
    if not writer:
        return out, None, [], None
    terminals = [(n, r) for n, r in writer if r.get("op") in ("t0", "failed")]
    last_n, last = writer[-1]
    status = last.get("op") if last.get("op") in ("t0", "failed") else None
    if status is None:
        out.append("writer.jsonl does not end with a time-zero or failed line")
    if len(terminals) != 1:
        out.append(f"writer.jsonl has {len(terminals)} time-zero or failed lines, not exactly one at the end "
                   f"(ruling 78)")
    if status == "t0":
        miss = [k for k in ("t0_mono_ns", "t0_real_ns") if not is_int(last.get(k))]
        if miss:
            out.append(f"writer.jsonl: the time-zero line lacks {', '.join(miss)} (ruling 57)")
        if "writer" not in last or last.get("error") is not None:
            out.append("writer.jsonl: the time-zero line has no writer field or records an error")
    elif status == "failed":
        if not isinstance(last.get("error"), str) or not last["error"]:
            out.append("writer.jsonl: the failed line has no error")
    steps = [(n, r) for n, r in writer if r.get("op") not in ("t0", "failed")]
    for n, rec in steps:
        op = rec.get("op")
        if op not in STEP_OPS:
            out.append(f"writer.jsonl: line {n} has unknown op {op!r}")
            break
        miss = [k for k in STEP_CLOCKS if not is_int(rec.get(k))]
        if miss:
            out.append(f"writer.jsonl: line {n} ({op}) lacks {', '.join(miss)} (ruling 78)")
            break
        if not is_int(rec.get("writer")):
            out.append(f"writer.jsonl: line {n} ({op}) has writer {rec.get('writer')!r}, not a whole number "
                       f"(ruling 57)")
            break
        if not isinstance(rec.get("path"), str) or not rec["path"]:
            out.append(f"writer.jsonl: line {n} ({op}) has no path")
            break
        if completed and rec.get("error") is not None:
            out.append(f"writer.jsonl: line {n} records an error on a completed trial")
            break
    return out, status, steps, last


def check_workload(workload, steps, manifest):
    """Finding 37 and ruling 78: every step the workload requires is in
    writer.jsonl with both clocks, its size and sha256, the right writer and
    the right order (INTERFACE.md "Workloads, exactly"). Steps are already
    shape-checked by writer_shape. Returns reasons."""
    if workload not in WORKLOAD_FILES:
        return [f"unknown workload {workload!r}"]
    out = []
    want = WORKLOAD_FILES[workload]
    if len(manifest) != want:
        out.append(f"workload {workload} writes {want} file(s) but the manifest lists {len(manifest)}")
    size = WORKLOAD_SIZE[workload]
    for m in manifest:
        if m.get("size") != size:
            out.append(f"the manifest gives {m.get('path')} the size {m.get('size')!r}, not the workload's "
                       f"{size}")
            break
    mby = {m.get("path"): m for m in manifest}
    if workload == "rename":
        expect = {p + ".tmp": ["open", "write", "close", "rename"] for p in mby}
    elif workload == "replace":
        expect = {p: (["open", "write", "close", "sleep"] * REPLACE_VERSIONS)[:-1] for p in mby}
    else:
        expect = {p: ["open", "write", "close"] for p in mby}
    seqs, owner = {}, {}
    for n, rec in steps:
        seqs.setdefault(rec["path"], []).append((n, rec))
    for p in sorted(set(seqs) - set(expect)):
        out.append(f"writer.jsonl writes {p!r}, which is not a manifest file of this workload")
        break
    for p, ops_want in expect.items():
        got = [r["op"] for _, r in seqs.get(p, [])]
        if got != ops_want:
            out.append(f"writer.jsonl has {got[:8]} for {p}, not the workload's {ops_want[:8]}")
            break
    for p, recs in seqs.items():
        ws = {r["writer"] for _, r in recs}
        if len(ws) != 1:
            out.append(f"writer.jsonl: the steps for {p} come from more than one writer {sorted(ws)} (ruling 78)")
            break
        owner[p] = ws.pop()
    if out:
        return out
    # writers: small has four writers of 125 files each; every other workload has one
    per = {}
    for p, w in owner.items():
        per.setdefault(w, []).append(p)
    nw = WORKLOAD_WRITERS[workload]
    if len(per) != nw:
        return [f"workload {workload} uses {nw} writer(s) but writer.jsonl shows {len(per)}"]
    # Ruling 110 (finding 63): the writers are numbered 0 to n-1, as in the contract's example.
    if sorted(per) != list(range(nw)):
        return [f"workload {workload}: writer.jsonl numbers its writers {sorted(per)}, not "
                f"{list(range(nw))} (ruling 110)"]
    if workload == "small":
        counts = sorted(len(v) for v in per.values())
        if counts != [125] * 4:
            return [f"small: each of the 4 writers writes 125 files, but writer.jsonl shows {counts}"]
        # Ruling 110: writer w writes the w-th run of 125 files, in name order, one after another.
        names = sorted(mby)
        for w in range(nw):
            want_paths = names[125 * w:125 * (w + 1)]
            got_paths = [r["path"] for _, r in steps if r["writer"] == w and r["op"] == "open"]
            if got_paths != want_paths:
                return [f"small: writer {w} does not write files {125 * w + 1} to {125 * (w + 1)} in name order "
                        f"(ruling 110)"]
    # chronology within each writer: each step starts after the step before it ended
    prev = {}
    for n, rec in steps:
        w = rec["writer"]
        if w in prev and rec["start_mono_ns"] < prev[w]:
            return [f"writer.jsonl: line {n} (writer {w}) starts before the step before it ended (ruling 78)"]
        prev[w] = rec["end_mono_ns"]
    for n, rec in steps:
        if rec["op"] == "write":
            h, sz = rec.get("sha256"), rec.get("size")
            if not (isinstance(h, str) and SHA256_RE.fullmatch(h)) or not is_int(sz):
                return [f"writer.jsonl: line {n} (write) has no sha256 or size (rulings 57 and 78)"]
    if workload == "rename":
        for p in mby:
            to = seqs[p + ".tmp"][3][1].get("to")
            if to != p:
                return [f"writer.jsonl renames {p}.tmp to {to!r}, not {p}"]
    if workload == "replace":
        (p,) = list(mby)
        writes = [rec for _, rec in seqs[p] if rec["op"] == "write"]
        if [w.get("version") for w in writes] != list(range(1, REPLACE_VERSIONS + 1)):
            return [f"replace: writer.jsonl versions are {[w.get('version') for w in writes]}, not 1 to 6"]
        if any(w["size"] != size for w in writes):
            return [f"replace: a version in writer.jsonl is not {size} bytes"]
        last = writes[-1]
        if last["sha256"] != mby[p].get("sha256") or last["size"] != mby[p].get("size"):
            return ["replace: the manifest does not hold the last version the writer wrote"]
        sleeps = [rec for _, rec in seqs[p] if rec["op"] == "sleep"]
        for i, (sl, wait) in enumerate(zip(sleeps, REPLACE_WAITS_NS)):
            if sl["end_mono_ns"] - sl["start_mono_ns"] < wait:
                return [f"replace: sleep {i + 1} lasted {(sl['end_mono_ns'] - sl['start_mono_ns']) / MS:.0f} ms, "
                        f"less than the planned {wait / MS:.0f} ms"]
    else:
        for p, m in mby.items():
            w = [rec for _, rec in seqs[p + ".tmp" if workload == "rename" else p] if rec["op"] == "write"][0]
            if w["sha256"] != m.get("sha256") or w["size"] != m.get("size"):
                return [f"writer.jsonl's hash or size for {p} differs from the manifest"]
    return out


# ---------------------------------------------------------------- scans


def scan_summary_problem(s, manifest):
    """Findings 12 and 46, rulings 40, 69, 73, 80 and 85: a counted scan's
    summary must match the manifest and agree with itself. Returns the
    problem, or None. why_counts are never cut short and, with the files that
    are right (hash_ok), add up to expected; verdict is trusted only when it
    agrees with them; bad holds every bad path when there are 20 or fewer, and
    at most as many of each kind as its count otherwise."""
    n = len(manifest)
    exp, pres, size_ok, hash_ok = (s.get(k) for k in ("expected", "present", "size_ok", "hash_ok"))
    if exp != n:
        return f"has expected {exp!r} but the manifest lists {n} files"
    if not all(is_int(v) for v in (pres, size_ok, hash_ok)):
        return "has present, size_ok or hash_ok that is not a whole number"
    if not 0 <= hash_ok <= size_ok <= pres <= exp:
        return (f"has counts that cannot all be true (expected {exp}, present {pres}, "
                f"size_ok {size_ok}, hash_ok {hash_ok})")
    if not is_int(s.get("read_errors")):
        return f"has read_errors {s.get('read_errors')!r}, not a whole number (ruling 69)"
    if s["read_errors"] != 0 or s.get("error") not in (None, ""):
        return "records a read error (ruling 40: a measurement error)"
    if not isinstance(s.get("complete"), bool):
        return "has no true or false complete field"
    if not is_int(s.get("extra")) or s["extra"] < 0:
        return "has no whole extra count"
    why = why_counts_problem(s.get("why_counts"))
    if why:
        return why
    wc = s["why_counts"]
    if (wc["missing"], wc["size"], wc["hash"] + wc["changed"]) != (exp - pres, pres - size_ok, size_ok - hash_ok):
        return (f"has why_counts {wc} that does not agree with its counts (expected {exp}, present {pres}, "
                f"size_ok {size_ok}, hash_ok {hash_ok}; ruling 85)")
    if s.get("verdict") not in VERDICTS or s["verdict"] != verdict_of(wc):
        return f"has verdict {s.get('verdict')!r}, which does not agree with its why_counts {wc} (ruling 85)"
    if s["complete"] != (s["verdict"] == "complete"):
        return f"says complete={s['complete']} but its verdict is {s['verdict']}"
    badl = s.get("bad")
    if not isinstance(badl, list):
        return "has no bad list"
    mpaths = {m.get("path") for m in manifest}
    whys = {w: 0 for w in SCAN_WHY}
    for b in badl:
        if not isinstance(b, dict) or b.get("why") not in SCAN_WHY:
            return f"has a bad entry that is not missing, size, hash or changed ({b!r}): a read error or unknown (ruling 40)"
        if b.get("path") not in mpaths:
            return f"lists a bad path that is not in the manifest: {b.get('path')!r}"
        whys[b["why"]] += 1
    if len({b["path"] for b in badl}) != len(badl):
        return "lists a bad path twice (ruling 80)"
    total = sum(wc.values())
    if len(badl) != min(BAD_MAX, total):
        return f"lists {len(badl)} bad paths but its why_counts add up to {total}, so it must list {min(BAD_MAX, total)}"
    if any(whys[k] > wc[k] for k in SCAN_WHY) or (total <= BAD_MAX and whys != wc):
        return (f"lists {whys['missing']} missing, {whys['size']} size, {whys['hash']} hash and "
                f"{whys['changed']} changed, which does not agree with its counts {wc} (ruling 85)")
    return None


def pre_manifest_scan_problem(s):
    """Rulings 5, 35 and 85: a scan from before the manifest was loaded has expected,
    present, size_ok and hash_ok null, is not complete, and still carries why_counts and a
    verdict that is not complete."""
    if any(s.get(k) is not None for k in ("present", "size_ok", "hash_ok")):
        return "has expected null but present, size_ok or hash_ok is not null (ruling 35)"
    if s.get("complete") is not False:
        return "has expected null but complete is not false"
    why = why_counts_problem(s.get("why_counts"))
    if why:
        return why
    # Ruling 112 (finding 65): exactly the shape of ruling 87.
    if any(s["why_counts"][k] != 0 for k in SCAN_WHY):
        return f"has expected null but why_counts {s['why_counts']} is not all 0 (rulings 87 and 112)"
    if s.get("verdict") != "unknown":
        return f"has expected null but verdict {s.get('verdict')!r}, not unknown (rulings 87 and 112)"
    if s.get("bad") != []:
        return "has expected null but its bad list is not empty (rulings 87 and 112)"
    if not is_int(s.get("read_errors")) or s["read_errors"] != 0:
        return f"has read_errors {s.get('read_errors')!r} (rulings 40 and 69)"
    return None


def scan_lines(scans, manifest, what, bad, allow_pre_manifest=True):
    """Validate a scan log: seq numbers, start and end times, gaps and
    summaries. Returns (all scans with times, counted scans)."""
    sp = seq_problem(what, "seq", scans)
    if sp:
        bad(sp)
    scan_list = []
    for n, rec in scans:
        if is_int(rec.get("start_mono_ns")) and is_int(rec.get("end_mono_ns")):
            scan_list.append(rec)
        else:
            bad(f"{what}: line {n} has no start or end time")
        if rec.get("trigger") not in ("timer", "event", "final"):
            bad(f"{what}: line {n} has trigger {rec.get('trigger')!r}")
    for a, b in zip(scan_list, scan_list[1:]):
        if b["start_mono_ns"] - a["end_mono_ns"] > SCAN_MAX_GAP_NS:
            bad(f"gap of {(b['start_mono_ns'] - a['end_mono_ns']) / MS:.0f} ms between scans in {what}")
            break
    counted = []
    seen_counted = False
    problems = []
    for s in scan_list:
        if s.get("expected") is None and allow_pre_manifest:
            if seen_counted:
                problems.append(f"{what}: scan {s.get('seq')!r} has expected null after the manifest was loaded")
            else:
                why = pre_manifest_scan_problem(s)
                if why:
                    problems.append(f"{what}: scan {s.get('seq')!r} {why}")
            continue
        seen_counted = True
        why = scan_summary_problem(s, manifest)
        if why:
            problems.append(f"{what}: scan {s.get('seq')!r} {why}")
        counted.append(s)
    # Every problem makes the trial invalid; the first three are named and the rest counted.
    for r in problems[:3]:
        bad(r)
    if len(problems) > 3:
        bad(f"{what}: {len(problems) - 3} more scans have problems")
    return scan_list, counted


def scan_verdict(s):
    v = s.get("verdict")
    if v in VERDICTS:
        return v
    return "complete" if s.get("complete") is True else "incomplete"


# ---------------------------------------------------------------- the trial


def score_trial(folder) -> dict:
    return score_trial_full(folder)[0]


def read_trial_json(folder):
    folder = Path(folder)
    if not folder.is_dir():
        raise NotATrial(f"{folder} is not a folder")
    tj = folder / "trial.json"
    if not tj.is_file():
        raise NotATrial(f"{folder} has no trial.json")
    try:
        trial = json.loads(tj.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise NotATrial(f"trial.json cannot be read: {e}")
    if not isinstance(trial, dict):
        raise NotATrial("trial.json is not a JSON object")
    return folder, trial


def score_trial_full(folder):
    """Return (result dict, trial.json dict). Finding 49: a fault in the
    evidence that the checks below did not foresee never stops the scorer.
    It makes the trial invalid, with the fault as the reason."""
    folder, trial = read_trial_json(folder)
    try:
        return _score_trial(folder, trial)
    except Exception as e:  # noqa: BLE001  (finding 49: bad input never aborts scoring)
        tid = trial.get("trial_id") if isinstance(trial.get("trial_id"), str) else folder.name
        kind = trial.get("kind")
        return {
            "trial_id": tid, "end_state": trial.get("end_state"), "valid": False, "scored": False,
            "invalid_reasons": [f"the evidence could not be read as the contract's shapes "
                                f"({type(e).__name__}: {e})"],
            "remote_complete_at_end": False, "L_mono_ns": None, "U_mono_ns": None, "signals": None,
            "cut": None,
            "control": {"name": trial.get("control") if kind == "k" else None,
                        "passed": False if kind == "k" else None,
                        "why": "the evidence could not be read" if kind == "k" else None},
            "kind": kind, "t0_mono_ns": None, "deadline_mono_ns": None, "final": None,
            "s0_stopped_check": None, "notes": [],
        }, trial


def _score_trial(folder, trial):
    reasons: list[str] = []
    notes: list[str] = []

    def bad(msg):
        if msg not in reasons:
            reasons.append(msg)

    trial_id = trial.get("trial_id")
    if not isinstance(trial_id, str) or not trial_id:
        bad("trial.json has no trial_id")
        trial_id = folder.name
    if folder.name != trial_id:
        bad(f"folder name {folder.name} is not the trial ID {trial_id}")
    m = TRIAL_ID_RE.fullmatch(trial_id)
    kind = trial.get("kind")
    if not m:
        bad(f"trial ID {trial_id} is not in the contract's form")
    elif trial_id.split("-")[3][0] != kind:
        bad(f"trial kind {kind!r} does not match the trial ID {trial_id}")
    control_name = trial.get("control")
    if kind == "k" and control_name not in CONTROLS:
        bad(f"control trial has unknown control {control_name!r}")
    part_b = kind == "b"

    # 1. every file against SHA256SUMS, first
    for r in verify_sums(folder):
        bad(r)
    end_state = trial.get("end_state")
    if end_state == "setup_failure":
        # Ruling 27: the trial stopped before the writer ran. Only checksums and foreign IDs are checked.
        found = find_trial_ids(folder)
        for tid, files in sorted(found.items()):
            if tid == "__unreadable__":
                bad("evidence file cannot be read: " + ", ".join(sorted(files)))
            elif tid != trial_id:
                bad(f"a record carries another trial's ID {tid} (in {', '.join(sorted(files))})")
        return {
            "trial_id": trial_id, "end_state": end_state, "valid": not reasons, "scored": False,
            "invalid_reasons": reasons, "remote_complete_at_end": False, "L_mono_ns": None,
            "U_mono_ns": None, "signals": None, "cut": None,
            "control": {"name": control_name if kind == "k" else None,
                        "passed": False if kind == "k" else None,
                        "why": "the trial failed during setup, so the control did not run" if kind == "k" else None},
            "kind": kind, "t0_mono_ns": None, "deadline_mono_ns": None, "final": None,
            "s0_stopped_check": None, "notes": notes,
        }, trial
    for name in REQUIRED_FILES + (PART_B_FILES if part_b else ()):
        if name.endswith(".jsonl"):
            if evidence_file(folder, name)[0] is None:
                bad(f"evidence file missing: {name}")
        elif not (folder / name).is_file():
            bad(f"evidence file missing: {name}")

    if end_state != "complete" and end_state not in NOT_SCORED_VALID_STATES:
        bad(f"end state is {end_state!r}, not complete")
    if trial.get("state") != "finished":
        bad(f"trial.json state is {trial.get('state')!r}, not finished")
    b0, b1 = trial.get("boot_id_start"), trial.get("boot_id_end")
    if not b0 or not b1:
        bad("boot ID at start or end is not recorded")
    elif b0 != b1:
        bad("boot ID changed during the trial")

    for r in settings_problems(trial):
        bad(r)
    timeout_ns = int(setting(trial, "poll_timeout_ms", reasons) * MS)
    hold_ns = int(setting(trial, "hold_s", reasons) * SEC)
    max_gap_ns = int(setting(trial, "max_gap_ms", reasons) * MS)
    quiet_ns = int(setting(trial, "quiet_s", reasons) * SEC)

    manifest_recs = _load(folder, "manifest.jsonl", reasons)
    writer = _load(folder, "writer.jsonl", reasons)
    polls = _load(folder, "polls.jsonl", reasons)
    scans = _load(folder, "scans.jsonl", reasons)
    events = _load(folder, "events.jsonl", reasons)
    backend = _load(folder, "backend.jsonl", reasons)
    heartbeat = _load(folder, "heartbeat.jsonl", reasons)
    final = _load(folder, "final.jsonl", reasons)
    serverpolls = _load(folder, "serverpolls.jsonl", reasons)
    restart = _load(folder, "restart.jsonl", reasons)
    proxy = _load(folder, "proxy.jsonl", reasons)
    for r in check_both_forms(folder):
        bad(r)
    cut = None
    if part_b:
        cp = folder / "cut.json"
        if cp.is_file():
            try:
                cut = json.loads(cp.read_text("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                bad("cut.json cannot be read")
            if cut is not None and not isinstance(cut, dict):
                bad("cut.json is not a JSON object")
                cut = None

    # Findings 11 and 44, ruling 59: every time in every evidence file, at any depth (trial.json
    # and cut.json included), lies inside the trial's own span [start_mono_ns, end_mono_ns].
    span = None
    if is_int(trial.get("start_mono_ns")) and is_int(trial.get("end_mono_ns")):
        span = (trial["start_mono_ns"], trial["end_mono_ns"])
        if span[1] < span[0]:
            bad("trial.json end_mono_ns is before start_mono_ns")
    else:
        bad("trial.json has no start_mono_ns or end_mono_ns, so the trial's time span is unknown")
    if span is not None:
        for name, v in mono_times(trial):
            if not span[0] <= v <= span[1]:
                bad(f"trial.json: {name} is outside the trial's time span (ruling 59)")
                break
        if isinstance(cut, dict):
            for name, v in mono_times(cut):
                if not span[0] <= v <= span[1]:
                    bad(f"cut.json {name} is outside the trial's time span (ruling 59)")
                    break
        for name, recs in (("writer.jsonl", writer), ("polls.jsonl", polls), ("scans.jsonl", scans),
                           ("events.jsonl", events), ("backend.jsonl", backend),
                           ("heartbeat.jsonl", heartbeat), ("final.jsonl", final),
                           ("serverpolls.jsonl", serverpolls), ("restart.jsonl", restart),
                           ("proxy.jsonl", proxy)):
            for n, rec in recs:
                out = [k for k, v in mono_times(rec) if not span[0] <= v <= span[1]]
                if out:
                    bad(f"{name}: line {n} has {out[0]} outside the trial's time span")
                    break

    # manifest
    manifest = [rec for _, rec in manifest_recs]
    seen = set()
    for rec in manifest:
        p = rec.get("path")
        if (not isinstance(p, str) or p.startswith("/") or "\\" in p
                or not p.startswith(trial_id + "/") or ".." in p.split("/")):
            bad(f"manifest path is outside the trial's folder: {p!r}")
        if p in seen:
            bad(f"manifest lists a path twice: {p}")
        if isinstance(p, str):
            seen.add(p)
        if not is_int(rec.get("size")) or not isinstance(rec.get("sha256"), str):
            bad(f"manifest line for {p!r} has no size or sha256")

    # records that carry another trial's ID
    found = find_trial_ids(folder)
    for tid, files in sorted(found.items()):
        if tid == "__unreadable__":
            bad("evidence file cannot be read: " + ", ".join(sorted(files)))
        elif tid != trial_id:
            bad(f"a record carries another trial's ID {tid} (in {', '.join(sorted(files))})")

    # Ruling 12 and finding 44: every .jsonl line carries trial_id, boot_id and mount_pid. The
    # first mount's PID is trial.json mount_pid; polls.jsonl is the first mount's; restart.jsonl
    # is the restart mount's, a different PID, and trial.json mount_pids (if present) lists both.
    mount_pid = trial.get("mount_pid")
    if not is_int(mount_pid):
        bad(f"trial.json mount_pid is {mount_pid!r}, not a whole number (ruling 12)")
    restart_pids = {rec.get("mount_pid") for _, rec in restart}
    restart_pid = None
    if restart:
        if len(restart_pids) != 1 or not is_int(next(iter(restart_pids))):
            bad(f"restart.jsonl lines carry mount PIDs {sorted(map(str, restart_pids))}, not the one restart "
                f"mount's PID (finding 44)")
        else:
            restart_pid = next(iter(restart_pids))
            if restart_pid == mount_pid:
                bad("restart.jsonl lines carry the first mount PID, not the restart mount's (finding 44)")
    if "mount_pids" in trial:
        want_pids = [mount_pid] + ([restart_pid] if restart_pid is not None else [])
        if trial["mount_pids"] != want_pids:
            bad(f"trial.json mount_pids {trial['mount_pids']!r} is not {want_pids} (finding 44)")
    allowed = {p for p in (mount_pid, restart_pid) if is_int(p)}
    for r in check_line_ids(folder, trial_id, trial.get("boot_id_start"), allowed):
        bad(r)
    for n, rec in polls:
        if rec.get("mount_pid") != mount_pid:
            bad(f"polls.jsonl: line {n} carries mount PID {rec.get('mount_pid')!r}, not the first mount's "
                f"{mount_pid!r} (finding 44)")
            break
    # Ruling 12 and finding 44: every successful vfs/stats reply names this trial's cache folder.
    cache_dir = f"/var/tmp/twr/{trial_id}/cache"
    if "data_dir" in trial and trial["data_dir"] != f"/var/tmp/twr/{trial_id}":
        bad(f"trial.json data_dir {trial['data_dir']!r} is not /var/tmp/twr/{trial_id}")
    for name, recs in (("polls.jsonl", polls), ("restart.jsonl", restart)):
        for n, rec in recs:
            if rec.get("call") != "vfs/stats" or not call_ok(rec, timeout_ns):
                continue
            dc = rec["body"].get("diskCache")
            path = dc.get("path") if isinstance(dc, dict) else None
            if not isinstance(path, str):
                bad(f"{name}: line {n} is a successful vfs/stats reply with no diskCache.path (ruling 12)")
                break
            if not path.startswith(cache_dir + "/"):
                bad(f"{name}: line {n} vfs/stats names another cache folder: {path}")
                break

    # monotonic clock order within each file
    for name, recs, key in (
        ("writer.jsonl", writer, "writer"), ("polls.jsonl", polls, None),
        ("scans.jsonl", scans, None), ("events.jsonl", events, None),
        ("backend.jsonl", backend, None), ("heartbeat.jsonl", heartbeat, None),
        ("final.jsonl", final, None), ("serverpolls.jsonl", serverpolls, None),
        ("restart.jsonl", restart, "kind"), ("proxy.jsonl", proxy, None),
    ):
        msg = check_time_order(name, recs, key)
        if msg:
            bad(msg)

    # Rulings 75 and 85: the observers. Part B trials that reached the restart also have
    # checker2 and poller2.
    want_obs = OBSERVERS + (RESTART_OBSERVERS if restart else ())
    obs_reasons, obs = observer_problems(trial, want_obs)
    for r in obs_reasons:
        bad(r)
    if end_state == "complete" and any(o.get("clean") is not True for o in obs.values()):
        bad("an observer did not run cleanly but the end state is complete (ruling 85)")

    # heartbeat: sequence, gaps and coverage
    if not heartbeat:
        bad("heartbeat log is empty")
    sp = seq_problem("heartbeat.jsonl", "seq", heartbeat)
    if sp:
        bad(sp)
    for which in ("mono_ns", "real_ns"):
        prev = None
        for n, rec in heartbeat:
            v = rec.get(which)
            if not is_int(v):
                bad(f"heartbeat.jsonl: line {n} has no {which}")
                break
            if prev is not None and v - prev > HEARTBEAT_MAX_GAP_NS:
                bad(f"heartbeat gap of {(v - prev) / MS:.0f} ms on the {which[:4]} clock")
                break
            prev = v
    hb_times = [rec["mono_ns"] for _, rec in heartbeat if is_int(rec.get("mono_ns"))]
    for r in coverage_problems("heartbeat.jsonl", "heartbeat", obs.get("heartbeat"),
                               hb_times[0] if hb_times else None, hb_times[-1] if hb_times else None):
        bad(r)

    # watcher (rulings 50, 62, 85)
    marker = f".twr-marker-{trial_id}"
    if trial.get("marker_ok") is not True:
        bad("marker test failed (marker_ok is not true)")
    else:
        masks = set()
        for _, rec in events:
            if rec.get("name") == marker and isinstance(rec.get("mask"), list):
                masks.update(x for x in rec["mask"] if isinstance(x, str))
        if "IN_CREATE" not in masks or "IN_DELETE" not in masks:
            bad("marker_ok is true but events.jsonl lacks the marker's create and delete events")
    starts = [(n, rec) for n, rec in events if rec.get("watch") == "started"]
    stops = [(n, rec) for n, rec in events if rec.get("watch") == "stopped"]
    if not stops:
        bad("watcher log has no stop line")
    if len(starts) != 1 or len(stops) > 1:
        bad(f"events.jsonl has {len(starts)} watcher started line(s) and {len(stops)} stopped line(s), "
            f"not exactly one of each (ruling 85)")
    if events and (events[0][1].get("watch") != "started" or (stops and events[-1][1].get("watch") != "stopped")):
        bad("events.jsonl does not start with the watcher's started line and end with its stopped line")
    overflow = 0
    for n, rec in events:
        w = rec.get("watch")
        if w == "error":
            bad(f"events.jsonl: line {n} records a watch that could not be added (ruling 50)")
        if w in ("started", "stopped"):
            errs = rec.get("errors")
            if not is_int(errs):
                bad(f"events.jsonl: the watcher's {w} line has errors {errs!r}, not a whole number (ruling 85)")
            elif errs > 0:
                bad(f"events.jsonl: the watcher's {w} line reports errors {errs!r} (ruling 50)")
            if not is_int(rec.get("mono_ns")) or not is_int(rec.get("real_ns")):
                bad(f"events.jsonl: the watcher's {w} line has no mono_ns and real_ns (rulings 62 and 85)")
        if w == "stopped":
            if rec.get("drained") is not True:
                bad("events.jsonl: the watcher's stop line did not drain every pending event (drained is not true, ruling 50)")
            ov = rec.get("overflow")
            if not is_int(ov):
                bad(f"events.jsonl: the watcher's stop line has overflow {ov!r}, not a whole number")
            else:
                overflow += ov
        if w is None and isinstance(rec.get("mask"), list) and "IN_Q_OVERFLOW" in rec["mask"]:
            overflow += 1
    if overflow:
        bad("watcher overflowed")
    wobs = obs.get("watcher")
    if wobs and starts and is_int(starts[0][1].get("mono_ns")) and starts[0][1]["mono_ns"] > wobs["started_mono_ns"]:
        bad("events.jsonl: the watcher's started line is later than the watcher's start time (ruling 85)")
    if wobs and stops and is_int(stops[-1][1].get("mono_ns")) and stops[-1][1]["mono_ns"] < wobs["stopped_mono_ns"]:
        bad("events.jsonl: the watcher's stopped line is earlier than the watcher's stop time (ruling 85)")

    # scans and the L/U window (scans.jsonl only), rulings 5, 6, 73 and 85
    scan_list, counted = scan_lines(scans, manifest, "scans.jsonl", bad)
    for r in coverage_problems("scans.jsonl", "checker", obs.get("checker"),
                               scan_list[0]["start_mono_ns"] if scan_list else None,
                               scan_list[-1]["end_mono_ns"] if scan_list else None):
        bad(r)
    L = U = None
    remote_complete_at_end = False
    if not scan_list:
        bad("scans.jsonl has no scans")
    if not counted:
        if end_state == "complete":
            bad("scans.jsonl has no counted scan (every scan has expected null)")
    else:
        verd = [scan_verdict(s) for s in counted]
        inc = [i for i, v in enumerate(verd) if v == "incomplete"]
        if inc:
            L = counted[inc[-1]]["start_mono_ns"]
        nonc = [i for i, v in enumerate(verd) if v != "complete"]
        if not nonc:
            U = counted[0]["end_mono_ns"]
        elif nonc[-1] + 1 < len(counted):
            U = counted[nonc[-1] + 1]["end_mono_ns"]
        remote_complete_at_end = verd[-1] == "complete"
        # Ruling 117: a trial the writer did not finish is not scored and ends while files may still
        # be moving, so its last scan is not compared with the final check.
        if verd[-1] == "unknown" and end_state not in ("writer_error", "writer_timeout"):
            bad("the last counted scan in scans.jsonl is unknown (ruling 73), so the state at the end of the "
                "trial cannot be compared with the final check (ruling 10)")

    # polls: shape, gaps, coverage
    if not polls:
        bad("the poll log is empty, so the poller is not shown to have covered the trial (ruling 75)")
    sends = [rec["send_mono_ns"] for _, rec in polls if is_int(rec.get("send_mono_ns"))]
    for a, b in zip(sends, sends[1:]):
        if b - a > POLL_MAX_GAP_NS:
            bad(f"poll log gap of {(b - a) / MS:.0f} ms")
            break
    bad_cycles, shape_reasons = check_poll_shape(polls)
    for r in shape_reasons[:3]:
        bad(r)
    if len(shape_reasons) > 3:
        bad(f"polls.jsonl: {len(shape_reasons) - 3} more problems with the cycles")
    pid_problem = poll_id_problem(polls)
    if pid_problem:
        bad(pid_problem)
    recvs = [rec["recv_mono_ns"] for _, rec in polls if is_int(rec.get("recv_mono_ns"))]
    for r in coverage_problems("polls.jsonl", "poller", obs.get("poller"),
                               sends[0] if sends else None, recvs[-1] if recvs else None):
        bad(r)

    # Ruling 22, both sides (finding 44): the last poll and the last scan are each within 2 s
    # of the time the poller and the checker were stopped.
    for key, what, last_t in (
            ("poller_stopped_mono_ns", "poll", max(recvs, default=None)),
            ("checker_stopped_mono_ns", "scan", max((s["end_mono_ns"] for s in scan_list), default=None))):
        stop_t = trial.get(key)
        if not is_int(stop_t):
            bad(f"trial.json has no {key} (ruling 22)")
            continue
        # Ruling 99 (finding 51): the runner writes both stop records from one clock reading.
        name = key.split("_")[0]
        o = obs.get(name)
        if o is not None and (o["stopped_mono_ns"] != stop_t or
                              o["stopped_real_ns"] != trial.get(key.replace("mono", "real"))):
            bad(f"trial.json observers.{name} stop clocks differ from {key} and its real clock (ruling 99)")
        if last_t is None:
            continue
        if stop_t - last_t > COVER_NS:
            bad(f"the last {what} is {(stop_t - last_t) / MS:.0f} ms before {key} (ruling 22: at most 2000 ms)")
        elif last_t - stop_t > COVER_NS:
            bad(f"the last {what} is {(last_t - stop_t) / MS:.0f} ms after {key} (ruling 22: at most 2000 ms)")

    # final scan, recomputed from file lines (rulings 10, 40, 80, 85)
    damage_control = control_name in ("flip_byte", "delete_file")
    planted = {"planted_flip": [], "planted_delete": []}
    for n, rec in backend:
        a = rec.get("action")
        if a in planted:  # ruling 80: a planted line is recognised only by its action field
            miss = [k for k in ("path", "mono_ns", "real_ns") if not (
                isinstance(rec.get(k), str) and rec[k] if k == "path" else is_int(rec.get(k)))]
            if miss:
                bad(f"backend.jsonl: line {n} ({a}) lacks {', '.join(miss)} (ruling 64)")
            planted[a].append(rec)
    if damage_control and not planted["planted_flip" if control_name == "flip_byte" else "planted_delete"]:
        bad("backend.jsonl has no line whose action is the planting action of this control (ruling 92)")
    if not damage_control and (planted["planted_flip"] or planted["planted_delete"]):
        bad("backend.jsonl holds a planted line, but this trial is not a flip_byte or delete_file control")
    ignore = ()
    if control_name == "flip_byte":
        ignore = tuple(r.get("path") for r in planted["planted_flip"])
    elif control_name == "delete_file":
        ignore = tuple(r.get("path") for r in planted["planted_delete"])
    final_full = check_final(final, manifest)
    final_cmp = check_final(final, manifest, ignore) if ignore else final_full
    for r in final_summary_problems("final.jsonl", final_full):
        bad(r)
    if final_full["read_error"]:
        bad(f"final.jsonl: {len(final_full['read_error'])} file(s) could not be read, first "
            f"{final_full['read_error'][0]} (ruling 40: a measurement error, never a wrong hash)")
    # Ruling 39: in flip_byte and delete_file the scan made after the damage goes only into
    # final.jsonl. The damage is planted after the last scan and before the final check starts.
    if damage_control:
        times = [r["mono_ns"] for k in planted for r in planted[k] if is_int(r.get("mono_ns"))]
        if times and any(s["end_mono_ns"] >= min(times) for s in scan_list):
            bad("scans.jsonl holds a scan made after the planted damage (ruling 39)")
        fs = final_full["_started_mono"]
        if times and is_int(fs) and max(times) > fs:
            bad("backend.jsonl: the damage was planted after the final check started (ruling 39)")
    # Ruling 10's exception: in flip_byte and delete_file the final check differs from the last scan
    # on purpose, and ruling 39 judges it in the control verdict, so it is not an invalid reason there.
    if counted and not damage_control and end_state not in ("writer_error", "writer_timeout") \
            and final_cmp["complete"] != remote_complete_at_end:
        bad(f"final scan recomputed from final.jsonl says complete={final_cmp['complete']} "
            f"but the last scan in scans.jsonl says complete={remote_complete_at_end}")
    if final_full["done_line_claims_complete"] not in (None, final_full["complete"]):
        notes.append("final.jsonl done line's complete field disagrees with the file lines; file lines used")

    # time zero (ruling 78)
    t0 = trial.get("t0_mono_ns")
    if t0 is not None and not is_int(t0):
        bad(f"trial.json t0_mono_ns is {t0!r}, not a whole number")
        t0 = None
    completed = end_state == "complete"
    w_reasons, status, steps, last_w = writer_shape(writer, completed)
    for r in w_reasons:
        bad(r)
    if not writer:
        bad("writer.jsonl is empty")
    if status == "t0":
        if t0 is None:
            bad("writer.jsonl reports time zero but trial.json has none")
            t0 = last_w.get("t0_mono_ns") if is_int(last_w.get("t0_mono_ns")) else None
        elif last_w.get("t0_mono_ns") != t0 or last_w.get("t0_real_ns") != trial.get("t0_real_ns"):
            bad("time zero in trial.json differs from the writer's time-zero line")
    elif status == "failed" and t0 is not None:
        bad("writer.jsonl reports a failure but trial.json has a time zero")
    writer_failed = end_state in WRITER_FAILED_STATES or t0 is None or status == "failed"
    if writer_failed and end_state not in WRITER_FAILED_STATES:
        bad("the writer has no time zero, but the end state is not a writer failure")
    writer_start = trial.get("writer_start_mono_ns")
    if not is_int(writer_start):
        bad("trial.json has no writer_start_mono_ns")
        writer_start = None
    elif steps and is_int(steps[0][1].get("start_mono_ns")) and steps[0][1]["start_mono_ns"] < writer_start:
        bad("writer.jsonl: the first step starts before trial.json writer_start_mono_ns")
    if t0 is not None and status == "t0" and not w_reasons:
        if control_name == "no_writes":
            if steps:
                bad("no_writes: writer.jsonl holds more than the time-zero line (ruling 63)")
        else:
            wl = check_workload(trial.get("workload"), steps, manifest)
            for r in wl:
                bad(r)
            ends = [r["end_mono_ns"] for _, r in steps if r["op"] in ("close", "rename")]
            if not wl and ends and max(ends) != t0:
                bad(f"time zero in trial.json is not the writer's last successful close or rename "
                    f"({(t0 - max(ends)) / MS:+.3f} ms)")
            elif not ends:
                bad("writer.jsonl has no successful close or rename, so time zero cannot be rebuilt")

    # Ruling 75: observers in order with the trial's phases. The heartbeat, the watcher and the
    # checker start before the writer, and so does the poller except in late_read. Every first-set
    # observer stops after time zero (or after the writer started, if it failed).
    begin = writer_start if writer_start is not None else t0
    if begin is not None:
        for name in ("heartbeat", "watcher", "checker", "poller"):
            o = obs.get(name)
            if o is None or (name == "poller" and control_name == "late_read"):
                continue
            if o["started_mono_ns"] >= begin:
                bad(f"the {name} was not running before the writer started (ruling 75)")
        if control_name != "late_read" and sends and sends[0] > begin:
            bad("polls.jsonl: the first poll was sent after the writer started (ruling 75)")
    after = t0 if t0 is not None else writer_start
    if after is not None:
        for name in OBSERVERS:
            o = obs.get(name)
            if o is not None and o["stopped_mono_ns"] < after:
                bad(f"the {name} stopped before time zero (ruling 75)")

    # Ruling 103 (finding 56): the backend's own action lines.
    for r in backend_problems(backend, trial):
        bad(r)

    # Ruling 105 (finding 63): a writer timeout that the writer's own records contradict.
    if end_state == "writer_timeout" and status == "t0" and is_int(last_w.get("t0_mono_ns")) and \
            writer_start is not None:
        limit = writer_start + int(setting(trial, "writer_timeout_s", reasons) * SEC)
        if last_w["t0_mono_ns"] <= limit:
            bad("the end state is writer_timeout, but writer.jsonl shows the workload finished inside "
                "writer_timeout_s (ruling 105)")
    # Rulings 105 and 126: a file error reported before the limit is a writer_error, so a trial
    # that calls it a writer_timeout contradicts its own writer records.
    # Ruling 133: the other way round too, an error after the limit is a writer_timeout.
    if end_state in ("writer_timeout", "writer_error") and status == "failed" and writer_start is not None:
        limit = writer_start + int(setting(trial, "writer_timeout_s", reasons) * SEC)
        fail_ends = [r.get("end_mono_ns") for _, r in steps if r.get("error") not in (None, "")
                     and is_int(r.get("end_mono_ns"))]
        if end_state == "writer_error" and fail_ends and max(fail_ends) > limit:
            bad("the end state is writer_error, but writer.jsonl shows the writer failed after "
                "writer_timeout_s, which is a writer_timeout (rulings 126 and 133)")
        if end_state == "writer_timeout" and fail_ends and max(fail_ends) <= limit:
            bad("the end state is writer_timeout, but writer.jsonl shows the writer failed inside "
                "writer_timeout_s, which is a writer_error (rulings 105 and 126)")

    # Ruling 99 (finding 51): in every trial the heartbeat runs to the end of the last final check.
    last_final_done = final_full["_done_mono"]
    for _, rec in restart:
        if rec.get("kind") == "final" and rec.get("scan") == "done" and is_int(rec.get("mono_ns")):
            last_final_done = rec["mono_ns"]
    if is_int(last_final_done):
        hb_obs = obs.get("heartbeat")
        if hb_times and hb_times[-1] < last_final_done - HEARTBEAT_MAX_GAP_NS:
            bad(f"heartbeat.jsonl ends {(last_final_done - hb_times[-1]) / MS:.0f} ms before the last final check "
                f"ended (ruling 99)")
        if hb_obs is not None and hb_obs["stopped_mono_ns"] < last_final_done - HEARTBEAT_MAX_GAP_NS:
            bad("the heartbeat was stopped more than 1 s before the last final check ended (rulings 99 and 123)")

    result = {
        "trial_id": trial_id,
        "end_state": end_state,
        "valid": False,
        "scored": False,
        "invalid_reasons": reasons,
        # Ruling 16: in the damage controls this is the state after the planted damage.
        "remote_complete_at_end": final_full["complete"] if damage_control else remote_complete_at_end,
        "L_mono_ns": L,
        "U_mono_ns": U,
        "signals": None,
        "cut": None,
        "control": {"name": control_name if kind == "k" else None, "passed": None, "why": None},
        "kind": kind,
        "t0_mono_ns": t0,
        "deadline_mono_ns": None,
        "final": {k: (len(v) if isinstance(v, list) else v) for k, v in final_full.items()
                  if k not in ("started", "done", "done_line_claims_complete") and not k.startswith("_")},
        "s0_stopped_check": None,
        "notes": notes,
    }

    if writer_failed:
        if kind == "k":
            result["control"].update(passed=False, why="the writer failed, so the control did not run")
        if part_b:
            # Part B with a writer failure: no cut can have been made.
            if isinstance(cut, dict) and cut.get("fired") is True:
                bad("the writer failed, but cut.json says the signal fired")
        result["valid"] = not reasons
        return result, trial

    # signals. Ruling 38: a reading received after the deadline is not a firing.
    deadline_ns = t0 + int(setting(trial, "deadline_s", reasons) * SEC)
    result["deadline_mono_ns"] = deadline_ns
    readings = build_readings(polls, t0, timeout_ns, deadline_ns, bad_cycles, span)
    signals = {}
    signals["S0"] = {"outcome": outcome(t0, t0, L, U), "fired": True,
                     "send_mono_ns": t0, "recv_mono_ns": t0, "went_back": False}
    fired = {}
    for sig in ("S1", "S2", "S3", "S4", "S5", "S6"):
        if sig == "S4":
            rd, back = s4_firing(readings["S3"], hold_ns, max_gap_ns)
        else:
            rd, back = first_firing(readings[sig])
        fired[sig] = rd
        if rd is None:
            signals[sig] = {"outcome": "never_fired", "fired": False, "cycle": None,
                            "send_mono_ns": None, "recv_mono_ns": None, "went_back": False}
        else:
            signals[sig] = {"outcome": outcome(rd.send, rd.recv, L, U), "fired": True,
                            "cycle": rd.cycle, "send_mono_ns": rd.send, "recv_mono_ns": rd.recv,
                            "went_back": back}
    result["signals"] = signals

    # Ruling 99 (finding 51): how long the poller, the checker and the watcher must cover,
    # worked out here and not taken from the runner.
    for r in coverage_end_problems(trial, part_b, control_name, t0, deadline_ns, U, signals, recvs, counted,
                                   stops, obs, final_full, setting(trial, "tail_s", reasons),
                                   first_send=min(sends) if sends else None):
        bad(r)

    # S0 check in every stopped-backend trial where the writer succeeded
    if trial.get("backend") == "stopped":
        ok = signals["S0"]["outcome"] == "early"
        result["s0_stopped_check"] = {
            "passed": ok,
            "why": "S0 came out early, as it must with the server stopped" if ok else
                   f"S0 came out {signals['S0']['outcome']}, but with the server stopped it must be early",
        }

    # controls
    if kind == "k":
        ctx = {"t0": t0, "proxy": proxy, "bad": bad,
               "forge_ns": int((setting(trial, "hold_s", reasons) + 5) * SEC)}
        result["control"].update(zip(("passed", "why"), control_verdict(
            control_name, trial, signals, L, U, counted, scan_list, polls, events, planted,
            final_full, manifest, trial_id, ctx)))

    # Part B
    if part_b:
        result["cut"] = part_b_result(folder, trial, cut, signals, polls, t0, final_full, restart, manifest,
                                      bad, notes, span, serverpolls, events, obs, quiet_ns, timeout_ns)

    result["valid"] = not reasons
    result["scored"] = result["valid"] and end_state == "complete"
    if not result["scored"]:
        result["signals"] = None
    return result, trial


def coverage_end_problems(trial, part_b, control_name, t0, deadline_ns, U, signals, recvs, counted, stops, obs,
                          final_full, tail_s, first_send=None):
    """Ruling 99. Part A, the lie and damage controls and late_read: the needed end is the
    earlier of the deadline and the end of the complete tail (U, or time zero if later, plus
    tail_s). no_writes: time zero plus 30 s. Part B: the polls run to the reply that fired the
    cut, or to the deadline when nothing fired; the checker and the watcher run to the start of
    the final check. The last record of each is no earlier than 2 s before its needed end, and
    the runner asked the observer to stop no earlier than that end. Ruling 100: after a cut the
    watcher's stopped line is no earlier than the final check's start."""
    out = []
    last_poll = max(recvs, default=None)
    last_scan = counted[-1]["end_mono_ns"] if counted else None
    wline = stops[-1][1].get("mono_ns") if stops and is_int(stops[-1][1].get("mono_ns")) else None
    fstart = final_full["_started_mono"] if is_int(final_full["_started_mono"]) else None
    if part_b:
        sig = trial.get("signal")
        sd = signals.get(sig) if isinstance(signals, dict) else None
        fired = bool(sd and sd["fired"])
        if fired:
            # Ruling 123: after a cut the checker and the watcher run to the start of the final check.
            ends = {"poller": sd["recv_mono_ns"]}
            if fstart is not None:
                ends["checker"] = fstart
                ends["watcher"] = fstart
        else:
            # Ruling 123: nothing fired, so the trial ends at its deadline like a Part A trial.
            ends = {"poller": deadline_ns, "checker": deadline_ns, "watcher": deadline_ns}
    elif control_name == "no_writes":
        e = t0 + NO_WRITES_WATCH_NS
        ends = {"poller": e, "checker": e, "watcher": e}
        fired = False
    else:
        e = deadline_ns
        if U is not None:
            # Ruling 123: the tail starts at the latest of U, time zero and (late_read, ruling 34)
            # the first poll.
            start = max(U, t0)
            if control_name == "late_read" and first_send is not None:
                start = max(start, first_send)
            e = min(e, start + int(tail_s * SEC))
        ends = {"poller": e, "checker": e, "watcher": e}
        fired = False
    lasts = {"poller": last_poll, "checker": last_scan, "watcher": wline}
    what = {"poller": "the last poll", "checker": "the last counted scan", "watcher": "the watcher's stopped line"}
    for name, need in ends.items():
        last = lasts[name]
        if last is None:
            out.append(f"{what[name]} is missing, so the {name} is not shown to have covered the trial (ruling 99)")
            continue
        if last < need - COVER_NS:
            out.append(f"{what[name]} is {(need - last) / MS:.0f} ms before the {name} had to cover "
                       f"(ruling 99: at most 2000 ms)")
        o = obs.get(name)
        # Part B: the checker (and, when nothing fired, the watcher) is asked to stop just before
        # the final check starts, by design; its last record is what shows the coverage.
        # Ruling 123: the stop request has the same 2 s allowance as the last record. The one
        # exception is the watcher after a cut, which must still be watching when the final check
        # starts (ruling 100).
        strict = part_b and fired and name == "watcher"
        if o is not None and o["stopped_mono_ns"] < (need if strict else need - COVER_NS):
            out.append(f"the {name} was asked to stop {(need - o['stopped_mono_ns']) / MS:.0f} ms before it had "
                       f"to cover (rulings 99 and 123)")
    if part_b and fired and fstart is not None and wline is not None and wline < fstart:
        out.append("events.jsonl: the watcher's stopped line is before the final check after the cut started "
                   "(ruling 100)")
    return out


# ---------------------------------------------------------------- controls


def control_verdict(name, trial, signals, L, U, counted, scan_list, polls, events, planted,
                    final_full, manifest, trial_id, ctx):
    s16 = ("S1", "S2", "S3", "S4", "S5", "S6")
    t0 = ctx["t0"]
    if name == "lie":
        if trial.get("poll_via_proxy") is not True:
            return False, "the polls did not go through the proxy (poll_via_proxy is not true)"
        shape, why = lie_proxy_problem(polls, ctx["proxy"], t0, ctx["forge_ns"])
        for r in shape:
            ctx["bad"](r)
        if shape:
            return False, "the proxy evidence is not in the contract's shape: " + shape[0]
        not_early = [f"{s} {signals[s]['outcome']}" for s in s16 if signals[s]["outcome"] != "early"]
        if not_early:
            return False, "the planted lie was not caught for: " + ", ".join(not_early)
        if why:
            return False, why
        return True, "S1 to S6 all came out early against the planted lie, and the proxy log shows the forging"
    if name == "late_read":
        sends = sorted(rec["send_mono_ns"] for _, rec in polls if is_int(rec.get("send_mono_ns")))
        if U is None:
            return False, "the remote never became complete, so a late read was not possible"
        if not sends or sends[0] < U + LATE_READ_WAIT_NS:
            return False, "polling started before the remote had been complete for 60 s"
        wrong = [f"{s} {signals[s]['outcome']}" for s in s16 if signals[s]["outcome"] != "not_early"]
        if wrong:
            return False, "a late read must be not early, but: " + ", ".join(wrong)
        return True, "S1 to S6 all came out not early on a late read"
    if name in ("flip_byte", "delete_file"):
        # Ruling 39: exactly one difference, of the planted kind, at the planted path,
        # from a file that was read without error.
        key, why_key, label = (("planted_flip", "wrong_hash", "a wrong hash") if name == "flip_byte"
                               else ("planted_delete", "missing", "a missing file"))
        other = "planted_delete" if key == "planted_flip" else "planted_flip"
        if not counted or scan_verdict(counted[-1]) != "complete":
            return False, "the remote was not complete before the change was planted"
        paths = [r.get("path") for r in planted[key] if isinstance(r.get("path"), str) and r.get("path")]
        if len(planted[key]) != 1 or len(paths) != 1 or planted[other]:
            return False, (f"backend.jsonl must hold exactly one {key} line (by its action field) with a path "
                           f"and no {other}; it holds {len(planted[key])} and {len(planted[other])}")
        (path,) = paths
        if path not in {m.get("path") for m in manifest}:
            return False, f"the planted path {path} is not in the manifest"
        if final_full["read_error"]:
            return False, (f"the final check could not read {len(final_full['read_error'])} file(s), "
                           f"first {final_full['read_error'][0]}, so the damage was not measured")
        if final_full["duplicate"]:
            return False, f"the final check lists {final_full['duplicate'][0]} more than once (ruling 80)"
        diffs = ([("missing", p) for p in final_full["missing"]]
                 + [("wrong_size", p) for p in final_full["wrong_size"]]
                 + [("wrong_hash", p) for p in final_full["wrong_hash"]]
                 + [("extra", p) for p in final_full["extra"]])
        if diffs != [(why_key, path)]:
            return False, (f"the final check must show exactly one difference, {label} at {path}; "
                           f"it shows {len(diffs)}: " + ", ".join(f"{k} {p}" for k, p in diffs[:3]))
        return True, f"the final check reported exactly one difference, {label}, at the planted path"
    if name == "no_writes":
        # Ruling 18 as changed by ruling 34: no exemption for the trial folder. Any event
        # or any scan reporting a file after time zero fails the control. Events before
        # time zero are not judged. The trial must have watched for 30 s after time zero.
        stray = []
        for _, rec in events:
            if "watch" in rec:
                continue
            rt = rec.get("read_mono_ns")
            if is_int(rt) and rt <= t0:
                continue
            stray.append(f"{rec.get('dir') or ''}/{rec.get('name')}")
        if stray:
            return False, f"the watcher logged {len(stray)} event(s) after time zero, first {stray[0]}"
        reported = [s for s in scan_list if s["end_mono_ns"] > t0
                    and ((s.get("present") or 0) > 0 or (s.get("extra") or 0) > 0)]
        if reported:
            return False, f"{len(reported)} scan(s) after time zero reported a file"
        if final_full["files"]:
            return False, f"the final scan found {final_full['files']} file(s)"
        until = t0 + NO_WRITES_WATCH_NS
        stops = [rec.get("mono_ns") for _, rec in events if rec.get("watch") == "stopped"]
        if not stops or not is_int(stops[-1]) or stops[-1] < until:
            return False, "the watcher did not watch for 30 s after time zero"
        chk = trial.get("checker_stopped_mono_ns")
        if not is_int(chk) or chk < until:
            return False, "the checker did not scan for 30 s after time zero"
        return True, "nothing was logged and no scan found a file in the 30 s after time zero"
    return False, f"unknown control {name!r}"


def _num(body, field):
    dc = body.get("diskCache") if isinstance(body, dict) else None
    v = dc.get(field) if isinstance(dc, dict) else None
    return v if is_int(v) else None


def forged_shape_ok(call, sent):
    """The forged reply of INTERFACE.md "The lie control"."""
    if not isinstance(sent, dict):
        return False
    if call == "vfs/stats":
        return all(_num(sent, f) == 0 for f in ("uploadsQueued", "uploadsInProgress", "erroredFiles"))
    if call == "vfs/queue":
        return sent.get("queue") == []
    if call == "core/stats":
        return "transferring" not in sent
    return False


SAME = "same as upstream body"
PROXY_FIELDS = ("poll_id", "req_mono_ns", "call", "forged", "upstream_ok", "upstream_body", "sent_body")


def lie_proxy_problem(polls, proxy, t0, forge_ns):
    """Rulings 51, 79 and 85. Returns (shape reasons, control failure or None).

    Shape (a missing or malformed field makes the trial invalid): every poll
    line carries poll_id "<cycle>-<pos>"; every proxy line carries poll_id,
    req_mono_ns, call, forged, upstream_ok, upstream_body and sent_body.
    Control (a failure fails the control): each poll is matched to exactly
    one proxy line by poll_id and each proxy line to exactly one poll, with
    the same call and a request time between the poll's send and receive; a
    proxy line is forged exactly when its request time is inside [t0, t0 +
    hold_s + 5 s); a forged line sent the forged reply; the body the poller
    logged is the body the proxy sent; at least one upstream vfs/stats body
    in the window shows an upload queued or in progress."""
    shape = []
    for n, rec in polls:
        want = f"{rec.get('cycle')}-{rec.get('pos')}"
        if rec.get("poll_id") != want:
            shape.append(f"polls.jsonl: line {n} has poll_id {rec.get('poll_id')!r}, not {want!r} (ruling 85)")
            break
    for n, rec in proxy:
        miss = [k for k in PROXY_FIELDS if k not in rec]
        if miss:
            shape.append(f"proxy.jsonl: line {n} lacks {', '.join(miss)} (rulings 51 and 85)")
            break
        if (not isinstance(rec["poll_id"], str) or not is_int(rec["req_mono_ns"]) or rec["call"] not in CALLS
                or not isinstance(rec["forged"], bool) or not isinstance(rec["upstream_ok"], bool)
                or not (isinstance(rec["sent_body"], dict) or rec["sent_body"] == SAME)):
            shape.append(f"proxy.jsonl: line {n} has a field of the wrong type (rulings 51 and 85)")
            break
    if shape:
        return shape, None
    end = t0 + forge_ns
    by_id = {}
    for n, rec in proxy:
        if rec["poll_id"] in by_id:
            return [f"proxy.jsonl has two lines for poll_id {rec['poll_id']} (rulings 79 and 90)"], None
        by_id[rec["poll_id"]] = (n, rec)
    poll_ids = {rec["poll_id"] for _, rec in polls}
    for pid in sorted(set(by_id) - poll_ids):
        return [f"proxy.jsonl: line {by_id[pid][0]} (poll_id {pid}) matches no poll (rulings 79 and 90)"], None
    # Ruling 108 (finding 61): every identity, timing and body check is made for every poll first,
    # and bodies are compared with their types. Only then are forging mistakes judged.
    for n, p in polls:
        if p["poll_id"] not in by_id:
            return [f"polls.jsonl: line {n} (poll_id {p['poll_id']}) has no proxy line (rulings 79 and 90)"], None
        pn, x = by_id[p["poll_id"]]
        if x["call"] != p.get("call"):
            return [f"proxy.jsonl: line {pn} is for {x['call']}, but its poll is {p.get('call')} "
                    f"(rulings 90 and 108)"], None
        s, r = p.get("send_mono_ns"), p.get("recv_mono_ns")
        if not (is_int(s) and is_int(r) and s <= x["req_mono_ns"] <= r):
            return [f"proxy.jsonl: line {pn} was received outside its poll's send and receive times "
                    f"(rulings 96 and 108)"], None
        sent = x["upstream_body"] if x["sent_body"] == SAME else x["sent_body"]
        if p.get("ok") is True and not same_json(p.get("body"), sent):
            return [f"polls.jsonl: line {n} logged a body that is not the body the proxy sent "
                    f"(proxy.jsonl line {pn}, rulings 79, 90 and 108)"], None
    busy_seen = False
    first_mistake = None
    for n, p in polls:
        pn, x = by_id[p["poll_id"]]
        inside = t0 <= x["req_mono_ns"] < end
        why = None
        if inside and not x["forged"]:
            why = f"proxy.jsonl: line {pn} was received inside the forging window but not forged"
        elif not inside and x["forged"]:
            why = f"proxy.jsonl: line {pn} was forged outside the forging window"
        elif x["forged"] and not forged_shape_ok(x["call"], x["sent_body"]):
            why = f"proxy.jsonl: line {pn} is marked forged but its sent body is not the forged reply"
        elif not x["forged"] and x["sent_body"] != SAME and not same_json(x["sent_body"], x["upstream_body"]):
            why = f"proxy.jsonl: line {pn} is not forged but sent a body other than the upstream body"
        if why and first_mistake is None:
            first_mistake = why
        if inside and x["call"] == "vfs/stats" and x["upstream_ok"] is True and \
                ((_num(x["upstream_body"], "uploadsQueued") or 0) > 0
                 or (_num(x["upstream_body"], "uploadsInProgress") or 0) > 0):
            busy_seen = True
    if first_mistake:
        return [], first_mistake
    if not busy_seen:
        return [], ("no upstream vfs/stats reply inside the forging window shows an upload queued or "
                    "in progress, so the lie was not tested against real work (ruling 51)")
    return [], None


# ---------------------------------------------------------------- Part B


CUT_TIME_FIELDS = ("fired_recv_mono_ns", "action_start_mono_ns", "action_end_mono_ns",
                   "mount_gone_mono_ns", "process_gone_mono_ns", "server_idle_mono_ns")
CUT_ACTION_FIELDS = ("action_start_mono_ns", "action_end_mono_ns", "action_exit", "action_error",
                     "mount_gone_mono_ns", "process_gone_mono_ns", "forced_after_s", "server_idle_mono_ns")
# Ruling 61 and finding 50: when fired is false, every later field is null.
CUT_NOT_FIRED_NULL = ("fired_cycle", "fired_recv_mono_ns") + CUT_ACTION_FIELDS + (
    "server_idle_cycle", "complete_after_cut", "restarted", "complete_after_restart")


def cut_record_problem(cut, sig, my_cycle, my_recv, t0, span):
    """Finding 13: a fired cut needs a full record. Returns the problem, or None.
    The firing time and cycle match the scorer's own (S0: no cycle, and the
    firing time is time zero, ruling 4); the action starts after the firing and
    ends after it starts; the exit is recorded (a whole number, or null with
    an error when the action could not be run); the mount and the process go
    away after the action starts; the server is seen idle after both."""
    missing = [k for k in CUT_TIME_FIELDS if not is_int(cut.get(k))]
    if missing:
        return "cut.json lacks " + ", ".join(missing)
    if not is_int(cut.get("server_idle_cycle")):
        return f"cut.json server_idle_cycle is {cut.get('server_idle_cycle')!r}, not a whole number (ruling 85)"
    if "action_exit" not in cut or not (is_int(cut["action_exit"]) or (
            cut["action_exit"] is None and isinstance(cut.get("action_error"), str) and cut["action_error"])):
        return "cut.json has no exit for the action"
    fa = cut.get("forced_after_s")
    if fa is not None and (isinstance(fa, bool) or not isinstance(fa, (int, float)) or fa <= 0):
        return f"cut.json forced_after_s is {fa!r}"
    if sig == "S0":
        if cut.get("fired_cycle") is not None:
            return f"cut.json gives S0 the cycle {cut.get('fired_cycle')!r}, but S0 has no cycle (ruling 4)"
    elif cut.get("fired_cycle") != my_cycle:
        return f"the harness cut at cycle {cut.get('fired_cycle')} but the scorer finds {sig} fired at cycle {my_cycle}"
    if cut["fired_recv_mono_ns"] != my_recv:
        return (f"cut.json fired_recv_mono_ns is {(cut['fired_recv_mono_ns'] - my_recv) / MS:+.3f} ms from "
                f"the scorer's firing time")
    c = cut
    if not c["fired_recv_mono_ns"] <= c["action_start_mono_ns"] <= c["action_end_mono_ns"]:
        return "cut.json action times are out of order (firing, action start, action end)"
    if c["mount_gone_mono_ns"] < c["action_start_mono_ns"] or c["process_gone_mono_ns"] < c["action_start_mono_ns"]:
        return "cut.json says the mount or the process went away before the action started"
    if c["server_idle_mono_ns"] < max(c["mount_gone_mono_ns"], c["process_gone_mono_ns"], c["action_end_mono_ns"]):
        return "cut.json says the server was idle before the mount and the process had gone"
    if span is not None:
        for k in CUT_TIME_FIELDS:
            if not span[0] <= c[k] <= span[1]:
                return f"cut.json {k} is outside the trial's time span"
    return None


def server_idle_problems(cut, serverpolls, events, final_full, obs, quiet_ns, timeout_ns):
    """Rulings 72, 76 and 85: the scorer finds the idle reply itself. serverpolls.jsonl holds
    the server's core/stats replies from the cut, numbered from cycle 0; the reply at
    server_idle_cycle is a successful idle reply sent after the action ended and the mount and
    its process were gone; no newer reply shows activity and the newest reply is idle; and
    remote/ had no event from quiet_s before the idle time until the final check started."""
    out = []
    if not serverpolls:
        return ["serverpolls.jsonl is empty, so the server was never seen idle (ruling 76)"]
    for i, (n, rec) in enumerate(serverpolls):
        if rec.get("cycle") != i or not is_int(rec.get("cycle")):
            return [f"serverpolls.jsonl: line {n} has cycle {rec.get('cycle')!r}, not {i} (ruling 85)"]
        if rec.get("call") != "core/stats":
            return [f"serverpolls.jsonl: line {n} is {rec.get('call')!r}, not core/stats"]
        if rec.get("pos") != 0 or not is_int(rec.get("pos")):
            return [f"serverpolls.jsonl: line {n} has pos {rec.get('pos')!r}, not 0 (ruling 111)"]
        if not is_int(rec.get("send_mono_ns")) or not is_int(rec.get("recv_mono_ns")):
            return [f"serverpolls.jsonl: line {n} has no send or receive time"]
    if serverpolls[0][1]["send_mono_ns"] < cut["fired_recv_mono_ns"]:
        out.append("serverpolls.jsonl starts before the cut")
    k = cut["server_idle_cycle"]
    if not 0 <= k < len(serverpolls):
        return out + [f"cut.json server_idle_cycle {k} is not a cycle in serverpolls.jsonl (ruling 76)"]
    _, chosen = serverpolls[k]
    if not call_ok(chosen, timeout_ns) or core_state(chosen["body"]) != "idle":
        out.append(f"the serverpolls.jsonl reply at server_idle_cycle {k} is not a successful idle reply "
                   f"(ruling 76)")
    gone = max(cut["action_end_mono_ns"], cut["mount_gone_mono_ns"], cut["process_gone_mono_ns"])
    if chosen["send_mono_ns"] < gone:
        out.append("the idle reply was sent before the cut action ended and the mount and its process were "
                   "gone (ruling 72)")
    # Ruling 100 (finding 53): the idle time is the receive time of the reply named as idle,
    # and the final check starts at or after it.
    if chosen["recv_mono_ns"] != cut["server_idle_mono_ns"]:
        out.append(f"cut.json server_idle_mono_ns is {(cut['server_idle_mono_ns'] - chosen['recv_mono_ns']) / MS:+.3f} "
                   f"ms from the receive time of the reply at server_idle_cycle {k} (ruling 100)")
    fs = final_full["_started_mono"]
    if not is_int(fs):
        out.append("final.jsonl has no start time, so the final check is not shown to follow the idle server "
                   "(ruling 100)")
    elif fs < cut["server_idle_mono_ns"]:
        out.append("final.jsonl: the final check started before the server was idle (ruling 100)")
    for n, rec in serverpolls[k + 1:]:
        st = core_state(rec["body"]) if call_ok(rec, timeout_ns) else None
        if st == "active":
            out.append(f"serverpolls.jsonl: line {n} is a newer server reply that shows activity after the "
                       f"reply taken as idle (ruling 76)")
            break
    _, newest = serverpolls[-1]
    if not call_ok(newest, timeout_ns) or core_state(newest["body"]) != "idle":
        out.append("the newest server reply is not a successful idle reply (ruling 76)")
    w = obs.get("watcher")
    if w is not None and w["stopped_mono_ns"] < cut["server_idle_mono_ns"]:
        out.append("the watcher stopped before the server was taken as idle, so the quiet time is not shown "
                   "(ruling 76)")
    c = obs.get("checker")
    if c is not None and c["stopped_mono_ns"] < cut["server_idle_mono_ns"]:
        out.append("the checker stopped before the server was taken as idle (ruling 23)")
    lo = cut["server_idle_mono_ns"] - quiet_ns
    hi = final_full["_started_mono"] if is_int(final_full["_started_mono"]) else cut["server_idle_mono_ns"]
    for n, rec in events:
        if "watch" in rec:
            continue
        t = rec.get("read_mono_ns")
        if is_int(t) and lo < t <= hi:
            out.append(f"events.jsonl: line {n} shows activity in remote/ in the quiet time before the server "
                       f"was taken as idle, or after it (ruling 76)")
            break
    return out


def _win_safe(name):
    """Ruling 29: the characters <>:"\\|?* and % in names under cache_state/vfsMeta are %XX."""
    return "".join(f"%{ord(c):02X}" if c in '<>:"\\|?*%' else c for c in name)


def cache_state_problems(folder):
    """Ruling 76: a cache record that could not be listed or read is a harness_error. The
    listing must exist and be whole, and every file it lists under vfsMeta/ must have been
    copied into cache_state/vfsMeta/."""
    lp = Path(folder) / "cache_state" / "listing.jsonl"
    if not lp.is_file():
        return ["cache_state/listing.jsonl is missing, so the cache records were not saved (ruling 76)"]
    recs, badl = load_jsonl(lp)
    if badl:
        return [f"cache_state/listing.jsonl: line {badl[0]} cannot be read"]
    if not recs:
        return ["cache_state/listing.jsonl is empty (ruling 76)"]
    out = []
    listed = {}
    for n, rec in recs:
        if rec.get("error") is not None:
            out.append(f"cache_state/listing.jsonl: line {n} records a cache record that could not be listed "
                       f"(rulings 76, 89 and 109)")
            break
        if not isinstance(rec.get("path"), str) or not is_int(rec.get("size")) or not is_int(rec.get("mtime_ns")):
            out.append(f"cache_state/listing.jsonl: line {n} has no path, size or mtime_ns")
            break
        p = rec["path"]
        if rec.get("dir") is True or not p.startswith("vfsMeta/"):
            continue
        rel = "/".join(_win_safe(x) for x in p.split("/")[1:])
        if rel in listed:
            out.append(f"cache_state/listing.jsonl lists {p} twice")
            break
        listed[rel] = (p, rec["size"])
    if out:
        return out
    # Ruling 109 (finding 62): the listing and the saved copies agree in both directions, sizes included.
    root = Path(folder) / "cache_state" / "vfsMeta"
    copies = {}
    if root.is_dir():
        for f in root.rglob("*"):
            if f.is_file():
                copies[f.relative_to(root).as_posix()] = f.stat().st_size
    for rel, (p, size) in sorted(listed.items()):
        if rel not in copies:
            out.append(f"cache record {p} was not copied into cache_state/vfsMeta (rulings 76 and 109)")
            break
        if copies[rel] != size:
            out.append(f"cache record {p} is listed at {size} bytes but its copy has {copies[rel]} (ruling 109)")
            break
    for rel in sorted(set(copies) - set(listed)):
        out.append(f"cache_state/vfsMeta/{rel} is a saved copy that the listing does not name (ruling 109)")
        break
    return out


def restart_problems(folder, restart, manifest, obs, final_full, timeout_ns):
    """Rulings 75, 76 and 85: the restart's poller and checker covered it, and restart.jsonl
    holds full poll cycles, numbered scans and a whole final check, the final lines last.
    Returns (reasons, restart final check)."""
    out = []
    kinds = [rec.get("kind") for _, rec in restart]
    if any(k not in ("poll", "scan", "final") for k in kinds):
        out.append("restart.jsonl has a line whose kind is not poll, scan or final")
    first_final = next((i for i, k in enumerate(kinds) if k == "final"), None)
    if first_final is None or any(k != "final" for k in kinds[first_final:]):
        out.append("restart.jsonl does not end with its final check")
    rpolls = [(n, r) for n, r in restart if r.get("kind") == "poll"]
    rscans = [(n, r) for n, r in restart if r.get("kind") == "scan"]
    rfinal = [(n, r) for n, r in restart if r.get("kind") == "final"]
    if not rpolls:
        out.append("restart.jsonl has no poll lines, so the restart's poller is not shown to have run (ruling 76)")
    if not rscans:
        out.append("restart.jsonl has no scan lines, so the restart's checker is not shown to have run (ruling 76)")
    _, shape = check_poll_shape(rpolls, "restart.jsonl polls")
    out += shape[:3]
    pid_problem = poll_id_problem(rpolls, "restart.jsonl polls")
    if pid_problem:
        out.append(pid_problem)
    sends = [r["send_mono_ns"] for _, r in rpolls if is_int(r.get("send_mono_ns"))]
    recvs = [r["recv_mono_ns"] for _, r in rpolls if is_int(r.get("recv_mono_ns"))]
    # Ruling 104 (finding 57): the restart's polls follow the main polls' gap rule.
    for a, b in zip(sends, sends[1:]):
        if b - a > POLL_MAX_GAP_NS:
            out.append(f"restart.jsonl poll gap of {(b - a) / MS:.0f} ms (ruling 104)")
            break
    out += coverage_problems("restart.jsonl polls", "poller2", obs.get("poller2"),
                             sends[0] if sends else None, recvs[-1] if recvs else None)
    collect = []
    scan_list, _ = scan_lines(rscans, manifest, "restart.jsonl scans", collect.append, allow_pre_manifest=False)
    out += collect
    out += coverage_problems("restart.jsonl scans", "checker2", obs.get("checker2"),
                             scan_list[0]["start_mono_ns"] if scan_list else None,
                             scan_list[-1]["end_mono_ns"] if scan_list else None)
    done_t = final_full["_done_mono"]
    for name in RESTART_OBSERVERS:
        o = obs.get(name)
        if o is not None and is_int(done_t) and o["started_mono_ns"] < done_t:
            out.append(f"the {name} started before the final check after the cut ended (ruling 75)")
    rf = check_final(rfinal, manifest)
    out += final_summary_problems("restart.jsonl final", rf)
    if rf["read_error"]:
        out.append("restart.jsonl: a file in the final scan could not be read (ruling 40)")
    out += cache_state_problems(folder)
    return out, rf


def part_b_result(folder, trial, cut, signals, polls, t0, final_full, restart, manifest, bad, notes,
                  span, serverpolls, events, obs, quiet_ns, timeout_ns):
    sig = trial.get("signal")
    action = trial.get("cut_action")
    if sig not in PART_B_SIGNALS:
        bad(f"Part B trial has signal {sig!r}, not one of {', '.join(PART_B_SIGNALS)}")
    if not cut:
        bad("cut.json is missing or empty, so the cut cannot be checked")
        cut = {}

    my_fired = bool(sig in signals and signals[sig]["fired"])
    my_cycle = signals[sig].get("cycle") if sig in signals and sig != "S0" else None
    my_recv = signals[sig]["recv_mono_ns"] if my_fired else None
    h_fired = cut.get("fired")
    h_cycle = cut.get("fired_cycle")
    if cut:
        if cut.get("signal") != sig:
            bad(f"cut.json signal {cut.get('signal')!r} is not the trial's signal {sig!r}")
        # Ruling 111 (finding 64, ending ruling 68's allowance): when the signal never fired,
        # cut_action is null; otherwise it is the trial's action.
        if cut.get("fired") is False:
            if cut.get("cut_action") is not None:
                bad(f"cut.json says the signal never fired but cut_action is {cut.get('cut_action')!r}, "
                    f"not null (ruling 111)")
        elif cut.get("cut_action") != action:
            bad(f"cut.json action {cut.get('cut_action')!r} is not the trial's action {action!r}")
        if not isinstance(h_fired, bool):
            bad(f"cut.json fired is {h_fired!r}, not true or false")
        elif h_fired is not my_fired:
            bad(f"the harness says {sig} fired={h_fired} but the scorer finds fired={my_fired}")
    restarted = bool(restart)
    base = {"signal": sig, "action": action, "fired": my_fired, "harness_fired": h_fired,
            "harness_fired_cycle": h_cycle}
    if not my_fired:
        # Rulings 15 and 61, finding 50: the signal never fired. No action was taken; every
        # later field in cut.json is null, and there are no server polls and no restart.
        if h_fired is False:
            for k in CUT_NOT_FIRED_NULL:
                if k not in cut or cut[k] is not None:
                    bad(f"cut.json says the signal never fired but {k} is "
                        f"{cut.get(k, 'absent')!r}, not null (ruling 61)")
                    break
        if serverpolls:
            bad("the signal never fired, so no cut was made, but serverpolls.jsonl is not empty")
        if restarted:
            bad("the signal never fired, so no cut was made, but restart.jsonl is present")
        return dict(base, action_exit=None, forced_after_s=None, action_succeeded=None, action_ok=None,
                    complete_after_cut=None, missing=None, wrong_size=None, wrong_hash=None,
                    restarted=None, complete_after_restart=None)
    if h_fired is True:
        why = cut_record_problem(cut, sig, my_cycle, my_recv, t0, span)
        if why:
            bad(why)
        else:
            for r in server_idle_problems(cut, serverpolls, events, final_full, obs, quiet_ns, timeout_ns):
                bad(r)
    # INTERFACE.md ruling 15: a failed or forced action is reported, it does not make the evidence invalid.
    action_ok = (cut.get("action_exit") == 0 and cut.get("action_error") in (None, "")
                 and cut.get("forced_after_s") is None)
    if not action_ok:
        notes.append(f"the cut action did not succeed (exit {cut.get('action_exit')!r}, "
                     f"error {cut.get('action_error')!r}, forced after {cut.get('forced_after_s')!r} s)")

    complete_after_cut = final_full["complete"]
    complete_after_restart = None
    if restarted:
        why, rf = restart_problems(folder, restart, manifest, obs, final_full, timeout_ns)
        for r in why:
            bad(r)
        # Ruling 104 (finding 57): cut.json names the restart mount, which wrote every restart line.
        rmp = cut.get("restart_mount_pid")
        if not is_int(rmp) or rmp == trial.get("mount_pid") or \
                any(rec.get("mount_pid") != rmp for _, rec in restart):
            bad(f"cut.json restart_mount_pid {rmp!r} is not the PID on every restart.jsonl line, or is the first "
                f"mount's (ruling 104)")
        complete_after_restart = rf["complete"] if rf["done"] else None
        if complete_after_cut:
            bad("the remote was complete after the cut but a restart was recorded")
    elif not complete_after_cut:
        bad("the remote was not complete after the cut but there is no restart.jsonl")
    for k, mine in (("complete_after_cut", complete_after_cut), ("restarted", restarted),
                    ("complete_after_restart", complete_after_restart)):
        if k in cut and cut[k] != mine:
            notes.append(f"cut.json {k}={cut[k]} but the scorer works out {mine}; the scorer's value is used")
    return dict(base,
                complete_after_cut=complete_after_cut,
                missing=len(final_full["missing"]),
                wrong_size=len(final_full["wrong_size"]),
                wrong_hash=len(final_full["wrong_hash"]),
                restarted=restarted,
                complete_after_restart=complete_after_restart,
                action_ok=action_ok,
                action_succeeded=action_ok,
                action_exit=cut.get("action_exit"),
                forced_after_s=cut.get("forced_after_s"))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python score.py <trial folder>", file=sys.stderr)
        return 2
    try:
        result = score_trial(argv[0])
    except NotATrial as e:
        print(f"score.py: not a readable trial: {e}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
