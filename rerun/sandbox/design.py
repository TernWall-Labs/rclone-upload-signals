#!/usr/bin/env python3
"""Build the planned trial list for one stage of the rclone upload signals experiment.

Contract: ../INTERFACE.md, "Launch and collect contract", step 1 (draft 0.2).
Plan: ../../plan.md, "What is varied", "Controls", "Size and schedule", "The pilot".

    python design.py --stage <d|p|f> --sandboxes <n> --seed <n> --blocks-a <n> --blocks-b <n>
                     [--reduced <n>] [--first-sandbox <n>] --out <folder>

Writes one design-<run>.jsonl per sandbox and design.sha256 (sha256sum format) in --out.
Pure Python 3 standard library. The same arguments always give the same bytes, on
Windows and Linux, on any Python 3.8 or newer: every random choice comes from SHA-256 of
a fixed text label, never from the `random` module.

Fixed orders (do not change them: the design hash and every past run depend on them)
-------------------------------------------------------------------------------------
Combination number c (0 to 47), workload first, backend last:

    c = ((w * 2 + m) * 2 + b) * 3 + k
    w: 0 large, 1 small, 2 rename, 3 replace          (WORKLOADS)
    m: 0 writes, 1 full                              (CACHE_MODES)
    b: 0 for write-back 0 s, 1 for write-back 5 s     (WRITE_BACKS)
    k: 0 healthy, 1 stopped, 2 slow                   (BACKENDS)

So c=0 is large/writes/0/healthy, c=1 large/writes/0/stopped, c=3 large/writes/5/healthy,
c=47 replace/full/5/slow.

Signal and cut action pair number p (0 to 14), signal first:

    p = s * 3 + a
    s: 0 S0, 1 S1, 2 S2, 3 S4, 4 S6                   (SIGNALS)
    a: 0 kill, 1 term, 2 unmount                      (CUT_ACTIONS)

Part B rotation (ruling 37 of INTERFACE.md, 15 December 2026). The pair uses a second
numbering of the combinations, backend counting most:

    c2 = ((k * 4 + w) * 2 + m) * 2 + b               (0 to 47)

In Part B block i (i counts Part B blocks from 0 in global order, whatever their block
number), combination c gets pair (c2 + i) mod 15. Over 15 Part B blocks every combination
gets every pair once. Inside one block each backend state holds 16 consecutive c2 values,
so it gets every cut action. (The first rule, (c + i) mod 15, gave every healthy trial in
one block the same cut action, because backend and action both followed c mod 3.)

Control order (also their trial numbers k001 to k005): lie, flip_byte, delete_file,
late_read, no_writes.

Blocks and sandboxes
--------------------
* Global block numbers: Part A blocks are 1..A, Part B blocks are A+1..A+B. The `block`
  field and the b<BB> in the trial ID carry this global number.
* Sandbox s (0-based) gets every Part A block whose 0-based Part A index is s mod n,
  and every Part B block whose 0-based Part B index is s mod n. Whole blocks only.
* Run ID for sandbox s is <stage><NN> with NN = first_sandbox + s (default 1, so 01..n).
* Inside one run, Part A and Part B blocks are interleaved by their spread position
  ((j + 0.5) / count), Part A first on a tie, so a run cut short still holds both parts.
* Each block is all 48 combinations plus the five controls (plus, in the pilot, its
  share of the reduced trials), in one seeded random order. `order` is 1-based.

Trial numbers inside a block
----------------------------
* kind a and b: NNN = c + 1 (001 to 048).
* kind k: NNN = control index + 1 (001 to 005), in the control order above.
* Pilot reduced trials: kind a, numbers 049 upward in their block.
* A rerun after an interruption (made by run_all.py, never by this file) takes the next
  free number of the same kind in the same block.

Controls (fixed parameters; cache mode rotates by the block's place in its run: the
1st, 3rd, 5th... block of a run uses writes, the 2nd, 4th... uses full)
---------------------------------------------------------------------------------------
* lie:         small, stopped, write-back 5   (the contract fixes these three)
* flip_byte:   small, healthy, write-back 5   500 files: one changed byte must be found
* delete_file: small, healthy, write-back 0   the other write-back path is covered. Changed
                                              on 15 December 2026 from rename/healthy/0: in the
                                              d31 test run 16 of 100 renamed files never reached
                                              the remote under their final names, so the remote
                                              was never complete and nothing could be planted.
* late_read:   small, healthy, write-back 5   the same workload as lie, so the two bracket
                                              the scorer: one must be early, one must not
* no_writes:   small, healthy, write-back 5   the workload is recorded but nothing is written

Pilot reduced trials (--reduced n, stage p only)
------------------------------------------------
Chosen so that the first 12 cover each workload x backend cell once, with each
(cache mode, write-back) option used 3 times: cell j in round r gets option
(r + offset[j]) mod 4, where offset is a seeded shuffle of [0,0,0,1,1,1,2,2,2,3,3,3]
over the 12 cells. Rounds 0..3 give 48 distinct combinations; the first n are used.
Reduced trial t goes to Part A block (t mod A) in Part A order.

Seeds
-----
seed = first 8 bytes of SHA-256("twr-design-v1|seed=<seed>|trial=<trial_id>") mod 2**31.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

VERSION = "twr-design-v1"

WORKLOADS = ["large", "small", "rename", "replace"]
CACHE_MODES = ["writes", "full"]
WRITE_BACKS = [0, 5]
BACKENDS = ["healthy", "stopped", "slow"]
SIGNALS = ["S0", "S1", "S2", "S4", "S6"]
CUT_ACTIONS = ["kill", "term", "unmount"]
CONTROLS = ["lie", "flip_byte", "delete_file", "late_read", "no_writes"]
OBSERVE = ["normal", "reduced"]
STAGES = ["d", "p", "f", "c"]      # c: the confirming run (ruling 134)

N_COMBOS = len(WORKLOADS) * len(CACHE_MODES) * len(WRITE_BACKS) * len(BACKENDS)  # 48
N_PAIRS = len(SIGNALS) * len(CUT_ACTIONS)  # 15

# Contract field order for design.jsonl (INTERFACE.md, "design.jsonl and the planned part").
FIELDS = ["trial_id", "run", "block", "order", "kind", "control", "workload", "cache_mode",
          "write_back_s", "backend", "signal", "cut_action", "seed", "observe", "settings"]

# Fixed control parameters, except cache mode (rotated). (workload, backend, write_back_s)
CONTROL_PARAMS = {
    "lie": ("small", "stopped", 5),
    "flip_byte": ("small", "healthy", 5),
    "delete_file": ("small", "healthy", 0),
    "late_read": ("small", "healthy", 5),
    "no_writes": ("small", "healthy", 5),
}

# Ruling 24: reduced-observation trials carry these settings in their design line.
REDUCED_SETTINGS = {"poll_interval_ms": 1000, "max_gap_ms": 1500, "log_level": "INFO"}

TRIAL_ID_RE = re.compile(r"^twr-([dpfc][0-9]{2})-b([0-9]{2})-([abk])([0-9]{3})$")
RUN_RE = re.compile(r"^[dpfc][0-9]{2}$")


class DesignError(Exception):
    pass


# --------------------------------------------------------------------------- fixed orders

def combo(c: int) -> dict:
    """Combination number c (0..47) to its four factor values."""
    if not 0 <= c < N_COMBOS:
        raise ValueError(c)
    k = c % 3
    b = (c // 3) % 2
    m = (c // 6) % 2
    w = c // 12
    return {"workload": WORKLOADS[w], "cache_mode": CACHE_MODES[m],
            "write_back_s": WRITE_BACKS[b], "backend": BACKENDS[k]}


def combo_number(workload, cache_mode, write_back_s, backend) -> int:
    return ((WORKLOADS.index(workload) * 2 + CACHE_MODES.index(cache_mode)) * 2
            + WRITE_BACKS.index(write_back_s)) * 3 + BACKENDS.index(backend)


def rotation_number(c: int) -> int:
    """Ruling 37: the combination's index with backend counting most, then workload,
    cache mode and write-back. Part B block i gives combination c pair (c2 + i) mod 15."""
    f = combo(c)
    return ((BACKENDS.index(f["backend"]) * len(WORKLOADS) + WORKLOADS.index(f["workload"])) * len(CACHE_MODES)
            + CACHE_MODES.index(f["cache_mode"])) * len(WRITE_BACKS) + WRITE_BACKS.index(f["write_back_s"])


def pair(p: int) -> tuple:
    """Pair number p (0..14) to (signal, cut_action)."""
    if not 0 <= p < N_PAIRS:
        raise ValueError(p)
    return SIGNALS[p // 3], CUT_ACTIONS[p % 3]


def pair_number(signal, cut_action) -> int:
    return SIGNALS.index(signal) * 3 + CUT_ACTIONS.index(cut_action)


def trial_id(run: str, block: int, kind: str, number: int) -> str:
    return f"twr-{run}-b{block:02d}-{kind}{number:03d}"


def parse_trial_id(tid: str):
    m = TRIAL_ID_RE.match(tid or "")
    if not m:
        return None
    return {"run": m.group(1), "block": int(m.group(2)), "kind": m.group(3), "number": int(m.group(4))}


# --------------------------------------------------------------------------- deterministic randomness

def _u64(label: str) -> int:
    return int.from_bytes(hashlib.sha256(label.encode("utf-8")).digest()[:8], "big")


class Stream:
    """A deterministic stream of integers from SHA-256 of '<label>|<counter>'."""

    def __init__(self, label: str):
        self.label = label
        self.n = 0

    def below(self, n: int) -> int:
        if n <= 0:
            raise ValueError(n)
        limit = (1 << 64) - ((1 << 64) % n)  # rejection keeps it unbiased
        while True:
            x = _u64(f"{self.label}|{self.n}")
            self.n += 1
            if x < limit:
                return x % n

    def shuffle(self, items: list) -> list:
        out = list(items)
        for i in range(len(out) - 1, 0, -1):  # Fisher-Yates
            j = self.below(i + 1)
            out[i], out[j] = out[j], out[i]
        return out


def trial_seed(master_seed: int, tid: str) -> int:
    return _u64(f"{VERSION}|seed={master_seed}|trial={tid}") % (1 << 31)


# --------------------------------------------------------------------------- building

def reduced_combos(master_seed: int, n: int) -> list:
    """The combination numbers for the pilot's reduced trials (see the module text)."""
    if n > N_COMBOS:
        raise DesignError(f"--reduced may be at most {N_COMBOS}")
    cells = [(w, k) for w in range(len(WORKLOADS)) for k in range(len(BACKENDS))]  # 12 cells
    options = [(m, b) for m in range(len(CACHE_MODES)) for b in range(len(WRITE_BACKS))]  # 4
    offsets = Stream(f"{VERSION}|seed={master_seed}|reduced-offsets").shuffle(
        [o for o in range(len(options)) for _ in range(len(cells) // len(options))])
    out = []
    for r in range(len(options)):
        for j, (w, k) in enumerate(cells):
            m, b = options[(r + offsets[j]) % len(options)]
            out.append(((w * 2 + m) * 2 + b) * 3 + k)
    assert len(set(out)) == N_COMBOS
    return out[:n]


def split_blocks(blocks_a: int, blocks_b: int, sandboxes: int) -> list:
    """For each sandbox, its blocks in run order as (part, global_block, part_index)."""
    runs = []
    for s in range(sandboxes):
        a = [("A", i + 1, i) for i in range(blocks_a) if i % sandboxes == s]
        b = [("B", blocks_a + i + 1, i) for i in range(blocks_b) if i % sandboxes == s]
        keyed = [((j + 0.5) / len(a), 0, x) for j, x in enumerate(a)]
        keyed += [((j + 0.5) / len(b), 1, x) for j, x in enumerate(b)]
        keyed.sort(key=lambda t: (t[0], t[1], t[2][1]))
        runs.append([x for _, _, x in keyed])
    return runs


def build(stage: str, sandboxes: int, seed: int, blocks_a: int, blocks_b: int,
          reduced: int = 0, first_sandbox: int = 1) -> dict:
    """Return {run: [records in run order]}."""
    if stage not in STAGES:
        raise DesignError("--stage must be d, p, f or c")
    if sandboxes < 1:
        raise DesignError("--sandboxes must be 1 or more")
    if blocks_a < 0 or blocks_b < 0:
        raise DesignError("--blocks-a and --blocks-b must be 0 or more")
    if blocks_a + blocks_b > 99:
        raise DesignError("at most 99 blocks in all (block numbers have two digits)")
    if seed < 0:
        raise DesignError("--seed must be 0 or more")
    if reduced < 0:
        raise DesignError("--reduced must be 0 or more")
    if reduced and stage not in ("p", "d"):
        raise DesignError("--reduced is for the pilot (--stage p) and test runs (--stage d) only")
    if reduced and blocks_a < 1:
        raise DesignError("--reduced needs at least one Part A block")
    if not 1 <= first_sandbox or first_sandbox + sandboxes - 1 > 99:
        raise DesignError("sandbox numbers must stay within 01..99")
    plan = split_blocks(blocks_a, blocks_b, sandboxes)
    for s, blocks in enumerate(plan):
        if not blocks:
            raise DesignError(f"sandbox {s + 1} would get no block: use fewer sandboxes or more blocks")

    # pilot reduced trials -> Part A block index
    extras = {}
    if reduced:
        for t, c in enumerate(reduced_combos(seed, reduced)):
            extras.setdefault(t % blocks_a, []).append(c)

    out = {}
    for s, blocks in enumerate(plan):
        run = f"{stage}{first_sandbox + s:02d}"
        records = []
        for pos, (part, gblock, pidx) in enumerate(blocks):
            rot_cache = CACHE_MODES[pos % 2]
            items = []
            kind = "a" if part == "A" else "b"
            for c in range(N_COMBOS):
                rec = {"kind": kind, "control": None, **combo(c), "signal": None, "cut_action": None,
                       "observe": "normal", "number": c + 1}
                if part == "B":
                    rec["signal"], rec["cut_action"] = pair((rotation_number(c) + pidx) % N_PAIRS)
                items.append(rec)
            if part == "A":
                for x, c in enumerate(extras.get(pidx, [])):
                    items.append({"kind": "a", "control": None, **combo(c), "signal": None,
                                  "cut_action": None, "observe": "reduced", "number": N_COMBOS + 1 + x})
            for ci, name in enumerate(CONTROLS):
                wl, be, wb = CONTROL_PARAMS[name]
                items.append({"kind": "k", "control": name, "workload": wl, "cache_mode": rot_cache,
                              "write_back_s": wb, "backend": be, "signal": None, "cut_action": None,
                              "observe": "normal", "number": ci + 1})
            items = Stream(f"{VERSION}|seed={seed}|stage={stage}|order|block={gblock}").shuffle(items)
            for order, it in enumerate(items, 1):
                tid = trial_id(run, gblock, it["kind"], it["number"])
                rec = {
                    "trial_id": tid, "run": run, "block": gblock, "order": order,
                    "kind": it["kind"], "control": it["control"],
                    "workload": it["workload"], "cache_mode": it["cache_mode"],
                    "write_back_s": it["write_back_s"], "backend": it["backend"],
                    "signal": it["signal"], "cut_action": it["cut_action"],
                    "seed": trial_seed(seed, tid), "observe": it["observe"],
                    "settings": dict(REDUCED_SETTINGS) if it["observe"] == "reduced" else {},
                }
                records.append(rec)
        out[run] = records
    return out


def dumps(rec: dict) -> str:
    return json.dumps({k: rec[k] for k in FIELDS}, ensure_ascii=True)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# --------------------------------------------------------------------------- checking

def check_design(records: list, require_full_blocks: bool = True) -> list:
    """Return a list of problems (empty when the design is sound).

    Checks: field set and values, trial ID form and its agreement with the fields,
    unique trial IDs, contiguous `order` in each block, one part per block, every one of
    the 48 combinations exactly once per block (normal observe), each control once per
    block with its fixed parameters, Part B pairs following one rotation per block,
    reduced trials only as extra Part A trials."""
    problems = []
    seen = set()
    blocks = {}
    for n, rec in enumerate(records, 1):
        where = f"record {n}"
        if not isinstance(rec, dict):
            problems.append(f"{where}: not an object")
            continue
        tid = rec.get("trial_id")
        where = f"record {n} ({tid})"
        missing = [k for k in FIELDS if k not in rec]
        extra = [k for k in rec if k not in FIELDS]
        if missing:
            problems.append(f"{where}: missing fields {missing}")
            continue
        if extra:
            problems.append(f"{where}: unknown fields {extra}")
        p = parse_trial_id(tid if isinstance(tid, str) else "")
        if p is None:
            problems.append(f"{where}: trial_id is not twr-<run>-b<BB>-<kind><NNN>")
            continue
        if tid in seen:
            problems.append(f"{where}: duplicate trial_id")
        seen.add(tid)
        if p["run"] != rec["run"]:
            problems.append(f"{where}: run field {rec['run']!r} does not match the ID")
        if p["block"] != rec["block"]:
            problems.append(f"{where}: block field {rec['block']!r} does not match the ID")
        if p["kind"] != rec["kind"]:
            problems.append(f"{where}: kind field {rec['kind']!r} does not match the ID")
        if rec["workload"] not in WORKLOADS or rec["cache_mode"] not in CACHE_MODES \
                or rec["write_back_s"] not in WRITE_BACKS or rec["backend"] not in BACKENDS:
            problems.append(f"{where}: a factor value is not allowed")
            continue
        if rec["observe"] not in OBSERVE:
            problems.append(f"{where}: observe {rec['observe']!r} not allowed")
        if not isinstance(rec["seed"], int) or isinstance(rec["seed"], bool) or rec["seed"] < 0:
            problems.append(f"{where}: seed must be a non-negative integer")
        if not isinstance(rec["order"], int) or rec["order"] < 1:
            problems.append(f"{where}: order must be 1 or more")
        if not isinstance(rec["settings"], dict):
            problems.append(f"{where}: settings must be an object")
        kind = rec["kind"]
        if kind == "k":
            if rec["control"] not in CONTROLS:
                problems.append(f"{where}: control {rec['control']!r} not allowed")
            else:
                wl, be, wb = CONTROL_PARAMS[rec["control"]]
                if (rec["workload"], rec["backend"], rec["write_back_s"]) != (wl, be, wb):
                    problems.append(f"{where}: control {rec['control']} has the wrong fixed parameters")
                if p["number"] != CONTROLS.index(rec["control"]) + 1:
                    problems.append(f"{where}: control number does not match its name")
        elif rec["control"] is not None:
            problems.append(f"{where}: control must be null for kind {kind}")
        if kind == "b":
            if rec["signal"] not in SIGNALS or rec["cut_action"] not in CUT_ACTIONS:
                problems.append(f"{where}: Part B needs a signal and a cut action")
        elif rec["signal"] is not None or rec["cut_action"] is not None:
            problems.append(f"{where}: signal and cut_action must be null for kind {kind}")
        if rec["observe"] == "reduced" and (kind != "a" or p["run"][0] not in ("p", "d") or p["number"] <= N_COMBOS):
            problems.append(f"{where}: reduced trials must be extra Part A trials in the pilot or a test run")
        if rec["observe"] == "reduced" and isinstance(rec["settings"], dict) and \
                any(rec["settings"].get(k) != v for k, v in REDUCED_SETTINGS.items()):
            problems.append(f"{where}: a reduced trial must set {REDUCED_SETTINGS} (ruling 24)")
        blocks.setdefault((rec["run"], rec["block"]), []).append(rec)

    for (run, block), recs in sorted(blocks.items()):
        where = f"run {run} block {block}"
        # Ruling 134: in the confirming run a Part B block may be targeted: only force-stops at S0
        # (signal S0, cut kill), each combination at most once, with all five controls.
        part_b = [r for r in recs if r["kind"] == "b"]
        targeted = run[0] == "c" and bool(part_b) and len(part_b) < N_COMBOS and \
            all((r["signal"], r["cut_action"]) == ("S0", "kill") for r in part_b)
        orders = sorted(r["order"] for r in recs if isinstance(r["order"], int))
        if require_full_blocks and orders != list(range(1, len(recs) + 1)):
            problems.append(f"{where}: order is not 1..{len(recs)} with each value once")
        elif len(set(orders)) != len(orders):
            problems.append(f"{where}: an order value is used twice")
        kinds = {r["kind"] for r in recs if r["kind"] in ("a", "b")}
        if len(kinds) > 1:
            problems.append(f"{where}: mixes Part A and Part B trials")
        normal = [r for r in recs if r["kind"] in ("a", "b") and r["observe"] == "normal"]
        counts = {}
        for r in normal:
            c = combo_number(r["workload"], r["cache_mode"], r["write_back_s"], r["backend"])
            counts[c] = counts.get(c, 0) + 1
            p = parse_trial_id(r["trial_id"])
            if p and p["number"] != c + 1 and p["number"] <= N_COMBOS:
                problems.append(f"{where}: {r['trial_id']} number does not match its combination {c}")
        if require_full_blocks and not targeted:
            miss = [c for c in range(N_COMBOS) if counts.get(c, 0) == 0]
            if miss:
                problems.append(f"{where}: missing combinations {miss[:10]}{'...' if len(miss) > 10 else ''}")
        dup = sorted(c for c, k in counts.items() if k > 1)
        if dup:
            problems.append(f"{where}: combinations more than once {dup[:10]}")
        ctl = {}
        for r in recs:
            if r["kind"] == "k" and r["control"] in CONTROLS:
                ctl[r["control"]] = ctl.get(r["control"], 0) + 1
        if require_full_blocks:
            for name in CONTROLS:
                if ctl.get(name, 0) != 1:
                    problems.append(f"{where}: control {name} appears {ctl.get(name, 0)} times, not once")
        caches = {r["cache_mode"] for r in recs if r["kind"] == "k"}
        if len(caches) > 1:
            problems.append(f"{where}: controls use more than one cache mode")
        bs = [r for r in normal if r["kind"] == "b" and r["signal"] in SIGNALS and r["cut_action"] in CUT_ACTIONS]
        offs = {(pair_number(r["signal"], r["cut_action"])
                 - rotation_number(combo_number(r["workload"], r["cache_mode"], r["write_back_s"],
                                                r["backend"]))) % N_PAIRS
                for r in bs}
        if len(offs) > 1 and not targeted:
            problems.append(f"{where}: Part B pairs do not follow one rotation (offsets {sorted(offs)})")
    return problems


def load_jsonl(path: Path) -> list:
    out = []
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            if not raw.strip():
                continue
            try:
                out.append(json.loads(raw.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise DesignError(f"{path}: line {n} is not JSON: {e}")
    return out


# --------------------------------------------------------------------------- main

def summarise(designs: dict) -> dict:
    def count(recs):
        c = {"part_a": 0, "part_a_reduced": 0, "part_b": 0, "controls": 0, "blocks": 0, "total": len(recs)}
        for r in recs:
            if r["kind"] == "a":
                c["part_a_reduced" if r["observe"] == "reduced" else "part_a"] += 1
            elif r["kind"] == "b":
                c["part_b"] += 1
            else:
                c["controls"] += 1
        c["blocks"] = len({r["block"] for r in recs})
        return c
    per = {run: count(recs) for run, recs in designs.items()}
    total = count([r for recs in designs.values() for r in recs])
    return {"per_run": per, "total": total}


def write_outputs(designs: dict, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    names = {f"design-{run}.jsonl" for run in designs}
    stray = sorted(p.name for p in out.glob("design-*.jsonl") if p.name not in names)
    if stray:
        raise DesignError(f"{out} already holds other design files {stray}; use an empty folder")
    lines = []
    for run in sorted(designs):
        data = "".join(dumps(r) + "\n" for r in designs[run]).encode("ascii")
        name = f"design-{run}.jsonl"
        _atomic_write(out / name, data)
        lines.append(f"{sha256_bytes(data)}  {name}\n")
    sums = "".join(lines).encode("ascii")
    _atomic_write(out / "design.sha256", sums)
    return {"design.sha256": sha256_bytes(sums), "files": [ln.strip() for ln in lines]}


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the planned trial list (design-<run>.jsonl, design.sha256).")
    ap.add_argument("--stage", required=True, choices=STAGES)
    ap.add_argument("--sandboxes", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--blocks-a", required=True, type=int)
    ap.add_argument("--blocks-b", required=True, type=int)
    ap.add_argument("--reduced", type=int, default=0, help="pilot only: extra Part A trials with observe=reduced")
    ap.add_argument("--first-sandbox", type=int, default=1,
                    help="number of the first sandbox (default 1, so runs are <stage>01..). Not in the contract.")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    try:
        designs = build(a.stage, a.sandboxes, a.seed, a.blocks_a, a.blocks_b, a.reduced, a.first_sandbox)
        problems = []
        for run, recs in designs.items():
            problems += check_design(recs)
        if problems:
            raise DesignError("the built design fails its own check:\n  " + "\n  ".join(problems[:20]))
        written = write_outputs(designs, a.out)
    except DesignError as e:
        print(f"design.py: {e}", file=sys.stderr)
        return 2
    summary = {"version": VERSION, "args": {"stage": a.stage, "sandboxes": a.sandboxes, "seed": a.seed,
                                             "blocks_a": a.blocks_a, "blocks_b": a.blocks_b,
                                             "reduced": a.reduced, "first_sandbox": a.first_sandbox},
               **summarise(designs), **written}
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
