#!/usr/bin/env python3
"""Score every trial under an evidence folder and build the result tables.

Usage:
    python analyse.py <evidence folder> --out <folder>

The evidence folder may hold one run folder or many (any folder under it
that holds a design.jsonl is a run; its trials are in <run>/trials/). All
runs must be of one stage (ruling 47); mixed stages, or two run folders
with the same run ID, are refused (exit 2).

Exit codes: 0 done; 2 bad input (not a folder, no design.jsonl, mixed
stages, a run ID twice); 3 done, and the stop rule is met: controls failed
in two or more blocks of this stage (ruling 48), so the next stage must
not start.

A run that fails any run-level check (ruling 77) contributes no trial to any
count. A trial folder that is not in the design or the rerun list is never
scored into a table (ruling 47). A partial run (it ended with STOPPED; its
folder may be named <run>-partial) is never in a result table, a
denominator, the blocks or the void rule; it is listed in partial.csv
(ruling 82). Sandboxes are compared per full combination and signal before
any wider group is built, and Part B is shown per sandbox (ruling 83).

Writes into --out:
    trials.csv       one row per trial and signal
    accounting.csv   every planned trial from every design.jsonl, how it
                     ended, plus trial folders that were not planned
    controls.csv     every control trial and every stopped-backend S0 check
    runs.csv         run-level checks (ruling 77, DONE count, run SHA256SUMS)
    partial.csv      every trial of a partial run, kept out of every count
    table-<id>.csv   one CSV per table
    tables.md        every table in Markdown
    summary.json     every number that appears in tables.md

Rules: plan.md draft 0.2 "Size and schedule", "Controls", "Matching and
accounting". The two write-back settings are never added together. The
exact one-sided 95% upper limit 1 - 0.05^(1/n) is given only for one
combination of all four factors (no pooled rate across workloads or
settings). Blocks whose control failed are left out of every count.
Standard library only. Never changes evidence.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import score as scorer  # noqa: E402

EXIT_STOP_RULE = 3
# Plan "When results are void": these count against a write-back setting. Writer errors
# and writer timeouts are counted on their own line and never void a setting.
FAULT_STATES = ("invalid", "interrupted", "missing", "harness_error", "setup_failure", "unreadable",
                "unfinished", "run_failed")
WRITER_STATES = ("writer_error", "writer_timeout")


class AnalyseError(Exception):
    """The evidence folder cannot be analysed as one stage."""

SIGNALS = scorer.SIGNALS
OUTCOMES = ("early", "too_close", "not_early", "never_fired")
LEVELS = {
    "write_back_s": [0, 5],
    "backend": ["healthy", "stopped", "slow"],
    "workload": ["large", "small", "rename", "replace"],
    "cache_mode": ["writes", "full"],
    "signal": list(scorer.PART_B_SIGNALS),
    "cut_action": ["kill", "term", "unmount"],
}
PLANNED_KEYS = ("run", "block", "order", "kind", "control", "workload", "cache_mode",
                "write_back_s", "backend", "signal", "cut_action", "seed", "observe", "settings")
FACTORS = ("kind", "control", "workload", "cache_mode", "write_back_s", "backend", "signal",
           "cut_action", "observe")


def level_key(field, v):
    lv = LEVELS.get(field)
    if lv and v in lv:
        return (0, lv.index(v), "")
    if scorer.is_int(v):
        return (1, v, "")
    return (2, 0, str(v))


def upper_limit(n):
    return 1 - 0.05 ** (1 / n)


def rel_ms(ns, t0):
    if ns is None or t0 is None:
        return ""
    return f"{(ns - t0) / 1e6:.3f}"


def read_jsonl(path):
    recs, _ = scorer.load_jsonl(path)
    return [r for _, r in recs]


def read_jsonl_strict(path, problems, required=True):
    """Rulings 77 and 102 (a): the run's lists are read strictly. A missing required file, a
    line that is not one JSON object, a blank line, or a file that does not end with a newline
    is a problem; nothing is skipped quietly."""
    path = Path(path)
    if not path.is_file():
        if required:
            problems.append(f"{path.name} is missing")
        return []
    try:
        data = path.read_bytes()
    except OSError as e:
        problems.append(f"{path.name} cannot be read: {e}")
        return []
    if data and not data.endswith(b"\n"):
        problems.append(f"{path.name} does not end with a newline (ruling 102 a)")
    out = []
    for n, raw in enumerate(data.split(b"\n")[:-1] if data.endswith(b"\n") else data.split(b"\n"), 1):
        if not raw.strip():
            problems.append(f"{path.name}: line {n} is blank (ruling 102 a)")
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            obj = None
        if not isinstance(obj, dict):
            problems.append(f"{path.name}: line {n} is not one JSON object (rulings 77 and 102 a)")
            continue
        out.append(obj)
    return out


# Ruling 102 (b): every planned key, the ones that may be null included.
PLANNED_RECORD_KEYS = ("trial_id", "run", "block", "order", "kind", "control", "workload", "cache_mode",
                       "write_back_s", "backend", "signal", "cut_action", "seed", "observe")
# Ruling 102 (c): the end states the contract names.
CONTRACT_END_STATES = ("complete", "writer_error", "writer_timeout", "setup_failure", "harness_error",
                       "interrupted")
# Ruling 101: analyse.py's own copy of the contract's fixed settings.
FIXED_SETTINGS = {
    "poll_interval_ms": 100, "poll_timeout_ms": 500, "hold_s": 10, "max_gap_ms": 500, "tail_s": 20,
    "deadline_s": 300, "outage_s": 30, "writer_timeout_s": 180, "quiet_s": 10, "restart_deadline_s": 120,
    "scan_interval_ms": 100, "log_level": "DEBUG", "slow_link": {"delay_ms": 50, "rate_mbit": 200},
}


def settings_value_ok(name, v, default):
    """Ruling 101: the default's type, and numbers above zero."""
    if isinstance(default, dict):
        return isinstance(v, dict) and set(v) == set(default) and \
            all(settings_value_ok(f"{name}.{k}", v[k], default[k]) for k in default)
    if isinstance(default, str):
        return isinstance(v, str) and (name != "log_level" or v in ("DEBUG", "INFO"))
    return scorer.is_int(v) and v > 0


def settings_problem(tj, design_settings):
    """Rulings 101 and 102 (d): settings_from_design equals the design's overrides, and
    settings equals the fixed settings with those overrides applied, typed and above zero."""
    if not isinstance(design_settings, dict):
        return "the design's settings is not an object"
    if "settings_from_design" not in tj or not scorer.same_json(tj["settings_from_design"], design_settings):
        return "trial.json settings_from_design is not the design's settings (ruling 102 d)"
    if any(k not in FIXED_SETTINGS for k in design_settings):
        return "the design overrides a setting that is not a fixed setting (ruling 101)"
    want = dict(FIXED_SETTINGS, **design_settings)
    have = tj.get("settings")
    if not isinstance(have, dict) or set(have) != set(want):
        return "trial.json settings does not hold exactly the fixed settings (ruling 101)"
    for k, v in want.items():
        if not settings_value_ok(k, have[k], FIXED_SETTINGS[k]) or not scorer.same_json(have[k], v):
            return f"trial.json settings {k} is {have[k]!r}, not {v!r} (ruling 101)"
    return None


# ---------------------------------------------------------------- loading


def run_info(run_dir: Path):
    """(run ID, stage, run.json or None). The run ID is run.json's "run"; a run folder may
    be named <run>-partial when the run ended with STOPPED (ruling 46)."""
    try:
        rj = json.loads((run_dir / "run.json").read_text("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        rj = None
    if not isinstance(rj, dict):
        rj = None
    run_id = rj.get("run") if rj and isinstance(rj.get("run"), str) and rj.get("run") else run_dir.name
    stage = rj.get("stage") if rj and rj.get("stage") else run_id[:1]
    return run_id, stage, rj


def run_stage(run_dir: Path):
    _, stage, rj = run_info(run_dir)
    return stage, rj


DONE_FIELDS = ("trial_id", "end_state", "bundle_sha256", "by")


def check_run(run_dir: Path):
    """Ruling 77: the completion check, the same as run_all.py's and collect.py's. The run's
    lists are read strictly; every planned and rerun trial ID has exactly one done line and one
    folder with a readable, finished trial.json whose ID, planned factors, bundle hash and end
    state agree with the done line and the design; every interrupted trial has exactly one
    rerun and every rerun names an interrupted trial. Trials not yet run are allowed only in a
    run that ended with STOPPED (a partial run, ruling 82)."""
    problems = []
    run_id, stage, rj = run_info(run_dir)
    stopped = (run_dir / "STOPPED").exists()
    design = read_jsonl_strict(run_dir / "design.jsonl", problems)
    done = read_jsonl_strict(run_dir / "done.jsonl", problems)
    dreruns = read_jsonl_strict(run_dir / "design-reruns.jsonl", problems, required=False)
    reruns = read_jsonl_strict(run_dir / "reruns.jsonl", problems, required=bool(dreruns))
    trials_dir = run_dir / "trials"
    folders = sorted(p for p in trials_dir.iterdir() if p.is_dir()) if trials_dir.is_dir() else []
    if rj is None:
        problems.append("run.json is missing or cannot be read")
    else:
        for k in ("run", "bundle_sha256", "design_sha256"):
            if not isinstance(rj.get(k), str) or not rj.get(k):
                problems.append(f"run.json has no {k} (ruling 54)")
        if rj.get("stage") not in (None, run_id[:1]):
            problems.append(f"run.json stage {rj.get('stage')!r} does not match the run ID {run_id}")
    ok_names = (run_id,) + ((run_id + "-partial",) if stopped else ())
    if run_dir.name not in ok_names:
        problems.append(f"run.json names run {run_id!r}, not the folder's {run_dir.name}")
    if stopped and (run_dir / "DONE").exists():
        problems.append("DONE and STOPPED both exist (ruling 55)")
    bundle = rj.get("bundle_sha256") if rj else None

    # the plan: design.jsonl and design-reruns.jsonl
    planned = {}
    for what, rows in (("design.jsonl", design), ("design-reruns.jsonl", dreruns)):
        ids = [r.get("trial_id") for r in rows]
        dup = sorted({str(i) for i in ids if ids.count(i) > 1})
        if dup:
            problems.append(f"{what} lists a trial ID more than once: {', '.join(dup[:3])} (ruling 47)")
        for r in rows:
            tid = r.get("trial_id")
            if not isinstance(tid, str):
                problems.append(f"{what} has a line with no trial_id")
                continue
            miss = [k for k in PLANNED_RECORD_KEYS + ("settings",) if k not in r]
            if miss:
                problems.append(f"{what}: {tid} lacks the planned keys {miss} (ruling 102 b)")
            if r.get("run") != run_id:
                problems.append(f"design row {tid} names run {r.get('run')!r}, not {run_id}")
            if tid in planned and what == "design-reruns.jsonl":
                problems.append(f"design.jsonl and design-reruns.jsonl both list {tid}")
            planned.setdefault(tid, r)
    rerun_ids = {r.get("trial_id") for r in dreruns}

    # done.jsonl (rulings 53 and 85)
    done_by = {}
    for d in done:
        miss = [k for k in DONE_FIELDS if not isinstance(d.get(k), str) or not d.get(k)]
        if miss:
            problems.append(f"done.jsonl line for {d.get('trial_id')!r} lacks {', '.join(miss)} (ruling 85)")
            continue
        if d["by"] != "run_all.py":
            problems.append(f"done.jsonl line for {d['trial_id']} is by {d['by']!r}, not run_all.py (ruling 53)")
        if d["end_state"] not in CONTRACT_END_STATES:
            problems.append(f"done.jsonl line for {d['trial_id']} has end state {d['end_state']!r}, which the "
                            f"contract does not name (ruling 102 c)")
        if "rerun_of" not in d:
            problems.append(f"done.jsonl line for {d['trial_id']} has no rerun_of (ruling 102 f)")
        if bundle and d["bundle_sha256"] != bundle:
            problems.append(f"done.jsonl line for {d['trial_id']} has a bundle hash that is not run.json's")
        if d["trial_id"] in done_by:
            problems.append(f"done.jsonl lists {d['trial_id']} more than once")
        done_by[d["trial_id"]] = d
    names = {f.name: f for f in folders}
    for n in sorted(set(names) - set(planned)):
        problems.append(f"trial folder {n} is not in the design or the rerun list (ruling 47)")
        break
    for tid in sorted(set(done_by) - set(planned)):
        problems.append(f"done.jsonl lists {tid}, which is not in the design or the rerun list")
        break
    for tid in sorted(set(done_by) - set(names)):
        problems.append(f"done.jsonl lists {tid} but there is no trial folder for it")
        break
    for n in sorted(set(names) - set(done_by)):
        problems.append(f"trial folder {n} has no line in done.jsonl")
        break
    not_run = sorted(t for t in planned if t not in done_by and t not in names)
    if not_run and not stopped:
        problems.append(f"planned trial {not_run[0]} has no done line and no folder"
                        + (f" (and {len(not_run) - 1} more)" if len(not_run) > 1 else "")
                        + "; only a run that ended with STOPPED may have trials not yet run (ruling 77)")

    # each trial folder's trial.json agrees with its done line and its planned line
    trial_json = {}
    for n, f in names.items():
        try:
            tj = json.loads((f / "trial.json").read_text("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            tj = None
        if not isinstance(tj, dict):
            problems.append(f"trial {n} has no readable trial.json (ruling 77)")
            continue
        trial_json[n] = tj
        if tj.get("state") != "finished":
            problems.append(f"trial {n} trial.json state is {tj.get('state')!r}, not finished")
        if tj.get("trial_id") != n:
            problems.append(f"trial folder {n} holds trial.json for {tj.get('trial_id')!r}")
        if tj.get("end_state") not in CONTRACT_END_STATES:
            problems.append(f"trial {n}: trial.json end state {tj.get('end_state')!r} is not one the contract "
                            f"names (ruling 102 c)")
        row = planned.get(n)
        if row is not None:
            diff = [k for k in PLANNED_KEYS if k != "settings" and (k not in tj or not scorer.same_json(
                row.get(k), tj.get(k)))]
            if diff:
                problems.append(f"trial {n}: planned factors in trial.json differ from the design: {', '.join(diff)} "
                                f"(rulings 77 and 102 b)")
            why = settings_problem(tj, row.get("settings"))
            if why:
                problems.append(f"trial {n}: {why}")
        # Ruling 102 (f): rerun_of is the reruns.jsonl link for a rerun and null for any other trial.
        want_of = next((x.get("rerun_of") for x in reruns if x.get("trial_id") == n), None)
        if "rerun_of" not in tj or tj["rerun_of"] != want_of:
            problems.append(f"trial {n}: trial.json rerun_of is {tj.get('rerun_of', 'absent')!r}, not {want_of!r} "
                            f"(ruling 102 f)")
        d = done_by.get(n)
        if d is not None:
            if tj.get("end_state") != d["end_state"]:
                problems.append(f"trial {n}: the done line's end state {d['end_state']!r} is not trial.json's "
                                f"{tj.get('end_state')!r}")
            if tj.get("bundle_sha256") != d["bundle_sha256"]:
                problems.append(f"trial {n}: trial.json bundle_sha256 is not the done line's")
            if d.get("rerun_of") != want_of:
                problems.append(f"trial {n}: the done line's rerun_of is {d.get('rerun_of')!r}, not {want_of!r} "
                                f"(ruling 102 f)")

    # reruns: every interrupted trial has exactly one rerun and every rerun names an interrupted trial
    rr_by = {}
    for r in reruns:
        if not all(k in r for k in ("trial_id", "rerun_of", "planned")):
            problems.append("reruns.jsonl has a line without trial_id, rerun_of and planned (ruling 54)")
            continue
        if r["trial_id"] in rr_by:
            problems.append(f"reruns.jsonl lists {r['trial_id']} more than once")
        rr_by[r["trial_id"]] = r
    for tid in sorted(rerun_ids, key=str):
        r = rr_by.get(tid)
        if r is None:
            problems.append(f"rerun {tid} has no line in reruns.jsonl (ruling 54)")
            continue
        if not scorer.same_json(r["planned"], planned.get(tid)):
            problems.append(f"reruns.jsonl planned line for {tid} is not its design-reruns.jsonl line (ruling 54)")
        # Ruling 102 (e): a rerun names a different trial, and keeps its parent's planned record in
        # every key except trial_id.
        parent = planned.get(r["rerun_of"]) if isinstance(r["rerun_of"], str) else None
        if r["rerun_of"] == tid:
            problems.append(f"rerun {tid} names itself as the trial it replaces (ruling 102 e)")
        elif parent is None:
            problems.append(f"rerun {tid} names {r['rerun_of']!r}, which is not a planned or rerun trial "
                            f"(ruling 102 e)")
        else:
            mine = planned.get(tid) or {}
            diff = [k for k in PLANNED_RECORD_KEYS + ("settings",) if k != "trial_id"
                    and (k not in mine or k not in parent or not scorer.same_json(mine[k], parent[k]))]
            if diff:
                problems.append(f"rerun {tid} differs from the trial it replaces in {', '.join(diff)} (ruling 102 e)")
        orig = done_by.get(r["rerun_of"])
        if orig is None or orig["end_state"] != "interrupted" or orig.get("rerun_as") != tid:
            problems.append(f"rerun {tid} names {r['rerun_of']!r}, which is not an interrupted trial whose done "
                            f"line names it (ruling 77)")
        tj = trial_json.get(tid)
        if tj is not None and tj.get("rerun_of") != r["rerun_of"]:
            problems.append(f"rerun {tid}: trial.json rerun_of is not reruns.jsonl's")
    for tid in sorted(set(rr_by) - rerun_ids, key=str):
        problems.append(f"reruns.jsonl lists {tid}, which is not in design-reruns.jsonl")
    # Ruling 102 (e): no trial is rerun twice, and the links hold no loop.
    srcs = [x["rerun_of"] for x in rr_by.values()]
    for src in sorted({str(s) for s in srcs if srcs.count(s) > 1}):
        problems.append(f"{src} is rerun more than once (ruling 102 e)")
    for tid in sorted(rr_by, key=str):
        seen, cur = set(), tid
        while cur in rr_by and cur not in seen:
            seen.add(cur)
            cur = rr_by[cur]["rerun_of"]
        if cur in seen:
            problems.append(f"the rerun links from {tid} form a loop (ruling 102 e)")
            break
    for tid, d in sorted(done_by.items()):
        if d["end_state"] == "interrupted":
            ra = d.get("rerun_as")
            if not isinstance(ra, str) or ra not in rerun_ids:
                problems.append(f"interrupted trial {tid} names rerun {ra!r}, which is not in design-reruns.jsonl "
                                f"(ruling 77)")
            elif [x for x in rr_by.values() if x["rerun_of"] == tid] != [rr_by.get(ra)]:
                problems.append(f"interrupted trial {tid} does not have exactly one rerun (ruling 77)")
        elif d.get("rerun_as") is not None:
            problems.append(f"done.jsonl line for {tid} names a rerun but the trial was not interrupted")

    done_count = None
    if (run_dir / "DONE").is_file():
        try:
            done_count = int((run_dir / "DONE").read_text("utf-8").strip())
        except ValueError:
            problems.append("DONE does not hold a number")
        else:
            if done_count != len(folders):
                problems.append(f"DONE says {done_count} trial folders, found {len(folders)}")
    elif not stopped:
        problems.append("DONE is missing (run not finished)")
    sp = run_dir / "SHA256SUMS"
    if not sp.is_file():
        problems.append("run SHA256SUMS is missing")
    else:
        entries, probs = scorer.parse_sums(sp.read_text("utf-8"))
        problems += probs
        want = ["run.json", "hostinfo.jsonl", "design.jsonl", "done.jsonl"] + \
               [f"trials/{f.name}/SHA256SUMS" for f in folders]
        # Rulings 32, 46 and 55: every other file of the run folder is listed too.
        for p in sorted(run_dir.rglob("*")):
            rel = p.relative_to(run_dir).as_posix()
            # DONE is written after SHA256SUMS (INTERFACE.md evidence layout), so it is not listed.
            if p.is_file() and rel not in ("SHA256SUMS", "DONE") and not rel.startswith("trials/") \
                    and rel not in want:
                want.append(rel)
        for w in want:
            if w not in entries:
                problems.append(f"run SHA256SUMS does not list {w}")
        for rel, h in entries.items():
            p = run_dir / rel
            if not p.is_file():
                problems.append(f"run SHA256SUMS lists a missing file {rel}")
            elif scorer.sha256_file(p) != h:
                problems.append(f"{rel} fails the run SHA256SUMS")
    return {
        "run": run_id, "folder_name": run_dir.name, "stage": stage, "folder": str(run_dir),
        "partial": stopped, "design_rows": len(design), "trial_folders": len(folders),
        "done_lines": len(done), "DONE_count": done_count, "not_yet_run": len(not_run),
        "checks_ok": not problems, "problems": "; ".join(problems),
    }, design, done, folders, dreruns


def find_runs(evidence: Path):
    """Every run folder under the evidence folder. Refuses two run folders
    with the same run ID and runs of more than one stage (ruling 47)."""
    run_dirs = [dj.parent for dj in sorted(evidence.rglob("design.jsonl"))]
    by_name = defaultdict(list)
    for d in run_dirs:
        by_name[run_info(d)[0]].append(d)
    twice = {k: v for k, v in by_name.items() if len(v) > 1}
    if twice:
        k, v = sorted(twice.items())[0]
        raise AnalyseError(f"run {k} is in more than one folder ({', '.join(str(x) for x in v)}); "
                           f"give one copy of each run")
    stages = sorted({run_info(d)[1] for d in run_dirs}, key=str)
    if len(stages) > 1:
        raise AnalyseError(f"the evidence folder holds runs of more than one stage ({', '.join(map(str, stages))}); "
                           f"analyse.py takes one stage at a time (ruling 47)")
    return run_dirs, (stages[0] if stages else None)


def score_folder(f):
    """Finding 49: the scorer never stops the analysis. A trial it cannot read at all is
    'unreadable'; any other fault is already an invalid reason in its result."""
    try:
        res, tj = scorer.score_trial_full(f)
        return res, tj, None
    except scorer.NotATrial as e:
        return None, {}, str(e)
    except Exception as e:  # noqa: BLE001
        return None, {}, f"the scorer could not read this trial ({type(e).__name__}: {e})"


def load_all(evidence: Path):
    """Returns (runs, trials, planned, partial). A partial run (it ended with STOPPED) is never
    in a result table, a denominator or the void rule (ruling 82): its trials and planned rows
    go only into the partial list."""
    runs, trials, planned, partial = [], [], [], []
    run_dirs, _stage = find_runs(evidence)
    for run_dir in run_dirs:
        info, design, done, folders, dreruns = check_run(run_dir)
        runs.append(info)
        run = info["run"]
        if info["partial"]:
            by_folder = {f.name: f for f in folders}
            for row in design + dreruns:
                tid = row.get("trial_id")
                f = by_folder.pop(tid, None)
                res, _tj, err = score_folder(f) if f is not None else (None, {}, None)
                partial.append({"run": run, "trial_id": tid, "planned": True, "has_folder": f is not None,
                                "end_state": res["end_state"] if res else "", "valid": res["valid"] if res else "",
                                "reasons": "; ".join(res["invalid_reasons"]) if res else (err or "not yet run")})
            for tid, f in sorted(by_folder.items()):
                res, _tj, err = score_folder(f)
                partial.append({"run": run, "trial_id": tid, "planned": False, "has_folder": True,
                                "end_state": res["end_state"] if res else "", "valid": res["valid"] if res else "",
                                "reasons": "; ".join(res["invalid_reasons"]) if res else err})
            continue
        done_ids = {d.get("trial_id") for d in done}
        design_by_id = {}
        block_pos = {}  # finding 32: a block's place in its run's design, in the order it ran
        for row in design:
            row = dict(row)
            row.setdefault("run", run)
            design_by_id.setdefault(row.get("trial_id"), row)
            block_pos.setdefault(row.get("block"), len(block_pos) + 1)
            row["_run_ok"] = info["checks_ok"]
            planned.append(row)
        # Reruns of interrupted trials (run_all.py): their planned lines are in
        # design-reruns.jsonl and their trial.json names the trial they replace (rerun_of).
        rerun_rows = {}
        for row in dreruns:
            row = dict(row)
            row.setdefault("run", run)
            rerun_rows[row.get("trial_id")] = row
        for f in folders:
            t = {"run": run, "sandbox": f"tw-rclone-{run}", "folder": f,
                 "trial_id": f.name, "result": None, "trial": {}, "error": None,
                 "planned_row": design_by_id.get(f.name) or rerun_rows.get(f.name),
                 "is_rerun": f.name in rerun_rows, "rerun_of": None, "in_done": f.name in done_ids,
                 "run_ok": info["checks_ok"], "block_pos_map": block_pos}
            res, tj, err = score_folder(f)
            if res is not None:
                t["result"], t["trial"] = res, tj
                t["trial_id"] = res["trial_id"]
                t["planned_row"] = design_by_id.get(res["trial_id"]) or rerun_rows.get(res["trial_id"])
                t["is_rerun"] = res["trial_id"] in rerun_rows
                t["rerun_of"] = tj.get("rerun_of")
            else:
                t["error"] = err
            trials.append(t)
    return runs, trials, planned, partial


def factors_of(t):
    """Design factors: trial.json first, else the design row."""
    src = t["trial"] if t["trial"] else (t["planned_row"] or {})
    out = {k: src.get(k) for k in PLANNED_KEYS}
    out["run"] = t["run"]
    if out["block"] is None and t["planned_row"]:
        out["block"] = t["planned_row"].get("block")
    out["block_pos"] = t.get("block_pos_map", {}).get(out["block"])
    return out


def check_design_match(t):
    row, tj, res = t["planned_row"], t["trial"], t["result"]
    if not row or not tj or res is None:
        return
    diff = [k for k in PLANNED_KEYS if k not in ("run", "settings") and row.get(k) != tj.get(k)]
    # Ruling 13: trial.json "settings" holds every setting in force, so the design's
    # overrides must each be in force with the same value.
    want = row.get("settings") or {}
    have = tj.get("settings") if isinstance(tj.get("settings"), dict) else {}
    if not isinstance(want, dict) or any(have.get(k) != v for k, v in want.items()):
        diff.append("settings")
    if tj.get("run", row.get("run")) != row.get("run"):
        diff.append("run")
    if diff:
        res["invalid_reasons"].append(
            "planned factors in trial.json differ from design.jsonl: " + ", ".join(diff))
        res["valid"] = False


# ---------------------------------------------------------------- blocks


def block_validity(trials, planned):
    """A block is invalid when a valid control trial failed, a planned
    control has no valid trial, or a valid stopped-backend trial failed its
    S0 check."""
    required = defaultdict(set)
    failed_runs = {row.get("run") for row in planned if not row.get("_run_ok", True)} | \
        {t["run"] for t in trials if not t.get("run_ok", True)}
    for row in planned:
        if row.get("kind") == "k":
            required[(row.get("run"), row.get("block"))].add(row.get("control"))
    seen_blocks = set(required)
    per = defaultdict(lambda: defaultdict(list))
    s0_fail = defaultdict(list)
    for t in trials:
        f = factors_of(t)
        key = (t["run"], f["block"])
        seen_blocks.add(key)
        res = t["result"]
        if res is None or t["planned_row"] is None:
            continue
        if f["kind"] == "k":
            per[key][f["control"]].append(res)
        chk = res.get("s0_stopped_check")
        if res["valid"] and chk and not chk["passed"]:
            s0_fail[key].append(res["trial_id"])
    out = {}
    for key in seen_blocks:
        if key[0] in failed_runs:
            # A run that failed a run-level check contributes nothing (ruling 47). Its blocks
            # are listed as invalid; they are not counted for the stop rule.
            out[key] = {"valid": False, "why": "the run failed its run-level checks",
                        "control_failed": False}
            continue
        why = []
        control_failed = False
        names = set(required.get(key, set())) | set(per[key])
        for name in sorted(n for n in names if n):
            results = per[key].get(name, [])
            valid = [r for r in results if r["valid"]]
            failed = [r for r in valid if not r["control"]["passed"]]
            if failed:
                control_failed = True
                why.append(f"control {name} failed in {failed[0]['trial_id']}: "
                           f"{failed[0]['control']['why']}")
            elif not valid:
                control_failed = True
                why.append(f"control {name} has no valid trial")
        if s0_fail[key]:
            control_failed = True
            why.append(f"S0 was not early in stopped-backend trial {s0_fail[key][0]}")
        out[key] = {"valid": not why, "why": "; ".join(why), "control_failed": control_failed}
    return out


def ended_as(t, blocks):
    res = t["result"]
    if t["planned_row"] is None:
        return "not_planned"  # ruling 47: never scored into a table
    if not t.get("run_ok", True):
        return "run_failed"  # ruling 47: the run failed a run-level check
    if t["error"]:
        return "unreadable"
    es = res["end_state"]
    if es != "complete" and es not in ("writer_error", "writer_timeout", "setup_failure"):
        return es if es else "unfinished"
    if not res["valid"]:
        return "invalid"
    if es != "complete":
        return es
    f = factors_of(t)
    if not blocks.get((t["run"], f["block"]), {"valid": True})["valid"]:
        return "in_invalid_block"
    return "scored"


# ---------------------------------------------------------------- tables


def combination_of(t):
    f = t["_f"]
    return (f["write_back_s"], f["backend"], f["workload"], f["cache_mode"])


def combination_disagreements(trials):
    """Ruling 83: sandboxes are compared at the level of one full combination and one signal
    before any wider group is built. Returns the set of (combination, signal) where some
    sandboxes saw the signal early and others never did."""
    seen = defaultdict(lambda: defaultdict(int))
    for t in trials:
        for sig in SIGNALS:
            seen[(combination_of(t), sig)][t["sandbox"]] += t["result"]["signals"][sig]["outcome"] == "early"
    return {k for k, sb in seen.items() if 0 < sum(1 for v in sb.values() if v) < len(sb)}


def outcome_rows(trials, group_fields, with_limit=False):
    # Ruling 83: a group that holds a combination whose sandboxes disagree on a signal prints no
    # combined count for that signal. Groups of one sandbox never add sandboxes together.
    disagree = set() if "sandbox" in group_fields else combination_disagreements(trials)
    groups = defaultdict(list)
    for t in trials:
        f = t["_f"]
        key = (f["write_back_s"],) + tuple(f[g] if g in f else t[g] for g in group_fields)
        groups[key].append(t)

    def sort_key(k):
        return [level_key("write_back_s", k[0])] + [level_key(g, v) for g, v in zip(group_fields, k[1:])]

    rows = []
    for key in sorted(groups, key=sort_key):
        ts = groups[key]
        for sig in SIGNALS:
            row = {"write_back_s": key[0]}
            for g, v in zip(group_fields, key[1:]):
                row[g] = v
            row["signal"] = sig
            row["n"] = len(ts)
            for o in OUTCOMES:
                row[o] = sum(1 for t in ts if t["result"]["signals"][sig]["outcome"] == o)
            row["went_back"] = sum(1 for t in ts if t["result"]["signals"][sig]["went_back"])
            sb = defaultdict(int)
            for t in ts:
                sb[t["sandbox"]] += t["result"]["signals"][sig]["outcome"] == "early"
            row["sandboxes"] = len(sb)
            row["sandboxes_with_early"] = sum(1 for v in sb.values() if v)
            # Plan "How results are shown": if sandboxes disagree, they are not added together.
            # Finding 28: where some sandboxes saw the signal early and others never did, the
            # row is marked and no combined count is given.
            row["sandboxes_disagree"] = (0 < row["sandboxes_with_early"] < row["sandboxes"]
                                         or any((combination_of(t), sig) in disagree for t in ts))
            if row["sandboxes_disagree"]:
                for o in OUTCOMES + ("went_back",):
                    row[o] = None
            if with_limit:
                if row["early"] == 0 and row["n"] > 0:
                    row["upper_limit_pct"] = round(100 * upper_limit(row["n"]), 1)
                else:
                    row["upper_limit_pct"] = None
            rows.append(row)
    return rows


def table(tid, title, note, columns, rows):
    return {"id": tid, "title": title, "note": note, "columns": columns, "rows": rows}


def col(key, header, fmt=None):
    return {"key": key, "header": header, "fmt": fmt}


def outcome_columns(group_cols, with_limit=False):
    cols = [col("write_back_s", "Write-back (s)")] + group_cols + [
        col("signal", "Signal"),
        col("early", "Early", "of_n"), col("too_close", "Too close", "of_n"),
        col("not_early", "Not early", "of_n"), col("never_fired", "Never fired", "of_n"),
        col("went_back", "Went back", "of_n")]
    cols += [col("sandboxes_with_early", "Sandboxes with early", "of_sandboxes"),
             col("sandboxes_disagree", "Sandboxes disagree")]
    if with_limit:
        cols += [col("upper_limit_pct", "95% upper limit on early", "limit")]
    return cols


def fmt_cell(row, c):
    v = row.get(c["key"])
    if c["fmt"] in ("of_n", "limit") and row.get("sandboxes_disagree"):
        return "not combined (sandboxes disagree)"
    if c["fmt"] == "of_n":
        return f"{v} of {row['n']}"
    if c["fmt"] == "of_fired":
        return f"{v} of {row['fired']}"
    if c["fmt"] == "of_restarted":
        return f"{v} of {row['restarted']}"
    if c["fmt"] == "of_sandboxes":
        return f"{v} of {row['sandboxes']}"
    if c["fmt"] == "limit":
        if v is None:
            return "none (early seen)" if row.get("early") else "none (n is 0)"
        return f"{v}% (exact one-sided 95%, 0 early of {row['n']})"
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    return str(v)


def render_md(summary):
    out = [f"# {summary['title']}", ""]
    ov = summary["overview"]
    st = summary["stop_rule"]
    out.append(f"Stage {st['stage']}. Blocks with a failed control: {st['blocks_with_failed_control']}"
               + (f" ({', '.join(st['failed_blocks'])})" if st["failed_blocks"] else "") + ". "
               + ("The stop rule (controls failed in two blocks) is met. The next stage must not start."
                  if st["met"] else "The stop rule (controls failed in two blocks) is not met."))
    out.append("")
    out.append(f"Runs that failed a run-level check, and so add no trial to any count: "
               f"{ov['runs_failed_checks']}.")
    out.append("")
    out.append("Partial runs (ended with STOPPED), listed in partial.csv and kept out of every table, "
               "denominator and the void rule (ruling 82): "
               + (", ".join(ov["partial_runs"]) if ov["partial_runs"] else "none") + ".")
    out.append("")
    out.append(f"Scored by analyse.py. Runs: {ov['runs']}. Trial folders: {ov['trial_folders']}. "
               f"Planned trials: {ov['planned_trials']}. Planned trials with no folder: "
               f"{ov['planned_missing']}. Trial folders not in any design.jsonl: {ov['unplanned_folders']}, "
               f"of which reruns of interrupted trials: {ov.get('rerun_folders', 0)}.")
    out.append("")
    out.append("Outcomes are counts of valid scored trials (x of n). The two write-back settings are "
               "never added together. Trials in invalid blocks and trials with "
               "reduced observation are left out of the Part A counts.")
    out.append("")
    for wb, info in summary["part_a"].items():
        out.append(f"- Write-back {wb} s: {info['counted']} Part A trials counted, "
                   f"{info['left_out_invalid_block']} left out because their block is invalid, "
                   f"{info['left_out_reduced']} with reduced observation shown on their own.")
    out.append("")
    for tb in summary["tables"]:
        out.append(f"## {tb['title']}")
        out.append("")
        if tb["note"]:
            out.append(tb["note"])
            out.append("")
        if not tb["rows"]:
            out.append("No rows.")
            out.append("")
            continue
        out.append("| " + " | ".join(c["header"] for c in tb["columns"]) + " |")
        out.append("|" + "|".join("---" for _ in tb["columns"]) + "|")
        for row in tb["rows"]:
            out.append("| " + " | ".join(fmt_cell(row, c).replace("|", "/") for c in tb["columns"]) + " |")
        out.append("")
    return "\n".join(out)


def write_csv(path, rows, fields=None):
    if fields is None:
        fields = []
        for r in rows:
            for k in r:
                if k not in fields:
                    fields.append(k)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


# ---------------------------------------------------------------- main


def analyse(evidence, out):
    evidence, out = Path(evidence), Path(out)
    _run_dirs, stage = find_runs(evidence)
    out.mkdir(parents=True, exist_ok=True)
    runs, trials, planned, partial = load_all(evidence)
    partial_runs = sorted({r["run"] for r in runs if r["partial"]})
    for t in trials:
        check_design_match(t)
    blocks = block_validity(trials, planned)
    for t in trials:
        t["_f"] = factors_of(t)
        t["ended_as"] = ended_as(t, blocks)
        t["block"] = t["_f"]["block"]

    # trials.csv
    trial_rows = []
    for t in sorted(trials, key=lambda t: (t["run"], t["_f"]["block_pos"] or 0, t["_f"]["order"] or 0,
                                           t["trial_id"])):
        f, res = t["_f"], t["result"]
        bk = blocks.get((t["run"], f["block"]), {"valid": None, "why": ""})
        base = {
            "run": t["run"], "sandbox": t["sandbox"], "trial_id": t["trial_id"],
            "planned": t["planned_row"] is not None, "block": f["block"], "block_pos": f["block_pos"],
            "order": f["order"],
            "kind": f["kind"], "control": f["control"], "workload": f["workload"],
            "cache_mode": f["cache_mode"], "write_back_s": f["write_back_s"],
            "backend": f["backend"], "observe": f["observe"], "part_b_signal": f["signal"],
            "cut_action": f["cut_action"], "seed": f["seed"],
            "end_state": res["end_state"] if res else "", "ended_as": t["ended_as"],
            "valid": res["valid"] if res else False,
            "invalid_reasons": "; ".join(res["invalid_reasons"]) if res else t["error"],
            "block_valid": bk["valid"], "block_why": bk["why"],
            "remote_complete_at_end": res["remote_complete_at_end"] if res else "",
        }
        t0 = res["t0_mono_ns"] if res else None
        base["L_rel_ms"] = rel_ms(res["L_mono_ns"], t0) if res else ""
        base["U_rel_ms"] = rel_ms(res["U_mono_ns"], t0) if res else ""
        base["window_ms"] = (f"{(res['U_mono_ns'] - res['L_mono_ns']) / 1e6:.3f}"
                             if res and res["U_mono_ns"] is not None and res["L_mono_ns"] is not None else "")
        cut = res["cut"] if res else None
        base["cut_fired"] = cut["fired"] if cut else ""
        base["complete_after_cut"] = cut["complete_after_cut"] if cut else ""
        base["complete_after_restart"] = cut["complete_after_restart"] if cut else ""
        base["control_passed"] = res["control"]["passed"] if res and f["kind"] == "k" else ""
        for sig in SIGNALS:
            row = dict(base, signal=sig)
            sd = (res["signals"] or {}).get(sig) if res else None
            if sd is None:
                row.update(outcome="not_scored", fired="", cycle="", send_rel_ms="", recv_rel_ms="",
                           went_back="")
            else:
                row.update(outcome=sd["outcome"], fired=sd["fired"], cycle=sd.get("cycle", ""),
                           send_rel_ms=rel_ms(sd["send_mono_ns"], t0),
                           recv_rel_ms=rel_ms(sd["recv_mono_ns"], t0), went_back=sd["went_back"])
            trial_rows.append(row)
    write_csv(out / "trials.csv", trial_rows)

    # accounting.csv
    by_id = {(t["run"], t["trial_id"]): t for t in trials}
    acc = []
    # not in design.jsonl: reruns (linked by rerun_of) and any unplanned folder
    planned_ids = {(r.get("run"), r.get("trial_id")) for r in planned}
    unplanned = [t for t in trials if (t["run"], t["trial_id"]) not in planned_ids]
    # Finding 55: chains are built only from links of trials that are in the rerun list and do
    # not name themselves, and are walked with a visited set, so a bad link can never loop.
    rerun_of = defaultdict(list)
    for t in trials:
        if t.get("rerun_of") and t.get("is_rerun") and t["planned_row"] is not None \
                and t["rerun_of"] != t["trial_id"]:
            rerun_of[(t["run"], t["rerun_of"])].append(t["trial_id"])

    def rerun_chain(run, tid):
        """Every rerun that replaces this trial, then its own reruns, in order."""
        out, seen, todo = [], {tid}, [tid]
        while todo:
            cur = todo.pop(0)
            for r in sorted(rerun_of.get((run, cur), [])):
                if r in seen:
                    continue
                seen.add(r)
                out.append(r)
                todo.append(r)
        return out

    pos_of = {}
    for t in trials:
        for b, pos in t.get("block_pos_map", {}).items():
            pos_of[(t["run"], b)] = pos
    seen_pos = defaultdict(dict)
    for row in planned:
        seen_pos[row.get("run")].setdefault(row.get("block"), len(seen_pos[row.get("run")]) + 1)
    for row in sorted(planned, key=lambda r: (r.get("run"), seen_pos[r.get("run")][r.get("block")],
                                              r.get("order") or 0)):
        t = by_id.get((row.get("run"), row.get("trial_id")))
        a = {k: row.get(k) for k in ("run", "trial_id", "block", "order") + FACTORS}
        a["block_pos"] = seen_pos[row.get("run")][row.get("block")]
        a["planned"] = True
        if t is None:
            a.update(ended_as="missing" if row.get("_run_ok", True) else "run_failed", end_state="",
                     valid="", reasons="no trial folder", in_done="")
        else:
            res = t["result"]
            a.update(ended_as=t["ended_as"], end_state=res["end_state"] if res else "",
                     valid=res["valid"] if res else False,
                     reasons="; ".join(res["invalid_reasons"]) if res else t["error"],
                     in_done=t["in_done"])
        chain = rerun_chain(row.get("run"), row.get("trial_id"))
        a["rerun_of"] = ""
        a["reruns"] = " ".join(chain)
        last = by_id.get((row.get("run"), chain[-1])) if chain else None
        a["last_rerun_ended_as"] = last["ended_as"] if last else ""
        acc.append(a)
    for u in unplanned:
        f, res = u["_f"], u["result"]
        a = {k: f.get(k) for k in ("block", "block_pos", "order") + FACTORS}
        chain = rerun_chain(u["run"], u["trial_id"])
        last = by_id.get((u["run"], chain[-1])) if chain else None
        a.update(run=u["run"], trial_id=u["trial_id"], planned=False, ended_as=u["ended_as"],
                 end_state=res["end_state"] if res else "", valid=res["valid"] if res else False,
                 reasons="; ".join(res["invalid_reasons"]) if res else u["error"], in_done=u["in_done"],
                 rerun_of=u.get("rerun_of") or "", reruns=" ".join(chain),
                 last_rerun_ended_as=last["ended_as"] if last else "")
        acc.append(a)
    acc_fields = ["run", "trial_id", "planned", "rerun_of", "block", "block_pos", "order", *FACTORS, "ended_as",
                  "end_state",
                  "valid", "reasons", "in_done", "reruns", "last_rerun_ended_as"]
    write_csv(out / "accounting.csv", acc, acc_fields)
    write_csv(out / "runs.csv", runs)
    # Ruling 82: a partial run is listed on its own and is in no other file's counts.
    write_csv(out / "partial.csv", partial, ["run", "trial_id", "planned", "has_folder", "end_state", "valid",
                                             "reasons"])

    # controls.csv
    ctl = []
    for t in trials:
        res, f = t["result"], t["_f"]
        if res is None:
            continue
        if f["kind"] == "k":
            ctl.append({"run": t["run"], "block": f["block"], "block_pos": f["block_pos"], "trial_id": t["trial_id"],
                        "counted": t["ended_as"] not in ("not_planned", "run_failed"),
                        "check": f["control"], "valid": res["valid"], "passed": res["control"]["passed"],
                        "why": res["control"]["why"], "end_state": res["end_state"],
                        "invalid_reasons": "; ".join(res["invalid_reasons"])})
        if res.get("s0_stopped_check"):
            c = res["s0_stopped_check"]
            ctl.append({"run": t["run"], "block": f["block"], "block_pos": f["block_pos"], "trial_id": t["trial_id"],
                        "counted": t["ended_as"] not in ("not_planned", "run_failed"),
                        "check": "s0_stopped", "valid": res["valid"], "passed": c["passed"],
                        "why": c["why"], "end_state": res["end_state"],
                        "invalid_reasons": "; ".join(res["invalid_reasons"])})
    ctl.sort(key=lambda r: (r["run"], r["block_pos"] or 0, r["trial_id"], r["check"]))
    write_csv(out / "controls.csv", ctl, ["run", "block", "block_pos", "trial_id", "check", "counted", "valid",
                                          "passed", "why", "end_state", "invalid_reasons"])

    # ---- tables
    tables = []
    scored_a = [t for t in trials if t["_f"]["kind"] == "a" and t["ended_as"] == "scored"]
    normal_a = [t for t in scored_a if t["_f"]["observe"] == "normal"]
    reduced_a = [t for t in scored_a if t["_f"]["observe"] != "normal"]
    part_a_info = {}
    for wb in sorted({t["_f"]["write_back_s"] for t in trials if t["_f"]["kind"] == "a"},
                     key=lambda v: level_key("write_back_s", v)):
        part_a_info[str(wb)] = {
            "counted": sum(1 for t in normal_a if t["_f"]["write_back_s"] == wb),
            "left_out_invalid_block": sum(1 for t in trials if t["_f"]["kind"] == "a"
                                          and t["_f"]["write_back_s"] == wb
                                          and t["ended_as"] == "in_invalid_block"),
            "left_out_reduced": sum(1 for t in reduced_a if t["_f"]["write_back_s"] == wb),
        }

    count_note = ("Counts only. No rate is claimed for a group that adds workloads or settings together.")
    tables.append(table("a_by_writeback", "Part A by write-back setting", count_note,
                        outcome_columns([]), outcome_rows(normal_a, ())))
    tables.append(table("a_by_backend", "Part A by write-back, then backend", count_note,
                        outcome_columns([col("backend", "Backend")]), outcome_rows(normal_a, ("backend",))))
    tables.append(table("a_by_workload", "Part A by write-back, then workload", count_note,
                        outcome_columns([col("workload", "Workload")]), outcome_rows(normal_a, ("workload",))))
    tables.append(table("a_by_cache", "Part A by write-back, then cache mode", count_note,
                        outcome_columns([col("cache_mode", "Cache mode")]),
                        outcome_rows(normal_a, ("cache_mode",))))
    tables.append(table(
        "a_by_combination", "Part A by combination (write-back, backend, workload, cache mode)",
        "One group is one combination of all four factors. Where a signal was never early in the "
        "group, the exact one-sided 95% upper limit on how often it is early is given, "
        "1 - 0.05^(1/n), labelled with n. It assumes the trials are independent. Too-close trials "
        "are not counted as early in that limit.",
        outcome_columns([col("backend", "Backend"), col("workload", "Workload"),
                         col("cache_mode", "Cache mode")], with_limit=True),
        outcome_rows(normal_a, ("backend", "workload", "cache_mode"), with_limit=True)))
    tables.append(table(
        "a_by_combination_sandbox", "Part A by combination and sandbox",
        "One group is one combination of all four factors on one sandbox. Kept for every "
        "combination so that sandboxes are never only seen added together.",
        outcome_columns([col("backend", "Backend"), col("workload", "Workload"),
                         col("cache_mode", "Cache mode"), col("sandbox", "Sandbox")], with_limit=True),
        outcome_rows(normal_a, ("backend", "workload", "cache_mode", "sandbox"), with_limit=True)))
    tables.append(table("a_by_sandbox", "Part A by write-back, then sandbox", count_note,
                        outcome_columns([col("sandbox", "Sandbox")]), outcome_rows(normal_a, ("sandbox",))))
    block_rows = outcome_rows(normal_a, ("sandbox", "block_pos", "block"))
    block_rows.sort(key=lambda r: (level_key("write_back_s", r["write_back_s"]), r["sandbox"],
                                   r["block_pos"] or 0, SIGNALS.index(r["signal"])))
    tables.append(table("a_by_block", "Part A by write-back, then sandbox and block, in run order",
                        count_note, outcome_columns([col("sandbox", "Sandbox"), col("block_pos", "Ran as"),
                                                     col("block", "Block")]),
                        block_rows))
    if reduced_a:
        tables.append(table("a_reduced", "Part A with reduced observation (pilot only), by write-back",
                            "Shown on their own. Never added to the normal trials.",
                            outcome_columns([]), outcome_rows(reduced_a, ())))

    # not scored: writer failed etc., by write-back and backend
    ns = defaultdict(lambda: defaultdict(int))
    for t in trials:
        f = t["_f"]
        if f["kind"] not in ("a", "b"):
            continue
        ns[(f["write_back_s"], f["kind"], f["backend"])][t["ended_as"]] += 1
    planned_ids = {(t["run"], t["trial_id"]) for t in trials}
    for row in planned:
        if (row.get("run"), row.get("trial_id")) not in planned_ids and row.get("kind") in ("a", "b"):
            ns[(row.get("write_back_s"), row.get("kind"), row.get("backend"))]["missing"] += 1
    ns_rows = []
    states = ["scored", "writer_error", "writer_timeout", "setup_failure", "harness_error", "interrupted",
              "unfinished", "invalid", "in_invalid_block", "unreadable", "missing", "run_failed", "not_planned"]
    for key in sorted(ns, key=lambda k: (level_key("write_back_s", k[0]), k[1], level_key("backend", k[2]))):
        r = {"write_back_s": key[0], "part": key[1].upper(), "backend": key[2]}
        for s in states:
            r[s] = ns[key].get(s, 0)
        r["n"] = sum(ns[key].values())
        ns_rows.append(r)
    tables.append(table("not_scored", "How trials ended, by write-back, part and backend",
                        "Trials where the writer failed are not scored for S1 to S6 and are counted here "
                        "on their own line.",
                        [col("write_back_s", "Write-back (s)"), col("part", "Part"), col("backend", "Backend"),
                         col("n", "Trials")] + [col(s, s.replace("_", " ").capitalize()) for s in states],
                        ns_rows))

    # Part B
    b_scored = [t for t in trials if t["_f"]["kind"] == "b" and t["ended_as"] == "scored"]
    def action_result(c):
        # Finding 28: cuts whose action succeeded, failed or was forced are separate rows.
        if not c["fired"]:
            return "not_fired"
        if c.get("forced_after_s") is not None:
            return "forced"
        return "succeeded" if c.get("action_succeeded") else "failed"

    results_order = ["succeeded", "failed", "forced", "not_fired"]
    groups = defaultdict(list)
    for t in b_scored:
        f = t["_f"]
        # Ruling 83: Part B results are shown per sandbox.
        groups[(f["write_back_s"], t["sandbox"], f["signal"], f["cut_action"],
                action_result(t["result"]["cut"]))].append(t)
    b_rows = []
    for key in sorted(groups, key=lambda k: (level_key("write_back_s", k[0]), k[1], level_key("signal", k[2]),
                                             level_key("cut_action", k[3]), results_order.index(k[4]))):
        ts = groups[key]
        cuts = [t["result"]["cut"] for t in ts]
        fired = [c for c in cuts if c["fired"]]
        restarted = [c for c in fired if c["restarted"]]
        b_rows.append({
            "write_back_s": key[0], "sandbox": key[1], "signal": key[2], "cut_action": key[3],
            "action_result": key[4],
            "n": len(ts), "fired": len(fired), "not_fired": len(ts) - len(fired),
            "complete_after_cut": sum(1 for c in fired if c["complete_after_cut"]),
            "incomplete_after_cut": sum(1 for c in fired if not c["complete_after_cut"]),
            "restarted": len(restarted),
            "complete_after_restart": sum(1 for c in restarted if c["complete_after_restart"]),
            "incomplete_after_restart": sum(1 for c in restarted if c["complete_after_restart"] is not True),
        })
    tables.append(table(
        "b_cut", "Part B by write-back, then sandbox, signal, cut action and whether the action succeeded",
        "One trial per combination, signal and action. Part B can show a loss. It cannot show safety. "
        "Cuts whose action succeeded, failed or was forced are on separate rows and never added together. "
        "Each sandbox is shown on its own (ruling 83).",
        [col("write_back_s", "Write-back (s)"), col("sandbox", "Sandbox"), col("signal", "Signal"),
         col("cut_action", "Cut action"),
         col("action_result", "Action"),
         col("n", "Valid trials"), col("fired", "Signal fired", "of_n"),
         col("complete_after_cut", "Complete after the cut", "of_fired"),
         col("incomplete_after_cut", "Not complete after the cut", "of_fired"),
         col("complete_after_restart", "Complete after the restart", "of_restarted"),
         col("incomplete_after_restart", "Not complete after the restart", "of_restarted")],
        b_rows))

    # blocks
    blk_rows = []
    for key in sorted(blocks, key=lambda k: (k[0], pos_of.get(k) or 10 ** 9, str(k[1]))):
        b = blocks[key]
        in_block = [t for t in trials if t["run"] == key[0] and t["_f"]["block"] == key[1]]
        blk_rows.append({
            "run": key[0], "sandbox": f"tw-rclone-{key[0]}", "block": key[1], "block_pos": pos_of.get(key),
            "valid": b["valid"], "control_failed": b["control_failed"],
            "why": b["why"] or "every control passed",
            "trials": len(in_block),
            "left_out_a": sum(1 for t in in_block if t["ended_as"] == "in_invalid_block" and t["_f"]["kind"] == "a"),
            "left_out_b": sum(1 for t in in_block if t["ended_as"] == "in_invalid_block" and t["_f"]["kind"] == "b"),
        })
    tables.append(table("blocks", "Blocks", "A block whose control failed is invalid. It is kept and "
                        "listed here, and its trials are left out of every count.",
                        [col("run", "Run"), col("sandbox", "Sandbox"), col("block_pos", "Ran as"),
                         col("block", "Block"), col("valid", "Valid"), col("control_failed", "Control failed"),
                         col("why", "Why"), col("trials", "Trial folders"),
                         col("left_out_a", "Part A trials left out"), col("left_out_b", "Part B trials left out")],
                        blk_rows))

    # controls summary
    cs = defaultdict(lambda: {"valid": 0, "passed": 0, "failed": 0, "invalid": 0})
    for r in ctl:
        if not r["counted"]:
            continue
        d = cs[r["check"]]
        if r["valid"]:
            d["valid"] += 1
            d["passed" if r["passed"] else "failed"] += 1
        else:
            d["invalid"] += 1
    c_order = list(scorer.CONTROLS) + ["s0_stopped"]
    c_rows = [dict(check=k, n=cs[k]["valid"], **cs[k]) for k in c_order if k in cs]
    tables.append(table("controls", "Controls", "Passed counts are of valid control trials. "
                        "s0_stopped is the check that S0 is early in every stopped-backend trial.",
                        [col("check", "Control"), col("passed", "Passed", "of_n"), col("failed", "Failed", "of_n"),
                         col("invalid", "Invalid trials (not counted)")], c_rows))

    # accounting summary
    acc_counts = defaultdict(lambda: defaultdict(int))
    for a in acc:
        tag = "" if a["planned"] else (" (rerun)" if a.get("rerun_of") else " (not planned)")
        acc_counts[a["run"]][a["ended_as"] + tag] += 1
    acc_states = sorted({k for v in acc_counts.values() for k in v})
    acc_rows = []
    for run in sorted(acc_counts):
        r = {"run": run, "n": sum(acc_counts[run].values())}
        for s in acc_states:
            r[s] = acc_counts[run].get(s, 0)
        acc_rows.append(r)
    tables.append(table("accounting", "Accounting of every trial",
                        "Every planned trial from every design.jsonl, by how it ended. A planned trial "
                        "with no folder is missing. A rerun of an interrupted trial (rerun_of in its "
                        "trial.json) is counted on its own as a rerun; accounting.csv links the two.",
                        [col("run", "Run"), col("n", "Rows")] + [col(s, s) for s in acc_states], acc_rows))

    # void check per write-back setting
    blocks_ctl_failed = sum(1 for b in blocks.values() if b["control_failed"])
    void_rows = []
    for wb in sorted({a["write_back_s"] for a in acc if a["planned"] and a["kind"] in ("a", "b")},
                     key=lambda v: level_key("write_back_s", v)):
        rows = [a for a in acc if a["planned"] and a["kind"] in ("a", "b") and a["write_back_s"] == wb]
        n_scored = sum(1 for a in rows if a["ended_as"] == "scored")
        # Finding 27: only trials that are invalid, interrupted, missing or ended in a harness
        # error (or a setup failure, or whose run failed its checks) count toward voiding.
        # Writer errors and writer timeouts are counted on their own line and never void.
        n_fault = sum(1 for a in rows if a["ended_as"] in FAULT_STATES)
        n_writer = sum(1 for a in rows if a["ended_as"] in WRITER_STATES)
        n_block = sum(1 for a in rows if a["ended_as"] == "in_invalid_block")
        why = []
        if n_fault * 10 > len(rows):
            why.append("more than 1 in 10 planned trials are invalid, interrupted, missing or a harness fault")
        if blocks_ctl_failed >= 2:
            why.append("controls failed in two or more blocks")
        void_rows.append({"write_back_s": wb, "n": len(rows), "scored": n_scored, "faults": n_fault,
                          "writer_failed": n_writer, "in_invalid_block": n_block,
                          "blocks_with_failed_control": blocks_ctl_failed, "void": bool(why),
                          "why": "; ".join(why) or "none"})
    tables.append(table("void", "When results are void, by write-back setting",
                        "Plan rule: nothing is claimed for a setting if more than 1 in 10 of its planned "
                        "trials are invalid, interrupted, missing or ended in a harness error, or controls "
                        "failed in two blocks. Writer errors and writer timeouts are not a fault of the test: "
                        "they are counted on their own and never void a setting.",
                        [col("write_back_s", "Write-back (s)"), col("n", "Planned Part A and B trials"),
                         col("scored", "Scored", "of_n"), col("faults", "Test faults", "of_n"),
                         col("writer_failed", "Writer error or timeout", "of_n"),
                         col("in_invalid_block", "In a block with a failed control", "of_n"),
                         col("blocks_with_failed_control", "Blocks with a failed control"),
                         col("void", "Void"), col("why", "Why")], void_rows))

    for tb in tables:
        write_csv(out / f"table-{tb['id']}.csv", tb["rows"], [c["key"] for c in tb["columns"]] +
                  [k for r in tb["rows"][:1] for k in r if k not in [c["key"] for c in tb["columns"]]])

    # Ruling 48: the stop rule "a control fails in two blocks" is applied here, per stage.
    stop = {"stage": stage, "blocks_with_failed_control": blocks_ctl_failed, "met": blocks_ctl_failed >= 2,
            "failed_blocks": [f"{k[0]} block {k[1]}" for k in sorted(blocks, key=lambda k: (k[0], pos_of.get(k) or 0))
                              if blocks[k]["control_failed"]]}
    summary = {
        "title": "rclone upload signals: result tables",
        "stop_rule": stop,
        "overview": {
            "stage": stage, "runs_failed_checks": sum(1 for r in runs if not r["checks_ok"] and not r["partial"]),
            "runs": len(runs), "trial_folders": len(trials), "planned_trials": len(planned),
            "planned_missing": sum(1 for a in acc if a["ended_as"] == "missing"),
            "unplanned_folders": len(unplanned),
            "rerun_folders": sum(1 for u in unplanned if u.get("rerun_of")),
            "partial_runs": partial_runs,
            "partial_trials": len(partial),
        },
        "part_a": part_a_info,
        "tables": tables,
    }
    with open(out / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, indent=1)
    (out / "tables.md").write_text(render_md(summary) + "\n", encoding="utf-8", newline="\n")
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Score every trial and build the result tables.")
    ap.add_argument("evidence", help="evidence folder (one run folder or many)")
    ap.add_argument("--out", required=True, help="folder for the CSV, Markdown and summary.json files")
    a = ap.parse_args(argv)
    ev = Path(a.evidence)
    if not ev.is_dir():
        print(f"analyse.py: {ev} is not a folder", file=sys.stderr)
        return 2
    if not any(ev.rglob("design.jsonl")):
        print(f"analyse.py: no design.jsonl under {ev}", file=sys.stderr)
        return 2
    try:
        summary = analyse(ev, a.out)
    except AnalyseError as e:
        print(f"analyse.py: {e}", file=sys.stderr)
        return 2
    print(Path(a.out) / "tables.md")
    st = summary["stop_rule"]
    if st["met"]:
        print(f"analyse.py: stop rule met: controls failed in {st['blocks_with_failed_control']} blocks of "
              f"stage {st['stage']} ({', '.join(st['failed_blocks'])}); do not start the next stage",
              file=sys.stderr)
        return EXIT_STOP_RULE
    return 0


if __name__ == "__main__":
    sys.exit(main())
