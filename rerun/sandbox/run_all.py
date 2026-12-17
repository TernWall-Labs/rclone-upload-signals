#!/usr/bin/env python3
"""Resumable runner for one run of the rclone upload signals experiment.

Contract: ../INTERFACE.md draft 0.2 ("Evidence layout", "End states", "The runner as a
service"). Plan: ../../plan.md draft 0.2 ("Matching and accounting", "When it stops early").

    python3 run_all.py --run <run> --bundle <bundle dir> --results <results/<run> dir>
                       [--trial-timeout 1800] [--scratch /var/tmp/twr] [--disk-stop-pct 80]
                       [--disk-abort-pct 90] [--disk-path /] [--trial-script <bundle>/run_trial.py]
                       [--boot-id-file /proc/sys/kernel/random/boot_id] [--hostinfo-quick]

It never calls the boat CLI, holds no account key, never scores a trial.

What it does, in order
----------------------
1. DONE present: prints so and exits 0 (it never runs a trial again). STOPPED present:
   prints the reason and exits 3 (the unit has RestartPreventExitStatus=3). Delete STOPPED
   by hand to let it carry on.
2. Checks: run.json (from install.sh) names this run; design.jsonl has the hash in run.json
   and passes design.check_design; every bundle file matches BUNDLE.sha256 and the bundle
   hash matches run.json; rclone's binary matches run.json; done.jsonl and reruns.jsonl
   name only known trials. Any failure writes STOPPED with the reason and exits 3.
3. Host record at run start (once), and after a new boot ID.
4. Recovery: a trial with a folder but no runner line in done.jsonl is closed now. If its
   trial.json says "finished", the normal checks below run. Otherwise it is closed as
   `interrupted` and queued again under a new ID (the next free number of its kind in its
   block), with the same planned settings and seed.
5. Runs the remaining trials in order, each with
       python3 <bundle>/run_trial.py --design <file> --trial <id> --results <results/<run>>
   where <file> is design.jsonl, or design-reruns.jsonl for a rerun. A rerun runs at once
   after the trial it replaces. Host records at each block start and end.
6. After each trial: the trial's own end state is kept when trial.json says "finished"
   with a known end state and a SHA256SUMS that matches its folder, and the exit code is 0
   or the end state is not "complete". Otherwise (crash, non-zero exit with a "complete"
   claim, a hang past --trial-timeout, a missing or broken trial.json or SHA256SUMS) the
   trial is closed as `harness_error`. A heartbeat gap over 1 s on either clock closes it
   as `interrupted` and queues a rerun. When the runner changes trial.json it keeps the
   trial's own end state in `end_state_by_trial`, adds a line to `errors` and writes the
   trial's SHA256SUMS again. Then it cleans up /var/tmp/twr/<trial>/: leftover processes
   (process group, PID files, network namespace PIDs, then any process whose command line
   holds that exact folder), mounts under it, network namespaces whose name holds the
   trial ID or is named in <scratch>/<trial>/state.json (with its "veth_host" link), then
   the folder itself (rm --one-file-system).
7. Stops cleanly (STOPPED, exit 3) when: the root disk is over --disk-stop-pct used before
   a trial; it passes --disk-abort-pct during a trial (that trial is ended as
   harness_error first); interrupted trials in a block are more than 1 in 10 of that
   block's planned trials; marker-test failures are more than 1 in 10 of a block's planned
   trials, or of the run's planned trials. The counts are of trials already closed, so the
   rule fires as soon as the limit is certain to be passed.
8. When every trial is closed: block-end records, then the run SHA256SUMS, then DONE (the
   count of trial folders), written last. Exits 0.

Files it writes in results/<run>/, besides the contract's
---------------------------------------------------------
* runner.jsonl          one line per runner event, both clocks
* reruns.jsonl          one line per rerun: rerun_of, trial_id, reason, planned record
* design-reruns.jsonl   the reruns' planned records in design.jsonl form (run_trial input)
* trial-output/<trial>.log   run_trial.py's stdout and stderr
* STOPPED               JSON: why it stopped
All of them are listed in the run SHA256SUMS.

done.jsonl has one writer, this runner (rulings 30 and 53): every line carries "by":
"run_all.py", trial_id, end_state and bundle_sha256 (ruling 85). Any other line stops the run.

Ruling 77 (findings 16 and 36): the run's lists (done.jsonl, reruns.jsonl,
design-reruns.jsonl) are read strictly, so a torn or broken line stops the run. At the start
and before DONE, every closed trial must have exactly one done line and one folder with a
readable, finished trial.json whose trial ID, planned factors, bundle hash and end state agree
with the done line and the design; every interrupted trial must have exactly one rerun, and
every rerun must name an interrupted trial. DONE needs every planned and rerun trial closed.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import design as D  # noqa: E402
import cleanup as C  # noqa: E402

BY = "run_all.py"
END_STATES = ("complete", "writer_error", "writer_timeout", "setup_failure", "harness_error", "interrupted")
EXIT_STOPPED = 3
HEARTBEAT_GAP_NS = 1_000_000_000
KILL_GRACE_S = 10
POLL_S = 0.5


# Ruling 101: run_all.py's own copy of the contract's fixed settings.
FIXED_SETTINGS = {
    "poll_interval_ms": 100, "poll_timeout_ms": 500, "hold_s": 10, "max_gap_ms": 500, "tail_s": 20,
    "deadline_s": 300, "outage_s": 30, "writer_timeout_s": 180, "quiet_s": 10, "restart_deadline_s": 120,
    "scan_interval_ms": 100, "log_level": "DEBUG", "slow_link": {"delay_ms": 50, "rate_mbit": 200},
}
# Ruling 113: the keys every trial.json written by run_trial.py holds (the evidence of d52), so
# that a record run_all.py writes for a trial that left none holds them too, null when unknown.
NORMAL_TRIAL_KEYS = (
    "backend_restored_mono_ns", "backend_restored_real_ns", "boot_id_end", "boot_id_start", "bundle_sha256",
    "checker_stopped_mono_ns", "checker_stopped_real_ns", "compressed", "data_dir", "disk", "end_mono_ns",
    "end_real_ns", "end_state", "ended_by", "errors", "final_complete", "heartbeat_max_gap_ms", "link",
    "link_teardown", "manifest_files", "marker", "marker_delay_ns", "marker_ok", "mount_argv", "mount_pid",
    "mount_pids", "mount_rc_port", "mounts", "netem", "observer_notes", "observers", "poll_via_proxy",
    "poller_start_mono_ns", "poller_start_real_ns", "poller_stopped_mono_ns", "poller_stopped_real_ns",
    "rclone_sha256", "rclone_version", "rerun_of", "runner_pid", "serve_argv", "serve_pids", "settings",
    "settings_from_design", "stale_cleanup_dirs", "start_mono_ns", "start_real_ns", "state", "stderr_tails",
    "t0_mono_ns", "t0_real_ns", "t0_seen_by_runner_mono_ns", "warmup", "warmup_ok", "writer_argv",
    "writer_exit", "writer_prepare", "writer_start_mono_ns", "writer_start_real_ns", "writer_workload_run")
OBSERVER_NAMES = ("heartbeat", "watcher", "checker", "poller")


def same_json(a, b) -> bool:
    """Equality with types: 0, 0.0 and false differ (rulings 101 and 108)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return set(a) == set(b) and all(same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b))
    return a == b


def effective_settings(overrides: dict) -> dict:
    return json.loads(json.dumps(dict(FIXED_SETTINGS, **(overrides or {}))))


def settings_problem(tj: dict, overrides) -> str:
    """Rulings 101 and 102 (d): settings_from_design equals the design's overrides, and
    settings equals the fixed settings with them applied, typed, numbers above zero."""
    if not isinstance(overrides, dict):
        return "the planned settings is not an object"
    if "settings_from_design" not in tj or not same_json(tj["settings_from_design"], overrides):
        return "trial.json settings_from_design is not the design's settings (ruling 102 d)"
    if any(k not in FIXED_SETTINGS for k in overrides):
        return "the design overrides a setting that is not a fixed setting (ruling 101)"
    want = effective_settings(overrides)
    have = tj.get("settings")
    if not isinstance(have, dict) or not same_json(have, want):
        return "trial.json settings is not the fixed settings with the design's overrides (ruling 101)"

    def ok(v, d):
        if isinstance(d, dict):
            return isinstance(v, dict) and all(ok(v[k], d[k]) for k in d)
        if isinstance(d, str):
            return isinstance(v, str)
        return isinstance(v, int) and not isinstance(v, bool) and v > 0
    if not all(ok(have[k], FIXED_SETTINGS[k]) for k in FIXED_SETTINGS):
        return "trial.json settings has a value of the wrong type or not above zero (ruling 101)"
    return None


def started_fields(rec: dict, rerun_of=None) -> dict:
    """What run_trial.py's first trial.json holds besides the planned record: the settings
    (rulings 101 and 102 d) and the rerun link (ruling 102 f)."""
    ov = rec.get("settings") or {}
    return {"settings_from_design": json.loads(json.dumps(ov)), "settings": effective_settings(ov),
            "rerun_of": rerun_of}


def read_ledger(path: Path, required: bool = False) -> list:
    """Ruling 102 (a): every line is one JSON object, the file ends with a newline, and there
    are no blank lines. Anything else stops the run."""
    if not path.is_file():
        if required:
            raise Stop(f"{path.name} is missing")
        return []
    data = path.read_bytes()
    if not data:
        return []
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    out = []
    for n, raw in enumerate(lines, 1):
        if not raw.strip():
            raise Stop(f"{path.name} line {n} is blank (ruling 102 a)")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise Stop(f"{path.name} line {n} is not JSON: {e}")
        if not isinstance(obj, dict):
            raise Stop(f"{path.name} line {n} is not a JSON object")
        out.append(obj)
    if not data.endswith(b"\n"):
        raise Stop(f"{path.name} does not end with a newline (ruling 102 a)")
    return out


# Ruling 35: a trial folder always holds every evidence file named for its kind.
EVIDENCE_FILES = ("manifest.jsonl", "writer.jsonl", "polls.jsonl", "scans.jsonl", "events.jsonl",
                  "backend.jsonl", "heartbeat.jsonl", "final.jsonl")
PART_B_FILES = ("serverpolls.jsonl",)
LOG_FILES = ("mount.log", "serve.log")


class Stop(Exception):
    """A clean stop: STOPPED is written with this reason."""


# --------------------------------------------------------------------------- small helpers

def clocks() -> dict:
    if hasattr(time, "clock_gettime_ns"):
        return {"mono_ns": time.clock_gettime_ns(time.CLOCK_MONOTONIC),
                "real_ns": time.clock_gettime_ns(time.CLOCK_REALTIME)}
    return {"mono_ns": time.monotonic_ns(), "real_ns": time.time_ns()}


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def append_line(path: Path, obj: dict) -> None:
    """Append one JSON line, flushed and synced. Starts a new line if the file ends mid-line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(obj, ensure_ascii=True) + "\n").encode("ascii")
    with open(path, "ab+") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                data = b"\n" + data
        f.seek(0, os.SEEK_END)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(path: Path, strict: bool = False) -> list:
    """Read a JSON-lines file. A torn or bad line is skipped (strict=False) or an error."""
    out = []
    if not path.is_file():
        return out
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                if strict:
                    raise Stop(f"{path.name} line {n} is not JSON: {e}")
                continue
            if isinstance(obj, dict):
                out.append(obj)
            elif strict:
                raise Stop(f"{path.name} line {n} is not a JSON object")
    return out


def read_json(path: Path):
    try:
        with open(path, "rb") as f:
            obj = json.loads(f.read().decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def list_files(root: Path) -> list:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in sorted(filenames):
            out.append((Path(dirpath) / fn).relative_to(root).as_posix())
    return sorted(out)


def write_sums(folder: Path, rels: list) -> None:
    lines = "".join(f"{sha256_file(folder / r)}  {r}\n" for r in sorted(rels))
    atomic_write(folder / "SHA256SUMS", lines.encode("utf-8"))


def check_sums(folder: Path):
    """None when SHA256SUMS lists every other file with the right hash, else the reason."""
    sums = folder / "SHA256SUMS"
    if not sums.is_file():
        return "no SHA256SUMS"
    listed = {}
    try:
        for line in sums.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            m = re.match(r"^([0-9a-fA-F]{64}) [ *](.+)$", line)
            if not m:
                return f"bad SHA256SUMS line {line[:80]!r}"
            listed[m.group(2)] = m.group(1).lower()
    except (OSError, UnicodeDecodeError) as e:
        return f"SHA256SUMS unreadable: {e}"
    present = set(list_files(folder)) - {"SHA256SUMS"}
    if set(listed) != present:
        miss = sorted(present - set(listed))[:5]
        gone = sorted(set(listed) - present)[:5]
        return f"SHA256SUMS does not list exactly the files (unlisted {miss}, missing {gone})"
    for rel, digest in listed.items():
        if sha256_file(folder / rel) != digest:
            return f"SHA256SUMS hash mismatch for {rel}"
    return None


def disk_used_pct(path: str) -> float:
    u = shutil.disk_usage(path)
    return 100.0 * u.used / (u.used + u.free) if (u.used + u.free) else 0.0


def heartbeat_gap(trial_dir: Path):
    """The first gap over 1 s between heartbeat lines on either clock, or None."""
    import gzip
    p = trial_dir / "heartbeat.jsonl"
    opener = open
    if not p.is_file():
        p = trial_dir / "heartbeat.jsonl.gz"
        opener = gzip.open
        if not p.is_file():
            return None
    prev = None
    try:
        with opener(p, "rb") as f:
            for n, raw in enumerate(f, 1):
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                mono = _clock_field(obj, "mono_ns")
                real = _clock_field(obj, "real_ns")
                if mono is None and real is None:
                    continue
                if prev is not None:
                    pm, pr, pn = prev
                    if mono is not None and pm is not None and mono - pm > HEARTBEAT_GAP_NS:
                        return {"clock": "mono", "gap_ns": mono - pm, "after_line": pn, "line": n}
                    if real is not None and pr is not None and abs(real - pr) > HEARTBEAT_GAP_NS:
                        return {"clock": "real", "gap_ns": real - pr, "after_line": pn, "line": n}
                prev = (mono, real, n)
    except (OSError, EOFError) as e:
        return {"clock": None, "error": f"heartbeat unreadable: {e}"}
    return None


def _clock_field(obj: dict, suffix: str):
    if isinstance(obj.get(suffix), int):
        return obj[suffix]
    for k, v in obj.items():
        if k.endswith("_" + suffix) and isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


# --------------------------------------------------------------------------- the runner

class Runner:
    def __init__(self, a):
        self.a = a
        self.run_id = a.run
        self.results = Path(a.results)
        self.bundle = Path(a.bundle)
        self.scratch = Path(a.scratch)
        self.trial_script = Path(a.trial_script) if a.trial_script else self.bundle / "run_trial.py"
        self.design_path = self.results / "design.jsonl"
        self.reruns_design = self.results / "design-reruns.jsonl"
        self.done_path = self.results / "done.jsonl"
        self.reruns_path = self.results / "reruns.jsonl"
        self.hostinfo_path = self.results / "hostinfo.jsonl"
        self.log_path = self.results / "runner.jsonl"
        self.trials_dir = self.results / "trials"
        self.out_dir = self.results / "trial-output"
        self.boot = self.read_boot_id()

    # ---- logging
    def log(self, event: str, **kw) -> None:
        c = clocks()
        rec = {"event": event, "mono_ns": c["mono_ns"], "real_ns": c["real_ns"], "boot_id": self.boot, **kw}
        try:
            append_line(self.log_path, rec)
        except OSError:
            pass
        print(json.dumps(rec, ensure_ascii=True), flush=True)

    def read_boot_id(self):
        try:
            return Path(self.a.boot_id_file).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    # ---- main
    def run(self) -> int:
        if not self.results.is_dir():
            print(f"run_all.py: results folder not found: {self.results}", file=sys.stderr)
            return 1
        if (self.results / "DONE").is_file():
            print(f"run_all.py: {self.results}/DONE exists; the run is finished, nothing to do")
            return 0
        if (self.results / "STOPPED").is_file():
            reason = (self.results / "STOPPED").read_text(encoding="utf-8", errors="replace")
            print(f"run_all.py: STOPPED exists, not running. Reason: {reason.strip()}", file=sys.stderr)
            return EXIT_STOPPED
        self.log("runner_start", argv=sys.argv[1:], pid=os.getpid())
        try:
            self.load_and_check()
            self.host_start()
            self.recover()
            self.check_stop_rules()
            while True:
                nxt = self.next_trial()
                if nxt is None:
                    break
                self.run_one(nxt)
                self.check_stop_rules()
            self.finish()
            return 0
        except Stop as e:
            self.write_stopped(str(e))
            return EXIT_STOPPED

    # ---- loading and checking
    def load_and_check(self) -> None:
        rj = read_json(self.results / "run.json")
        if rj is None:
            raise Stop("run.json is missing or not JSON (install.sh writes it)")
        self.run_json = rj
        if rj.get("run") != self.run_id:
            raise Stop(f"run.json is for run {rj.get('run')!r}, not {self.run_id!r}")
        if not self.design_path.is_file():
            raise Stop("design.jsonl is missing")
        dh = sha256_file(self.design_path)
        if rj.get("design_sha256") and rj["design_sha256"] != dh:
            raise Stop(f"design.jsonl hash {dh} differs from run.json {rj['design_sha256']}")
        try:
            self.design = D.load_jsonl(self.design_path)
        except D.DesignError as e:
            raise Stop(str(e))
        read_ledger(self.design_path, required=True)        # ruling 102 (a)
        # A test run (stage d) may hold hand-picked trials from part of a block; the pilot and
        # the full run must hold whole blocks.
        problems = D.check_design(self.design, require_full_blocks=self.run_id[0] != "d")
        wrong_run = [r.get("trial_id") for r in self.design if r.get("run") != self.run_id]
        if wrong_run:
            problems.append(f"{len(wrong_run)} records are for another run, e.g. {wrong_run[0]}")
        if problems:
            raise Stop("design.jsonl fails its check: " + "; ".join(problems[:10]))
        self.by_id = {r["trial_id"]: r for r in self.design}
        self.planned_in_block = {}
        for r in self.design:
            self.planned_in_block[r["block"]] = self.planned_in_block.get(r["block"], 0) + 1

        # bundle
        m = self.bundle / "BUNDLE.sha256"
        if not m.is_file():
            raise Stop(f"bundle has no BUNDLE.sha256: {self.bundle}")
        bh = sha256_file(m)
        if rj.get("bundle_sha256") and rj["bundle_sha256"] != bh:
            raise Stop(f"bundle hash {bh} differs from run.json {rj['bundle_sha256']}")
        for line in m.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            mm = re.match(r"^([0-9a-fA-F]{64}) [ *](.+)$", line)
            if not mm:
                raise Stop(f"bad BUNDLE.sha256 line {line[:80]!r}")
            f = self.bundle / mm.group(2)
            if not f.is_file() or sha256_file(f) != mm.group(1).lower():
                raise Stop(f"bundle file {mm.group(2)} does not match BUNDLE.sha256")
        self.bundle_sha256 = bh
        if not self.trial_script.is_file():
            raise Stop(f"trial script not found: {self.trial_script}")
        rc = rj.get("rclone_sha256")
        rpath = rj.get("rclone_path") or "/usr/local/bin/rclone"
        if rc:
            if not os.path.isfile(rpath) or sha256_file(rpath) != rc:
                raise Stop(f"{rpath} does not match the rclone hash in run.json")

        # reruns and done, read strictly (ruling 77)
        self.reruns = read_ledger(self.reruns_path)
        self.rerun_by_id = {}
        for x in self.reruns:
            tid, src = x.get("trial_id"), x.get("rerun_of")
            if tid in self.by_id or tid in self.rerun_by_id:
                raise Stop(f"reruns.jsonl: duplicate trial ID {tid}")
            # Ruling 102 (e): a rerun names a different, earlier trial (so no loop can form) ...
            if src == tid or (src not in self.by_id and src not in self.rerun_by_id):
                raise Stop(f"reruns.jsonl: {tid} reruns unknown trial {src} (ruling 102 e)")
            if any(y.get("rerun_of") == src for y in self.rerun_by_id.values()):
                raise Stop(f"reruns.jsonl: {src} is rerun twice (ruling 102 e)")
            p = x.get("planned")
            if not isinstance(p, dict) or p.get("trial_id") != tid:
                raise Stop(f"reruns.jsonl: {tid} has no matching planned record")
            # ... with every planned key (ruling 102 b), equal to its parent's but for the ID
            parent = self.by_id[src] if src in self.by_id else self.rerun_by_id[src]["planned"]
            miss = [k for k in D.FIELDS if k not in p]
            diff = [k for k in D.FIELDS if k != "trial_id" and k in p and not same_json(p[k], parent.get(k))]
            if miss or diff:
                raise Stop(f"reruns.jsonl: {tid}'s planned record lacks {miss} or differs from {src}'s in {diff} "
                           f"(ruling 102 b and e)")
            self.rerun_by_id[tid] = x
        self.sync_reruns_design()
        self.reload_done()
        self.reconcile("at runner start")

    def reload_done(self) -> None:
        self.done_lines = read_ledger(self.done_path)     # ruling 102 (a)
        self.closed = {}
        for n, d in enumerate(self.done_lines, 1):
            tid = d.get("trial_id")
            if tid not in self.by_id and tid not in self.rerun_by_id:
                raise Stop(f"done.jsonl names trial {tid!r}, which is not in the design or reruns")
            if d.get("by") != BY:
                raise Stop(f"done.jsonl line {n} ({tid}) is not from {BY} (by {d.get('by')!r}); "
                           f"it has one writer (rulings 30, 53)")
            if tid in self.closed:
                raise Stop(f"done.jsonl closes trial {tid} twice")
            if d.get("end_state") not in END_STATES:
                raise Stop(f"done.jsonl line {n} ({tid}) has end state {d.get('end_state')!r}")
            self.closed[tid] = d

    def reconcile(self, when: str) -> None:
        """Review finding 16: every closed trial still has its folder, a finished
        trial.json with the same end state as its done line, and a SHA256SUMS that holds;
        every trial folder is a planned or rerun trial; every rerun record names a closed
        interrupted trial. Anything else stops the run: evidence may have been lost."""
        problems = []
        for tid, d in self.closed.items():
            if d.get("bundle_sha256") != self.bundle_sha256:
                problems.append(f"{tid}: done.jsonl bundle hash {d.get('bundle_sha256')!r} is not the run's")
            tdir = self.trials_dir / tid
            if not tdir.is_dir():
                problems.append(f"{tid} is closed in done.jsonl but its folder is gone")
                continue
            tj = read_json(tdir / "trial.json")
            if tj is None:
                problems.append(f"{tid} is closed but its trial.json is unreadable")
                continue
            if tj.get("state") != "finished" or tj.get("end_state") != d.get("end_state"):
                problems.append(f"{tid}: trial.json says {tj.get('state')}/{tj.get('end_state')}, "
                                f"done.jsonl says {d.get('end_state')}")
            if tj.get("trial_id") != tid:
                problems.append(f"{tid}: trial.json names trial {tj.get('trial_id')!r}")
            planned = self.planned(tid)
            # Ruling 102 (b): every planned key is in trial.json, the ones that may be null
            # included, with the planned value; (d) and ruling 101: settings_from_design is the
            # design's settings and settings the fixed settings with them applied.
            diff = [k for k in D.FIELDS if k != "settings" and (k not in tj or not same_json(tj[k], planned.get(k)))]
            if diff:
                problems.append(f"{tid}: trial.json differs from its planned record in {diff[:5]}")
            why = settings_problem(tj, planned.get("settings"))
            if why:
                problems.append(f"{tid}: {why}; it differs from its planned record")
            # Ruling 102 (f): rerun_of is the reruns.jsonl link, or null, in trial.json and the done line.
            want_of = self.rerun_by_id[tid]["rerun_of"] if tid in self.rerun_by_id else None
            if "rerun_of" not in tj or tj["rerun_of"] != want_of:
                problems.append(f"{tid}: trial.json rerun_of is {tj.get('rerun_of', 'absent')!r}, not {want_of!r} "
                                f"(ruling 102 f)")
            if "rerun_of" not in d or d["rerun_of"] != want_of:
                problems.append(f"{tid}: the done line's rerun_of is {d.get('rerun_of', 'absent')!r}, not "
                                f"{want_of!r} (ruling 102 f)")
            if tj.get("bundle_sha256") != self.bundle_sha256:
                problems.append(f"{tid}: trial.json bundle hash {tj.get('bundle_sha256')!r} is not the run's")
            bad = check_sums(tdir)
            if bad:
                problems.append(f"{tid}: {bad}")
        if self.trials_dir.is_dir():
            for p in sorted(self.trials_dir.iterdir()):
                if p.is_dir() and p.name not in self.by_id and p.name not in self.rerun_by_id:
                    problems.append(f"trial folder {p.name} is not in the design or reruns")
        # the rerun chain, both ways (ruling 77)
        by_src = {}
        for x in self.reruns:
            src = x.get("rerun_of")
            by_src.setdefault(src, []).append(x["trial_id"])
            if src in self.closed and self.closed[src].get("end_state") != "interrupted":
                problems.append(f"rerun {x['trial_id']} replaces {src}, which was closed as "
                                f"{self.closed[src].get('end_state')}")
            elif src in self.closed and self.closed[src].get("rerun_as") != x["trial_id"]:
                problems.append(f"rerun {x['trial_id']} replaces {src}, whose done line names "
                                f"{self.closed[src].get('rerun_as')!r}")
        for src, kids in by_src.items():
            if len(kids) != 1:
                problems.append(f"{src} has {len(kids)} reruns: {kids[:3]}")
        for tid, d in self.closed.items():
            if d.get("end_state") == "interrupted" and by_src.get(tid) != [d.get("rerun_as")]:
                problems.append(f"{tid} was interrupted, but its rerun {d.get('rerun_as')!r} is not "
                                f"the one rerun record for it")
            if d.get("end_state") != "interrupted" and d.get("rerun_as") is not None:
                problems.append(f"{tid} names a rerun but was closed as {d.get('end_state')}")
        if problems:
            raise Stop(f"evidence check {when} failed: " + "; ".join(problems[:5])
                       + (f" (and {len(problems) - 5} more)" if len(problems) > 5 else ""))
        self.log("reconciled", when=when, closed=len(self.closed))

    def planned(self, tid: str) -> dict:
        return self.by_id[tid] if tid in self.by_id else self.rerun_by_id[tid]["planned"]

    def sync_reruns_design(self) -> None:
        """design-reruns.jsonl holds each rerun's planned record (ruling 54). A file that is
        behind reruns.jsonl by whole lines (a crash between the two writes) is brought up to
        date; one that disagrees with it stops the run."""
        lines = [D.dumps(x["planned"]) + "\n" for x in self.reruns]
        data = "".join(lines).encode("ascii")
        have = self.reruns_design.read_bytes() if self.reruns_design.is_file() else b""
        if have == data:
            return
        read_ledger(self.reruns_design)                    # ruling 102 (a)
        if not data.startswith(have) or (have and not have.endswith(b"\n")):
            raise Stop("design-reruns.jsonl disagrees with reruns.jsonl")
        if self.reruns:
            atomic_write(self.reruns_design, data)

    # ---- order
    def ordered_ids(self) -> list:
        children = {}
        for x in self.reruns:
            children.setdefault(x["rerun_of"], []).append(x["trial_id"])
        out = []

        def add(tid):
            out.append(tid)
            for c in children.get(tid, []):
                add(c)
        for r in self.design:
            add(r["trial_id"])
        return out

    def next_trial(self):
        for tid in self.ordered_ids():
            if tid not in self.closed:
                return tid
        return None

    def block_ids(self, block: int) -> list:
        return [t for t in self.ordered_ids() if self.planned(t)["block"] == block]

    # ---- host records
    def hostinfo(self, reason: str, block=None) -> None:
        argv = [sys.executable, "-B", str(HERE / "hostinfo.py"), "--out", str(self.hostinfo_path),
                "--run", self.run_id, "--reason", reason, "--bundle", str(self.bundle),
                "--scratch", str(self.scratch)]
        if block is not None:
            argv += ["--block", str(block)]
        rp = self.run_json.get("rclone_path")
        if rp:
            argv += ["--rclone", rp]
        if self.a.hostinfo_quick:
            argv.append("--quick")
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            ok = p.returncode == 0
            err = p.stderr.decode("utf-8", "replace")[-500:]
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, err = False, str(e)
        if not ok:
            c = clocks()
            append_line(self.hostinfo_path, {"record": "hostinfo", "run": self.run_id, "reason": reason,
                                             "block": block, "boot_id": self.boot, "error": err,
                                             "start_mono_ns": c["mono_ns"], "start_real_ns": c["real_ns"]})
        self.log("hostinfo", reason=reason, block=block, ok=ok, error=None if ok else err)

    def host_records(self) -> list:
        return read_jsonl(self.hostinfo_path)

    def host_start(self) -> None:
        recs = self.host_records()
        if not any(r.get("reason") == "run_start" for r in recs):
            self.hostinfo("run_start")
            return
        last_boot = next((r.get("boot_id") for r in reversed(recs) if r.get("boot_id")), None)
        if last_boot != self.boot:
            self.log("new_boot", previous=last_boot)
            self.hostinfo("new_boot")

    def has_host(self, reason: str, block: int) -> bool:
        return any(r.get("reason") == reason and r.get("block") == block for r in self.host_records())

    # ---- recovery
    def recover(self) -> None:
        for tid in self.ordered_ids():
            if tid in self.closed:
                continue
            tdir = self.trials_dir / tid
            if not tdir.exists():
                continue
            tj = read_json(tdir / "trial.json")
            cleaned = self.cleanup(tid, proc=None)
            if tj and tj.get("state") == "finished":
                self.log("recover_finished", trial=tid)
                self.after_trial(tid, exit_code=None, timed_out=False, note="closed at runner start",
                                 cleaned=cleaned)
                self.stop_if_logs_unsaved(tid, cleaned)
                continue
            else:
                why = (f"left in state {tj.get('state')!r} at runner start" if tj
                       else "trial folder without a readable trial.json at runner start")
                if tj and tj.get("boot_id_start") and tj.get("boot_id_start") != self.boot:
                    why += f"; boot ID was {tj.get('boot_id_start')}, now {self.boot}"
                self.interrupt(tid, why, tj, cleaned=cleaned)
                self.stop_if_logs_unsaved(tid, cleaned)
        # reruns created above are picked up by next_trial()

    # ---- one trial
    def run_one(self, tid: str) -> None:
        p = self.planned(tid)
        block = p["block"]
        pct = disk_used_pct(self.a.disk_path)
        if pct > self.a.disk_stop_pct:
            raise Stop(f"root disk {pct:.1f}% used, over {self.a.disk_stop_pct}% (before {tid})")
        if not self.has_host("block_start", block):
            self.hostinfo("block_start", block)
        design_file = self.design_path if tid in self.by_id else self.reruns_design
        self.out_dir.mkdir(parents=True, exist_ok=True)
        argv = [sys.executable, str(self.trial_script), "--design", str(design_file), "--trial", tid,
                "--results", str(self.results)]
        self.scratch.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.log("trial_start", trial=tid, block=block, argv=argv)
        t0 = time.monotonic()
        timed_out = False
        disk_abort = None
        with open(self.out_dir / f"{tid}.log", "ab") as out:
            proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, cwd=str(self.scratch),
                                    env=env, start_new_session=True)
            self.current = proc
            while True:
                try:
                    code = proc.wait(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() - t0 > self.a.trial_timeout:
                    timed_out = True
                    self.log("trial_timeout", trial=tid, limit_s=self.a.trial_timeout)
                    code = self.kill_group(proc)
                    break
                try:
                    pct = disk_used_pct(self.a.disk_path)
                except OSError:
                    pct = 0.0
                if pct > self.a.disk_abort_pct:
                    disk_abort = f"root disk {pct:.1f}% used during {tid}, over {self.a.disk_abort_pct}%"
                    self.log("trial_disk_abort", trial=tid, used_pct=round(pct, 2))
                    code = self.kill_group(proc)
                    break
        self.current = None
        self.log("trial_exit", trial=tid, exit_code=code, seconds=round(time.monotonic() - t0, 3),
                 timed_out=timed_out)
        cleaned = self.cleanup(tid, proc=proc)
        note = None
        if disk_abort:
            note = disk_abort
        self.after_trial(tid, exit_code=code, timed_out=timed_out, note=note, cleaned=cleaned,
                         force_harness=bool(disk_abort))
        self.stop_if_logs_unsaved(tid, cleaned)
        if self.block_complete(block) and not self.has_host("block_end", block):
            self.hostinfo("block_end", block)
        if disk_abort:
            raise Stop(disk_abort)

    def stop_if_logs_unsaved(self, tid, cleaned) -> None:
        """Finding 15: when a log could not be saved and checked, the scratch folder is
        kept and the run stops after the trial is closed."""
        if cleaned and cleaned.get("logs_not_saved"):
            raise Stop(f"{tid}: logs could not be saved into the evidence folder "
                       f"({'; '.join(cleaned['logs_not_saved'])}); scratch kept at {self.scratch / tid}")

    def kill_group(self, proc) -> int:
        """End the trial's process group: TERM, wait, then KILL. Returns the exit code."""
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                return proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            proc.kill()
        try:
            return proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            return -9

    def block_complete(self, block: int) -> bool:
        return all(t in self.closed for t in self.block_ids(block))

    # ---- after a trial
    def after_trial(self, tid, exit_code, timed_out, note=None, cleaned=None, force_harness=False) -> None:
        tdir = self.trials_dir / tid
        tj = read_json(tdir / "trial.json") if tdir.is_dir() else None
        gap = heartbeat_gap(tdir) if tdir.is_dir() else None
        if gap and gap.get("clock"):
            self.interrupt(tid, f"heartbeat gap of {gap['gap_ns'] / 1e9:.3f} s on the {gap['clock']} clock "
                                f"(lines {gap['after_line']} to {gap['line']})", tj, exit_code=exit_code,
                           cleaned=cleaned)
            return
        reasons = []
        if force_harness:
            reasons.append(note or "ended by the runner")
        if timed_out:
            reasons.append(f"trial script ran past the hard limit of {self.a.trial_timeout} s and was ended")
        if tj is None:
            reasons.append("no readable trial.json after the trial script ended")
        else:
            if tj.get("state") != "finished":
                reasons.append(f"trial.json state is {tj.get('state')!r}, not 'finished'")
            if tj.get("end_state") not in END_STATES:
                reasons.append(f"trial.json end_state {tj.get('end_state')!r} is not a known end state")
            if tj.get("trial_id") not in (None, tid):
                reasons.append(f"trial.json names trial {tj.get('trial_id')!r}")
        if exit_code not in (0, None) and not reasons:
            if tj.get("end_state") == "complete":
                reasons.append(f"trial script exited {exit_code} but trial.json says complete")
        if not reasons:
            bad = check_sums(tdir)
            if bad:
                reasons.append(f"trial evidence check failed: {bad}")
        if gap and not gap.get("clock"):
            reasons.append(gap.get("error", "heartbeat unreadable"))
        if reasons:
            self.close(tid, "harness_error", "; ".join(reasons), tj, exit_code=exit_code, cleaned=cleaned)
            return
        if tj.get("end_state") == "interrupted":
            self.interrupt(tid, "trial.json says interrupted", tj, exit_code=exit_code, cleaned=cleaned,
                           rewrite=False)
            return
        self.record_done(tid, tj.get("end_state"), tj, exit_code=exit_code, note=note, cleaned=cleaned)

    def close(self, tid, end_state, reason, tj, exit_code=None, cleaned=None, rerun_as=None,
              rewrite=True) -> None:
        """Mark the trial's folder with the runner's end state and append the done line."""
        tdir = self.trials_dir / tid
        if rewrite:
            tdir.mkdir(parents=True, exist_ok=True)
            c = clocks()
            made_here = not tj
            base = dict(tj) if tj else self.never_started_record(tid)
            if base.get("end_state") != end_state:
                base["end_state_by_trial"] = base.get("end_state")
            base["state"] = "finished"
            base["end_state"] = end_state
            if not base.get("bundle_sha256"):
                # the trial ended before it wrote its bundle hash; it ran with the run's bundle,
                # which this runner checked at its start
                base["bundle_sha256"] = self.bundle_sha256
                base["bundle_sha256_set_by"] = BY
            if not base.get("ended_by"):
                base["ended_by"] = "error"
            errs = base.get("errors") if isinstance(base.get("errors"), list) else []
            base["errors"] = errs + [f"runner: {reason}"]
            # A trial that left a trial.json gets end times and boot_id_end: the runner's at closing
            # time, as end_set_by says. Ruling 113: a record for a trial that left none gets no
            # invented time; its times stay null.
            if not made_here:
                if base.get("end_mono_ns") is None:
                    base["end_mono_ns"], base["end_real_ns"] = c["mono_ns"], c["real_ns"]
                    base["end_set_by"] = BY
                if not base.get("boot_id_end"):
                    base["boot_id_end"] = self.boot
                    base["boot_id_end_set_by"] = BY
            # Ruling 113: every key of a normal trial.json is there, null where not known.
            for k in NORMAL_TRIAL_KEYS:
                base.setdefault(k, None)
            # Ruling 94: the keys the collector and scorer read are always there.
            base.setdefault("rerun_of", self.rerun_by_id[tid]["rerun_of"] if tid in self.rerun_by_id else None)
            base["runner_closed"] = {"by": BY, "end_state": end_state, "reason": reason,
                                     "mono_ns": c["mono_ns"], "real_ns": c["real_ns"], "boot_id": self.boot,
                                     "exit_code": exit_code, "rerun_as": rerun_as}
            # ruling 35: every named evidence file exists, empty if need be
            made = []
            kind = self.planned(tid).get("kind")
            for name in EVIDENCE_FILES + (PART_B_FILES if kind == "b" else ()):
                if not (tdir / name).exists() and not (tdir / (name + ".gz")).exists():
                    (tdir / name).write_bytes(b"")
                    made.append(name)
            for name in LOG_FILES:
                if not (tdir / (name + ".gz")).exists():
                    with gzip.open(tdir / (name + ".gz"), "wb") as fo:
                        fo.write(b"")
                    made.append(name + ".gz")
            # Ruling 113: a Part B trial closed this way gets a cut.json in the never-fired shape.
            if made_here and kind == "b" and not (tdir / "cut.json").exists():
                (tdir / "cut.json").write_text(json.dumps(self.never_fired_cut(tid, reason), indent=1) + "\n",
                                               encoding="ascii")
                made.append("cut.json")
            if made:
                base["runner_closed"]["empty_files_added"] = made
            # ruling 49: one form of each large log, compressed (a crash can leave plain files,
            # or both forms when it came while compressing)
            try:
                comp = C.compress_evidence(str(tdir))
                if comp:
                    base["runner_closed"]["compressed"] = comp
            except OSError as e:
                base["runner_closed"]["compress_error"] = str(e)
                base["errors"].append(f"runner: compressing the logs failed: {e}")
            atomic_write(tdir / "trial.json", (json.dumps(base, ensure_ascii=True, indent=1) + "\n").encode("ascii"))
            # every other file is hashed, partial ones too: evidence is never deleted
            write_sums(tdir, [r for r in list_files(tdir) if r != "SHA256SUMS"])
            tj = base
        self.record_done(tid, end_state, tj, exit_code=exit_code, note=reason, cleaned=cleaned, rerun_as=rerun_as)

    def never_started_record(self, tid) -> dict:
        """Ruling 113 (finding 66): the trial.json for a trial that left none. Every key of a
        normal one is there; what is known from the plan is filled in, everything else is null,
        and no time is invented."""
        p = self.planned(tid)
        rec = {k: None for k in NORMAL_TRIAL_KEYS}
        rec.update({k: p[k] for k in D.FIELDS if k != "settings"})
        rec.update({
            "state": "started", "bundle_sha256": self.bundle_sha256, "errors": [],
            "settings_from_design": json.loads(json.dumps(p.get("settings") or {})),
            "settings": effective_settings(p.get("settings") or {}),
            "rerun_of": self.rerun_by_id[tid]["rerun_of"] if tid in self.rerun_by_id else None,
            "poll_via_proxy": p.get("control") == "lie", "mount_pids": [], "serve_pids": [],
            # ruling 88: an observer that was never started keeps its entry, nulls and clean false
            "observers": {n: {"pid": None, "started_mono_ns": None, "started_real_ns": None,
                              "stopped_mono_ns": None, "stopped_real_ns": None, "exit": None, "clean": False}
                          for n in OBSERVER_NAMES + (("checker2", "poller2") if p.get("kind") == "b" else ())},
        })
        return rec

    def never_fired_cut(self, tid, reason) -> dict:
        """Rulings 61, 111 and 113: cut.json for a Part B trial that never ran its cut."""
        c = {k: None for k in ("fired_cycle", "fired_recv_mono_ns", "cut_action", "action_start_mono_ns",
                               "action_end_mono_ns", "action_exit", "action_error", "mount_gone_mono_ns",
                               "process_gone_mono_ns", "forced_after_s", "server_idle_mono_ns", "server_idle_cycle",
                               "complete_after_cut", "restarted", "complete_after_restart")}
        c.update({"signal": self.planned(tid).get("signal"), "fired": False, "note": f"written by {BY}: the trial left no evidence ({reason})"})
        return c

    def record_done(self, tid, end_state, tj, exit_code=None, note=None, cleaned=None, rerun_as=None) -> None:
        p = self.planned(tid)
        c = clocks()
        line = {"trial_id": tid, "by": BY, "block": p["block"], "kind": p["kind"], "control": p["control"],
                "end_state": end_state, "bundle_sha256": self.bundle_sha256, "end_state_by_trial": (tj or {}).get("end_state_by_trial", (tj or {}).get("end_state")),
                "marker_ok": (tj or {}).get("marker_ok"), "exit_code": exit_code,
                "rerun_of": self.rerun_by_id[tid]["rerun_of"] if tid in self.rerun_by_id else None,
                "rerun_as": rerun_as, "note": note, "cleanup": cleaned or None,
                "boot_id": self.boot, "mono_ns": c["mono_ns"], "real_ns": c["real_ns"]}
        append_line(self.done_path, line)
        self.closed[tid] = line
        self.log("trial_closed", trial=tid, end_state=end_state, note=note, rerun_as=rerun_as)

    def interrupt(self, tid, reason, tj, exit_code=None, cleaned=None, rewrite=True) -> None:
        new = self.make_rerun(tid, reason)
        self.close(tid, "interrupted", reason, tj, exit_code=exit_code, cleaned=cleaned, rerun_as=new,
                   rewrite=rewrite)

    def make_rerun(self, tid: str, reason: str) -> str:
        existing = next((x["trial_id"] for x in self.reruns if x["rerun_of"] == tid), None)
        if existing:
            return existing
        p = self.planned(tid)
        nums = [D.parse_trial_id(t)["number"] for t in list(self.by_id) + list(self.rerun_by_id)
                if (lambda q: q and q["block"] == p["block"] and q["kind"] == p["kind"])(D.parse_trial_id(t))]
        number = max(nums) + 1
        if number > 999:
            raise Stop(f"no free trial number left in block {p['block']}")
        new = D.trial_id(self.run_id, p["block"], p["kind"], number)
        planned = {k: p[k] for k in D.FIELDS}
        planned["trial_id"] = new
        c = clocks()
        rec = {"trial_id": new, "rerun_of": tid, "reason": reason, "boot_id": self.boot,
               "mono_ns": c["mono_ns"], "real_ns": c["real_ns"], "planned": planned}
        append_line(self.reruns_path, rec)
        self.reruns.append(rec)
        self.rerun_by_id[new] = rec
        self.sync_reruns_design()
        self.log("rerun_queued", trial=new, rerun_of=tid, reason=reason)
        return new

    # ---- cleanup
    def cleanup(self, tid: str, proc=None) -> dict:
        """Remove what a trial left behind. Returns what was found (empty dict if nothing)."""
        found = {}
        tdir = self.scratch / tid
        if os.name != "posix":
            self.save_scratch_logs(tid, found)
            if tdir.exists() and not found.get("logs_not_saved"):
                shutil.rmtree(tdir, ignore_errors=True)
                found["scratch_removed"] = True
            elif tdir.exists():
                found["scratch_kept"] = "logs not saved"
            return found
        if proc is not None:
            try:
                os.killpg(proc.pid, 0)
                os.killpg(proc.pid, signal.SIGKILL)
                found["process_group_killed"] = proc.pid
            except (ProcessLookupError, PermissionError):
                pass
        killed = []
        # PID files the trial wrote, in scratch or in its evidence folder
        for root in (tdir, self.trials_dir / tid):
            if root.is_dir():
                for pf in root.rglob("*.pid"):
                    try:
                        pid = int(pf.read_text().split()[0])
                    except (OSError, ValueError, IndexError):
                        continue
                    if self._proc_mentions(pid, tid) and self._kill(pid):
                        killed.append({"pid": pid, "how": f"pid file {pf.name}"})
        # network namespaces named with the trial ID
        netns = []
        # run_trial.py records its namespace and host-side veth in <scratch>/<trial>/state.json
        st = read_json(tdir / "state.json") or {}
        st_ns = st.get("netns") if isinstance(st.get("netns"), str) else None
        st_veth = st.get("veth_host") if isinstance(st.get("veth_host"), str) else None
        for ns in self._netns_list():
            if tid in ns or ns == st_ns:
                for pid in self._netns_pids(ns):
                    if self._kill(pid):
                        killed.append({"pid": pid, "how": f"in netns {ns}"})
                netns.append(ns)
        # any process whose command line holds this trial's scratch folder
        needle = str(tdir).encode()
        me = {os.getpid(), os.getppid()}
        for d in Path("/proc").glob("[0-9]*"):
            try:
                pid = int(d.name)
                if pid in me:
                    continue
                cmd = (d / "cmdline").read_bytes()
            except (OSError, ValueError):
                continue
            if needle in cmd and self._kill(pid):
                killed.append({"pid": pid, "how": "command line holds the trial folder"})
        if killed:
            found["killed"] = killed
            time.sleep(0.5)
        # mounts under the scratch folder, deepest first
        mounts = self._mounts_under(tdir)
        if mounts:
            res = []
            for mp in sorted(mounts, key=len, reverse=True):
                r1 = self._run(["fusermount3", "-uz", mp])
                if r1 != 0:
                    r1 = self._run(["umount", "-l", mp])
                res.append({"mount": mp, "exit": r1})
            found["unmounted"] = res
        for ns in netns:
            found.setdefault("netns_deleted", []).append({"netns": ns, "exit": self._run(["ip", "netns", "delete", ns])})
        if st_veth and re.match(r"^[A-Za-z0-9_.-]{1,15}$", st_veth) and Path(f"/sys/class/net/{st_veth}").exists():
            found["veth_deleted"] = {"veth": st_veth, "exit": self._run(["ip", "link", "del", st_veth])}
        self.save_scratch_logs(tid, found)
        if tdir.exists():
            left = self._mounts_under(tdir)
            if left:
                found["scratch_kept_mounted"] = left
            elif found.get("logs_not_saved"):
                found["scratch_kept"] = "logs not saved"
            else:
                rc = self._run(["rm", "-rf", "--one-file-system", "--", str(tdir)])
                found["scratch_removed"] = rc == 0
        if found:
            self.log("cleanup", trial=tid, found=found)
        return found

    def save_scratch_logs(self, tid: str, found: dict) -> None:
        """Evidence is kept in every case: a trial that did not finish still has its rclone logs
        in scratch. Finding 15: each log is saved into the evidence folder and checked (it
        decompresses to exactly the scratch copy) before scratch goes. Ruling 107 (finding 60):
        the scratch logs are looked for first; when there are any and the evidence folder is
        missing or cannot be read, nothing is deleted and the run stops (logs_not_saved)."""
        tdir = self.scratch / tid
        logs = [n for n in LOG_FILES if (tdir / "logs" / n).is_file()]
        if not logs:
            return
        ev = self.trials_dir / tid
        try:
            readable = ev.is_dir() and isinstance(list(ev.iterdir()), list)
        except OSError:
            readable = False
        if not readable:
            found.setdefault("logs_not_saved", []).append(
                "the evidence folder is missing or cannot be read, so the scratch logs "
                f"{logs} are kept (ruling 107)")
            return
        sealed = (ev / "SHA256SUMS").is_file()
        for name in logs:
            src, dst = tdir / "logs" / name, ev / (name + ".gz")
            if sealed:
                try:
                    same = dst.is_file() and C._sha_gz(str(dst)) == C._sha_plain(str(src))
                except (OSError, EOFError, ValueError):
                    same = False
                if not same:
                    found.setdefault("logs_not_saved", []).append(
                        f"{name}: the sealed evidence folder does not hold this log")
                continue
            why = C.save_log(str(src), str(dst))
            if why:
                found.setdefault("logs_not_saved", []).append(f"{name}: {why}")
            else:
                found.setdefault("logs_saved", []).append(name)

    @staticmethod
    def _run(argv) -> int:
        try:
            return subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode
        except (OSError, subprocess.TimeoutExpired):
            return -1

    @staticmethod
    def _proc_mentions(pid: int, tid: str) -> bool:
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
        return tid.encode() in cmd and pid != os.getpid()

    @staticmethod
    def _kill(pid: int) -> bool:
        if pid <= 1 or pid == os.getpid():
            return False
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    @staticmethod
    def _netns_list() -> list:
        try:
            return sorted(p.name for p in Path("/run/netns").iterdir())
        except OSError:
            return []

    @staticmethod
    def _netns_pids(ns: str) -> list:
        try:
            p = subprocess.run(["ip", "netns", "pids", ns], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
            return [int(x) for x in p.stdout.split() if x.isdigit()]
        except (OSError, subprocess.TimeoutExpired):
            return []

    @staticmethod
    def _mounts_under(root: Path) -> list:
        out = []
        prefix = str(root).rstrip("/") + "/"
        try:
            with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) > 4:
                        mp = parts[4].replace("\\040", " ")
                        if mp == str(root) or mp.startswith(prefix):
                            out.append(mp)
        except OSError:
            pass
        return out

    # ---- stop rules
    def check_stop_rules(self) -> None:
        intr, mk = {}, {}
        for tid, d in self.closed.items():
            b = d.get("block")
            if d.get("end_state") == "interrupted":
                intr[b] = intr.get(b, 0) + 1
            if d.get("marker_ok") is False:
                mk[b] = mk.get(b, 0) + 1
        for b, n in sorted(intr.items()):
            planned = self.planned_in_block.get(b, 0)
            if n * 10 > planned:
                raise Stop(f"more than 1 in 10 trials in block {b} were interrupted ({n} of {planned} planned)")
        for b, n in sorted(mk.items()):
            planned = self.planned_in_block.get(b, 0)
            if n * 10 > planned:
                raise Stop(f"the marker test failed in more than 1 in 10 trials of block {b} ({n} of {planned} planned)")
        total = sum(mk.values())
        if total * 10 > len(self.design):
            raise Stop(f"the marker test failed in more than 1 in 10 trials of the run ({total} of {len(self.design)})")

    # ---- the end
    def run_level_files(self) -> list:
        rels = []
        for name in ("run.json", "hostinfo.jsonl", "design.jsonl", "done.jsonl", "reruns.jsonl",
                     "design-reruns.jsonl", "runner.jsonl", "STOPPED"):
            if (self.results / name).is_file():
                rels.append(name)
        if self.out_dir.is_dir():
            rels += [f"trial-output/{r}" for r in list_files(self.out_dir)]
        if self.trials_dir.is_dir():
            for d in sorted(p for p in self.trials_dir.iterdir() if p.is_dir()):
                if (d / "SHA256SUMS").is_file():
                    rels.append(f"trials/{d.name}/SHA256SUMS")
        return rels

    def finish(self) -> None:
        for b in sorted(self.planned_in_block):
            if not self.has_host("block_end", b):
                self.hostinfo("block_end", b)
        missing = [d.name for d in self.trials_dir.iterdir() if d.is_dir() and not (d / "SHA256SUMS").is_file()] \
            if self.trials_dir.is_dir() else []
        if missing:
            raise Stop(f"trial folders without SHA256SUMS at the end: {missing[:5]}")
        # finding 16: DONE only when every planned and rerun trial is closed once, with its
        # evidence verified, and the folder count is exactly that number
        self.reload_done()
        ids = self.ordered_ids()
        open_ids = [t for t in ids if t not in self.closed]
        if open_ids:
            raise Stop(f"trials not closed at the end: {open_ids[:5]}")
        self.reconcile("before DONE")
        n = len([d for d in self.trials_dir.iterdir() if d.is_dir()]) if self.trials_dir.is_dir() else 0
        if n != len(ids):
            raise Stop(f"{n} trial folders, but {len(ids)} planned and rerun trials")
        self.log("run_finished", trial_folders=n)
        write_sums(self.results, self.run_level_files())
        atomic_write(self.results / "DONE", f"{n}\n".encode("ascii"))

    def write_stopped(self, reason: str) -> None:
        c = clocks()
        self.log("stopped", reason=reason)
        atomic_write(self.results / "STOPPED", (json.dumps(
            {"stopped": True, "reason": reason, "mono_ns": c["mono_ns"], "real_ns": c["real_ns"],
             "boot_id": self.boot, "by": BY}, ensure_ascii=True) + "\n").encode("ascii"))
        try:
            write_sums(self.results, self.run_level_files())
        except OSError:
            pass
        print(f"run_all.py: stopped: {reason}", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Resumable runner for one run.")
    ap.add_argument("--run", required=True)
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--results", required=True, help="results/<run> folder")
    ap.add_argument("--trial-script", default=None, help="default: <bundle>/run_trial.py")
    ap.add_argument("--trial-timeout", type=float, default=1800.0, help="hard limit per trial, seconds")
    ap.add_argument("--scratch", default="/var/tmp/twr")
    ap.add_argument("--disk-path", default="/")
    ap.add_argument("--disk-stop-pct", type=float, default=80.0)
    ap.add_argument("--disk-abort-pct", type=float, default=90.0)
    ap.add_argument("--boot-id-file", default="/proc/sys/kernel/random/boot_id")
    ap.add_argument("--hostinfo-quick", action="store_true", help="skip host CPU and disk tests (unit tests)")
    a = ap.parse_args(argv)
    if not D.RUN_RE.match(a.run or ""):
        print("run_all.py: --run must be <d|p|f><NN>", file=sys.stderr)
        return 2
    try:
        return Runner(a).run()
    except Exception as e:  # noqa: BLE001 - systemd restarts on failure
        import traceback
        traceback.print_exc()
        print(f"run_all.py: failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
